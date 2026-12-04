"""Cooperative Windows listener shutdown through the private data directory."""
import json
import os
import re
import secrets
import time

from .private_storage import atomic_text, open_private, validate_directory

_REGISTRATION = "windows-listener.json"
_REQUEST = "windows-stop.json"
_COMPLETION = "windows-stop-complete.json"


def _read(path):
    try:
        fd = open_private(path, validate=True)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        return json.loads(stream.read(1024))


def _write(path, value):
    with atomic_text(path) as stream:
        json.dump(value, stream)


class ListenerShutdown:
    """Bind stop requests to one listener generation, even after a crash."""

    def __init__(self, directory):
        self.directory = directory
        self.generation = secrets.token_hex(16)
        _write(directory / _REGISTRATION, {"generation": self.generation, "pid": os.getpid()})

    def stopping(self):
        return _read(self.directory / _REQUEST).get("generation") == self.generation

    def finished(self):
        if self.stopping():
            _write(self.directory / _COMPLETION, {"generation": self.generation})
        (self.directory / _REGISTRATION).unlink()


def request_shutdown(directory):
    validate_directory(directory)
    registration = _read(directory / _REGISTRATION)
    generation = registration.get("generation")
    if not isinstance(generation, str) or re.fullmatch(r"[0-9a-f]{32}", generation) is None:
        raise FileNotFoundError("windows_listener_not_running")
    _write(directory / _REQUEST, {"generation": generation})
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if _read(directory / _COMPLETION).get("generation") == generation:
            return
        if _read(directory / _REGISTRATION).get("generation") != generation:
            break
        time.sleep(0.1)
    # Completion is written before the registration is removed.
    if _read(directory / _COMPLETION).get("generation") != generation:
        raise TimeoutError("windows_shutdown_not_confirmed")
