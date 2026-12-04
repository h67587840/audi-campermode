"""Windows storage and listener verification using only synthetic data."""
from http.client import HTTPConnection
import json
import os
import re
import subprocess
import sys
import time

import pytest

from audi_campermode.account_reset import remove_private_file
from audi_campermode.token_store import TokenStore
from storage_checks import assert_private

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native behavior")


def test_windows_token_lock_serializes_processes(tmp_path):
    path = tmp_path / "private" / "tokens.json"
    store = TokenStore(path)
    store.save({"generation": 0})
    writer = """
from audi_campermode.token_store import TokenStore
import sys
import time
store = TokenStore(sys.argv[1])
for _ in range(8):
    with store.locked():
        current = store.load_unlocked()
        time.sleep(0.015)
        store.save_unlocked({"generation": current["generation"] + 1})
"""
    with subprocess.Popen([sys.executable, "-c", writer, str(path)]) as first:
        second = subprocess.run([sys.executable, "-c", writer, str(path)], timeout=30)
        assert second.returncode == first.wait(timeout=30) == 0
    assert store.load() == {"generation": 16}
    assert_private(path, 0o600)
    assert_private(path.parent, 0o700)
    assert_private(path.with_suffix(".json.lock"), 0o600)


def test_windows_refuses_hardlinks(tmp_path):
    outsider = tmp_path / "outside"
    outsider.mkdir()
    original = outsider / "synthetic"
    original.write_text("untouched", encoding="utf-8")
    private = tmp_path / "private"
    store = TokenStore(private / "tokens.json")
    try:
        os.link(original, store.path)
    except PermissionError:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise
        pytest.skip("Host policy disallows creating hard links")
    for action in (store.load, lambda: store.save({}), lambda: remove_private_file(private, "tokens.json")):
        with pytest.raises(ValueError, match="unsafe_path"):
            action()

    assert original.read_text(encoding="utf-8") == "untouched"


def test_windows_refuses_parent_junctions(tmp_path):
    outsider = tmp_path / "outside"
    outsider.mkdir()
    original = outsider / "synthetic"
    original.write_text("untouched", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    junction = private / "redirect"
    setup = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; New-Item -ItemType Junction -Path $env:AUDI_TEST_JUNCTION "
         "-Target $env:AUDI_TEST_TARGET | Out-Null"],
        env={**os.environ, "AUDI_TEST_JUNCTION": str(junction), "AUDI_TEST_TARGET": str(outsider)},
        capture_output=True, timeout=20,
    )
    if setup.returncode:
        if b"NewItemCreateIOError" in setup.stderr and os.environ.get("GITHUB_ACTIONS") != "true":
            pytest.skip("Host policy disallows creating junctions")
        pytest.fail(setup.stderr.decode(errors="replace"))
    try:
        with pytest.raises(ValueError, match="unsafe_path"):
            TokenStore(junction / "nested" / "tokens.json")
        with pytest.raises(ValueError, match="unsafe_path"):
            remove_private_file(private, "redirect/synthetic")
        assert not (outsider / "nested").exists()
        assert original.read_text(encoding="utf-8") == "untouched"
    finally:
        junction.rmdir()


def test_windows_simulation_listener_locks_data_and_stops_gracefully(tmp_path):
    directory = tmp_path / "data with spaces"
    base = [sys.executable, "-X", "utf8", "-m", "audi_campermode", "--data-dir", str(directory)]
    origin = "https://desktop.example.ts.net"
    args = ["serve", "--simulate", "--port", "0", "--https-origin", origin]
    log = tmp_path / "server.log"
    with log.open("wb") as output, subprocess.Popen(base + args, stdout=output, stderr=output) as server:
        try:
            match = None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                content = log.read_text(encoding="utf-8")
                match = re.search(r'"port": (\d+)', content)
                if match or server.poll() is not None:
                    break
                time.sleep(0.05)
            assert match is not None, content
            port = int(match[1])
            http = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                def request(method, path, headers=None, body=None):
                    http.request(method, path, body, headers or {})
                    response = http.getresponse()
                    return response.status, response.read()

                status, page = request("GET", "/")
                assert status == 200
                assert page.decode("utf-8").lstrip().lower().startswith("<!doctype html")
                assert request("GET", "/health", {"Host": "untrusted.invalid"})[0] == 400
                host = {"Host": "desktop.example.ts.net"}
                status, health = request("GET", "/health", host)
                assert status == 200 and json.loads(health) == {"ok": True}
                status, body = request("GET", "/api/status", host)
                assert status == 200
                headers = {**host, "X-CSRF-Token": json.loads(body)["csrf"], "Content-Type": "application/json"}
                assert request("POST", "/api/start", {**headers, "Origin": "https://untrusted.invalid"}, "{}")[0] == 403
                assert request("POST", "/api/start", {**headers, "Origin": origin}, "{}")[0] == 200
            finally:
                http.close()

            duplicate = subprocess.run(base + args, capture_output=True, timeout=10, check=False)
            assert duplicate.returncode == 2
            assert b"runtime_already_running" in duplicate.stdout
            stopped = subprocess.run(base + ["windows-stop"], capture_output=True, timeout=30, check=False)
            assert stopped.returncode == 0, stopped.stdout
            assert server.wait(timeout=10) == 0
            assert '"shutdown": "complete"' in log.read_text(encoding="utf-8")
        finally:
            if server.poll() is None:
                server.terminate()


def test_windows_demo_emits_json_when_stdout_uses_legacy_code_page():
    result = subprocess.run(
        [sys.executable, "-m", "audi_campermode", "demo"],
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True, check=True, timeout=20,
    )
    assert json.loads(result.stdout)["mode"] == "simulation"
