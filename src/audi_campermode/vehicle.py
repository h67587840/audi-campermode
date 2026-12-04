"""The standalone configured-VIN session and confirmed single switches."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import os
import re
import time

from .auth0 import AudiAuth0
from .backend import AudiBackend
from .controller import BackendError, ControllerConfig, DispatchCancelled, CONFIRMATION_READ_OFFSETS
from .market import ConnectionFailure, discover_market
from .token_store import TokenStore
from .private_storage import file_lock, open_private
from .account_reset import require_account_ready

LIMITS = ControllerConfig()


@contextmanager
def exclusive_runtime(directory, lock_name="runtime.lock"):
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(directory / lock_name, blocking=False))
        except BlockingIOError:
            raise ConnectionFailure("runtime", "runtime_already_running") from None
        yield


def configured_vin(directory):
    require_account_ready(directory)
    path = directory / "vehicle-id"
    try:
        fd = open_private(path, protect=True)
    except FileNotFoundError:
        raise ConnectionFailure("vehicle", "configure_vehicle_first") from None
    with os.fdopen(fd, "r", encoding="ascii") as handle:
        vin = handle.read(64).strip()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
        raise ConnectionFailure("vehicle", "invalid_configured_vehicle")
    return vin


def configure_vehicle(directory, value):
    """Save an initial private VIN; a running service cannot switch vehicles."""
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("invalid_vehicle_id")
    identity = value.strip().upper()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", identity):
        raise ValueError("invalid_vehicle_id")
    with exclusive_runtime(directory):
        try:
            previous = configured_vin(directory)
        except ConnectionFailure as error:
            if error.code != "configure_vehicle_first":
                raise
        else:
            if previous != identity:
                raise ConnectionFailure("vehicle", "configured_vin_differs")
            return
        from .config import private_write
        private_write(directory / "vehicle-id", identity + "\n")


def open_backend(directory, *, controls=False):
    vin = configured_vin(directory)
    profile = discover_market()
    auth = AudiAuth0(profile, directory)
    return AudiBackend(vin, profile.vehicle_base_url, auth.session.get_access_token,
                       live_controls_enabled=controls, on_rejection=auth.session.record_rejection)


def timestamp(value):
    return value.isoformat() if value is not None else None


def summary(observation):
    return {
        "climate": observation.state, "climate_captured_at": timestamp(observation.captured_at),
        "battery_percent": observation.battery_percent,
        "battery_captured_at": timestamp(observation.battery_captured_at),
        "remaining_climate_minutes": observation.remaining_minutes,
    }


def fresh(captured, now, limit):
    return captured is not None and 0 <= (now - captured).total_seconds() <= limit


def poll_observation(backend, clock, stage, matches, cancelled=lambda: False):
    started_at = clock.monotonic()
    failures = 0
    for offset in CONFIRMATION_READ_OFFSETS:
        due_at = started_at + offset
        if clock.monotonic() > due_at:
            # A slow response can overrun a slot. Resume at the next one.
            continue
        while (remaining := due_at - clock.monotonic()) > 0 and not cancelled():
            clock.sleep(min(1, remaining))
        if cancelled():
            raise BackendError("switch_cancelled", stage="start")
        if remaining < -1:
            # Allow ordinary timer jitter and skip stale slots after a suspend.
            continue
        try:
            observed = backend.read_state()
        except BackendError as error:
            failures += 1
            if not error.retryable or failures >= LIMITS.max_read_failures:
                raise
        else:
            failures = 0
            if matches(observed, clock.utcnow()) and not cancelled():
                return observed
    raise BackendError("vehicle_confirmation_timeout", stage=stage)


def wait_for(backend, expected, after, watermark, clock, cancelled=lambda: False):
    def matches(observed, now):
        nonlocal watermark
        captured = observed.captured_at
        if not fresh(captured, now, LIMITS.max_status_age) or (watermark is not None and captured <= watermark):
            return False
        watermark = captured
        return captured > after and observed.state == expected

    return poll_observation(backend, clock, expected, matches, cancelled)


def refresh_vehicle(backend, *, clock=None, cancelled=lambda: False):
    clock = clock or Clock()
    if cancelled():
        raise BackendError("switch_cancelled", stage="vehicle_refresh")
    requested_at = clock.utcnow()
    backend.request_current_data()

    def matches(observed, now):
        for captured, limit, has_data in (
            (observed.captured_at, LIMITS.max_status_age, observed.state in {"on", "off"}),
            (observed.battery_captured_at, LIMITS.max_battery_age, observed.battery_percent is not None),
        ):
            if has_data and fresh(captured, now, limit) and captured > requested_at:
                return True
        return False

    return poll_observation(backend, clock, "vehicle_refresh", matches, cancelled)


class Clock:
    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    @staticmethod
    def utcnow():
        return datetime.now(timezone.utc)


def error_summary(error):
    return {"stage": error.stage, "code": error.code}


def switch_journal(directory):
    return TokenStore(directory / "auth0" / "switch.json")


def previous_capture(report):
    value = report.get("final_observation", {}).get("climate_captured_at")
    if not value:
        return None
    return datetime.fromisoformat(value)


def run_single_start(backend, journal, report, *, clock=None, cancelled=lambda: False):
    clock = clock or Clock()
    with journal.locked():
        previous = journal.load_unlocked()
        watermark = previous_capture(previous)
        if watermark is not None:
            report["final_observation"] = {"climate_captured_at": timestamp(watermark)}

        @contextmanager
        def dispatch():
            if cancelled():
                raise DispatchCancelled()
            report.update(start_consumed=True, single_start="outcome_unknown")
            journal.save_unlocked(report)
            yield

        try:
            backend.request_guarded("start", dispatch)
            confirmed = wait_for(backend, "on", clock.utcnow(), watermark, clock, cancelled)
        except DispatchCancelled:
            raise ConnectionFailure("start", "switch_cancelled") from None
        except (BackendError, ConnectionFailure) as error:
            if report.get("start_consumed"):
                report.update(single_start="unconfirmed", error=error_summary(error))
                # If dispatch may have reached the car, stop once and confirm.
                if not (getattr(error, "authorization", False) or getattr(error, "blocked", False)
                        or error.code == "request_rejected"):
                    report["cleanup_stop"] = "unconfirmed"
                    journal.save_unlocked(report)
                    try:
                        backend.request("stop")
                        stopped = wait_for(backend, "off", clock.utcnow(), watermark, clock)
                        report.update(cleanup_stop="confirmed", final_observation=summary(stopped))
                    except (BackendError, ConnectionFailure) as cleanup:
                        report["cleanup_error"] = error_summary(cleanup)
                journal.save_unlocked(report)
            raise
        else:
            report.update(single_start="confirmed_on", final_observation=summary(confirmed))
            journal.save_unlocked(report)


def run_single_stop(backend, journal, report, *, clock=None):
    clock = clock or Clock()
    with journal.locked():
        previous = journal.load_unlocked()
        watermark = previous_capture(previous)
        observed = backend.read_state()
        report.update(vehicle_read="success", observation=summary(observed))
        now = clock.utcnow()
        if (observed.state == "off" and fresh(observed.captured_at, now, LIMITS.max_status_age)
                and (watermark is None or observed.captured_at >= watermark)
                and not (previous.get("start_consumed") and previous.get("single_start") != "confirmed_on"
                         and previous.get("cleanup_stop") != "confirmed")):
            report.update(single_stop="already_off", final_observation=summary(observed))
            journal.save_unlocked(report)
            return
        if observed.captured_at is not None and observed.captured_at <= now:
            if watermark is None or observed.captured_at > watermark:
                watermark = observed.captured_at
        if previous.get("start_consumed"):
            report["start_consumed"] = True
            report["single_start"] = previous.get("single_start")
        if watermark is not None:
            report["final_observation"] = {"climate_captured_at": timestamp(watermark)}
        report["single_stop"] = "outcome_unknown"
        journal.save_unlocked(report)
        try:
            try:
                backend.request("stop")
            except BackendError as error:
                if not error.retryable:
                    raise
            confirmed = wait_for(backend, "off", clock.utcnow(), watermark, clock)
        except BackendError as error:
            report.update(single_stop="unconfirmed", error=error_summary(error))
            journal.save_unlocked(report)
            raise
        report.pop("start_consumed", None)
        report.pop("single_start", None)
        report.update(single_stop="confirmed_off", final_observation=summary(confirmed))
        journal.save_unlocked(report)
