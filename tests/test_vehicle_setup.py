"""First-use VIN setup over real HTTP, using isolated synthetic identities."""
import hashlib
from http.client import HTTPConnection
import json
import threading
import time
from unittest.mock import Mock, patch

import pytest

from storage_checks import assert_private, make_symlink

from audi_campermode.connect_service import ConnectService
from audi_campermode.http_app import HTTPServer
from audi_campermode.mcp_auth import create_credentials
from audi_campermode.service import VehicleService
from audi_campermode.vehicle import configure_vehicle, exclusive_runtime
from audi_campermode.web import make_server


@pytest.fixture(params=[False, True], ids=["stdlib", "asgi"])
def setup_endpoint(tmp_path, monkeypatch, request):
    provider = Mock(side_effect=AssertionError("setup must not contact Audi"))
    monkeypatch.setattr("audi_campermode.service.open_backend", provider)
    monkeypatch.setattr("audi_campermode.market.JsonTransport.request", provider)
    vehicle = VehicleService(tmp_path, camper_enabled=True)
    connect = ConnectService(tmp_path, vehicle=vehicle)
    if request.param:
        create_credentials(tmp_path, "synthetic_agent", ["status"])
        server = HTTPServer(connect, tmp_path / "mcp/auth.json", "127.0.0.1", 0)
    else:
        server = make_server(None, tmp_path, port=0, audi_enabled=True,
                             vehicle=vehicle, connect=connect)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    if request.param:
        for _ in range(100):
            if server.server.started:
                break
            time.sleep(.01)
        assert server.server.started
    endpoint = Endpoint(server.server_port, connect, vehicle, tmp_path)
    try:
        yield endpoint
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
        vehicle.shutdown()
        connect.close()
        provider.assert_not_called()


class Endpoint:
    def __init__(self, port, connect, vehicle, directory):
        self.port, self.connect, self.vehicle, self.directory = port, connect, vehicle, directory

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        outgoing = {"Content-Type": "application/json", **(headers or {})}
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        connection.request(method, path, body=body, headers=outgoing)
        response = connection.getresponse()
        result = response.status, response.read().decode()
        connection.close()
        return result

    def headers(self):
        status, raw = self.request("GET", "/api/status")
        assert status == 200
        return {"X-CSRF-Token": json.loads(raw)["csrf"],
                "Origin": f"http://127.0.0.1:{self.port}"}

    def configure(self, identity, **headers):
        return self.request("POST", "/api/vehicle/configure", {"vin": identity},
                            {**self.headers(), **headers})


def synthetic_identity(character="A"):
    # A generated test identifier, never a real vehicle identifier or fixture VIN.
    return character * 17


def test_setup_is_private_atomic_bound_and_available_without_restart(setup_endpoint, capsys):
    endpoint = setup_endpoint
    assert endpoint.vehicle.status()["vehicle_configured"] is False
    previous = endpoint.connect.snapshots
    old_id = previous.put({"data": {}})
    previous.save_observation({"climate": "on", "battery_percent": 70})
    endpoint.vehicle._observation = {"climate": "on", "battery_percent": 70}
    identity = synthetic_identity()
    status, raw = endpoint.configure("  " + identity.lower() + "  ")
    assert status == 200
    assert json.loads(raw) == {"vehicle_configured": True}
    path = endpoint.directory / "vehicle-id"
    assert path.read_text() == identity + "\n"
    assert_private(path, 0o600)
    assert_private(path.parent, 0o700)
    assert endpoint.connect.snapshots is not previous
    assert endpoint.connect.snapshots._binding == hashlib.sha256(identity.encode()).hexdigest()
    assert endpoint.connect.snapshots._private_value == identity
    assert endpoint.vehicle.snapshots is endpoint.connect.snapshots
    assert endpoint.vehicle.status()["observation"] is None
    assert endpoint.vehicle.status()["vehicle_configured"] is True
    with pytest.raises(ValueError, match="snapshot_expired"):
        endpoint.connect.snapshots.get(old_id)
    assert endpoint.connect.status()["active_operations"] == []
    for route in ("/", "/api/status"):
        code, response = endpoint.request("GET", route)
        assert code == 200 and identity not in response
    for file in (endpoint.directory / "operations").rglob("*"):
        if file.is_file():
            assert identity.encode() not in file.read_bytes()
    output = capsys.readouterr()
    assert identity not in output.out + output.err


def test_setup_requires_same_origin_csrf_and_json(setup_endpoint):
    endpoint = setup_endpoint
    identity = synthetic_identity()
    headers = endpoint.headers()
    for extra in ({},
                  {"X-CSRF-Token": headers["X-CSRF-Token"], "Origin": "https://other.invalid"},
                  {**headers, "Origin": "null"},
                  {**headers, "Sec-Fetch-Site": "cross-site"},
                  {**headers, "Host": "other.invalid"}):
        code, _ = endpoint.request("POST", "/api/vehicle/configure", {"vin": identity}, extra)
        assert code == 403
    code, _ = endpoint.request("POST", "/api/vehicle/configure", {"vin": identity},
                               {**headers, "Content-Type": "text/plain"})
    assert code == 415
    assert not (endpoint.directory / "vehicle-id").exists()


def test_invalid_setup_never_echoes_input_or_creates_vehicle(setup_endpoint):
    endpoint = setup_endpoint
    for body in ({"vin": "private-invalid-input"}, {"vin": None}, {"vin": 42},
                 {"vin": "é" * 17}, {"vin": synthetic_identity(), "request_id": "unsafe_extra"},
                 {"vin": synthetic_identity(), "other": True}, {}):
        code, raw = endpoint.request("POST", "/api/vehicle/configure", body, endpoint.headers())
        assert code == 400
        assert "private-invalid-input" not in raw and synthetic_identity() not in raw
    code, _ = endpoint.request("POST", "/api/vehicle/configure", {"vin": "A" * 5000}, endpoint.headers())
    assert code == 400
    assert not (endpoint.directory / "vehicle-id").exists()
    assert endpoint.vehicle.status()["vehicle_configured"] is False


def test_repeating_setup_is_idempotent_and_cannot_switch_vehicle(setup_endpoint):
    endpoint = setup_endpoint
    identity = synthetic_identity()
    assert endpoint.configure(identity)[0] == 200
    snapshots = endpoint.connect.snapshots
    path = endpoint.directory / "vehicle-id"
    original_stat = path.stat()
    assert endpoint.configure(identity.lower())[0] == 200
    assert endpoint.connect.snapshots is snapshots
    assert path.stat().st_ino == original_stat.st_ino
    assert path.stat().st_mtime_ns == original_stat.st_mtime_ns
    code, raw = endpoint.configure(synthetic_identity("B"))
    assert code == 409 and json.loads(raw)["error"] == "configured_vin_differs"
    assert path.read_text().strip() == identity
    assert endpoint.connect.snapshots is snapshots
    assert synthetic_identity("B") not in raw


def test_busy_or_locked_runtime_does_not_save_vehicle(setup_endpoint):
    endpoint = setup_endpoint
    with endpoint.vehicle._lock:
        endpoint.vehicle._operation = "read"
    try:
        assert endpoint.configure(synthetic_identity())[0] == 409
    finally:
        with endpoint.vehicle._lock:
            endpoint.vehicle._operation = None
    with exclusive_runtime(endpoint.directory):
        code, raw = endpoint.configure(synthetic_identity())
        assert code == 409 and json.loads(raw)["error"] == "runtime_already_running"
    assert not (endpoint.directory / "vehicle-id").exists()


def test_storage_failure_and_symlink_cannot_leak_or_replace_private_files(setup_endpoint):
    endpoint = setup_endpoint
    identity = synthetic_identity()
    secret_error = "synthetic private storage exception"
    with patch("audi_campermode.private_storage.replace_private", side_effect=OSError(secret_error)):
        code, raw = endpoint.configure(identity)
    assert code == 503 and secret_error not in raw and identity not in raw
    assert not (endpoint.directory / "vehicle-id").exists()
    assert not list(endpoint.directory.glob("vehicle-id.*.tmp"))
    target = endpoint.directory / "preserve-this-file"
    target.write_text("synthetic untouched data")
    make_symlink((endpoint.directory / "vehicle-id"), target)
    code, raw = endpoint.configure(identity)
    assert code == 503 and identity not in raw
    assert target.read_text() == "synthetic untouched data"
    assert endpoint.vehicle.status()["vehicle_configured"] is False


def test_cli_and_web_share_initial_only_private_configuration(tmp_path):
    identity = synthetic_identity()
    configure_vehicle(tmp_path, identity.lower())
    configure_vehicle(tmp_path, identity)
    assert (tmp_path / "vehicle-id").read_text().strip() == identity
    with pytest.raises(Exception) as caught:
        configure_vehicle(tmp_path, synthetic_identity("B"))
    assert getattr(caught.value, "code", None) == "configured_vin_differs"


def test_concurrent_first_setup_selects_only_one_vehicle(setup_endpoint):
    from concurrent.futures import ThreadPoolExecutor

    endpoint = setup_endpoint
    identities = [synthetic_identity(), synthetic_identity("B")]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(endpoint.configure, identities))
    assert sorted(code for code, _ in results) == [200, 409]
    winner = (endpoint.directory / "vehicle-id").read_text().strip()
    assert winner in identities
    assert endpoint.connect.snapshots._binding == hashlib.sha256(winner.encode()).hexdigest()
    for _, raw in results:
        assert not any(identity in raw for identity in identities)


def test_binding_failure_blocks_operations_and_same_vehicle_retry_recovers(setup_endpoint):
    endpoint = setup_endpoint
    identity = synthetic_identity()
    with patch("audi_campermode.connect_service.SnapshotStore",
               side_effect=OSError("synthetic private binding failure")):
        code, raw = endpoint.configure(identity)
    assert code == 503 and identity not in raw and "synthetic private" not in raw
    assert (endpoint.directory / "vehicle-id").read_text().strip() == identity
    assert endpoint.vehicle.status()["vehicle_configured"] is False
    with pytest.raises(ValueError, match="configure_vehicle_first"):
        endpoint.connect.submit("read", {})
    assert endpoint.configure(identity)[0] == 200
    assert endpoint.vehicle.status()["vehicle_configured"] is True
    assert endpoint.connect.snapshots._private_value == identity
