"""Offline default MCP bootstrap uses fresh synthetic temporary storage only."""
from concurrent.futures import ThreadPoolExecutor
import os
import secrets
import subprocess
import sys

import pytest

from storage_checks import assert_private, make_symlink, relax_file_permissions

from audi_campermode.mcp_auth import (Credentials, create_credentials,
                                     ensure_default_credentials)


def pair(directory):
    return directory / "mcp/auth.json", directory / "mcp/client-token"


def file_state(path):
    info = path.stat()
    return path.read_bytes(), info.st_ino, info.st_mtime_ns, info.st_mode & 0o777


def test_fresh_bootstrap_creates_private_live_only_credentials(tmp_path, capsys):
    path = ensure_default_credentials(tmp_path)
    auth, token = pair(tmp_path)
    assert path == auth
    secret = token.read_text().strip()
    client = Credentials(auth).authenticate("Bearer " + secret)
    assert client["principal"] == "agent"
    assert set(client["scopes"]) == {"status", "read", "refresh", "climate", "camper"}
    assert "simulation" not in client["scopes"]
    assert secret not in auth.read_text()
    assert_private(auth, 0o600)
    assert_private(token, 0o600)
    assert_private(auth.parent, 0o700)
    output = capsys.readouterr()
    assert secret not in output.out + output.err


def test_existing_valid_clients_and_scopes_are_preserved_without_rotation(tmp_path):
    create_credentials(tmp_path, "existing_reader", ["read"])
    auth, token = pair(tmp_path)
    before = {path: file_state(path) for path in (auth, token)}
    for _ in range(3):
        assert ensure_default_credentials(tmp_path) == auth
    assert {path: file_state(path) for path in (auth, token)} == before
    client = Credentials(auth).authenticate("Bearer " + token.read_text().strip())
    assert client["principal"] == "existing_reader"
    assert client["scopes"] == ["read", "status"]


@pytest.mark.parametrize("missing", ["auth.json", "client-token"])
def test_partial_existing_pair_is_not_replaced_or_completed(tmp_path, missing):
    create_credentials(tmp_path, "existing_agent", ["read"])
    paths = pair(tmp_path)
    removed = tmp_path / "mcp" / missing
    removed.unlink()
    remaining = next(path for path in paths if path != removed)
    before = file_state(remaining)
    with pytest.raises(ValueError, match="mcp_default_credentials_incomplete"):
        ensure_default_credentials(tmp_path)
    assert not removed.exists()
    assert file_state(remaining) == before


def test_mismatched_existing_token_cannot_silently_rotate_credentials(tmp_path):
    create_credentials(tmp_path, "existing_agent", ["read"])
    auth, token = pair(tmp_path)
    token.write_text(secrets.token_urlsafe(48) + "\n")
    before = {path: file_state(path) for path in (auth, token)}
    with pytest.raises(ValueError, match="mcp_default_credentials_invalid"):
        ensure_default_credentials(tmp_path)
    assert {path: file_state(path) for path in (auth, token)} == before


@pytest.mark.parametrize("name", ["auth.json", "client-token"])
def test_symlinked_credential_file_is_not_followed_or_replaced(tmp_path, name):
    create_credentials(tmp_path, "existing_agent", ["read"])
    path = tmp_path / "mcp" / name
    original = tmp_path / ("saved-" + name)
    path.rename(original)
    make_symlink(path, original)
    before = file_state(original)
    with pytest.raises(ValueError, match="mcp_default_credentials_invalid"):
        ensure_default_credentials(tmp_path)
    assert path.is_symlink()
    assert file_state(original) == before


def test_symlinked_credential_directory_is_not_used(tmp_path):
    create_credentials(tmp_path, "existing_agent", ["read"])
    original = tmp_path / "saved-mcp"
    (tmp_path / "mcp").rename(original)
    make_symlink((tmp_path / "mcp"), original, target_is_directory=True)
    before = {name: file_state(original / name) for name in ("auth.json", "client-token")}
    with pytest.raises(ValueError, match="mcp_default_credentials_invalid"):
        ensure_default_credentials(tmp_path)
    assert {name: file_state(original / name) for name in before} == before


@pytest.mark.parametrize("name", ["auth.json", "client-token"])
def test_unsafe_existing_file_permissions_fail_closed(tmp_path, name):
    create_credentials(tmp_path, "existing_agent", ["read"])
    path = tmp_path / "mcp" / name
    relax_file_permissions(path)
    before = {item: file_state(item) for item in pair(tmp_path)}
    with pytest.raises(ValueError, match="mcp_default_credentials_invalid"):
        ensure_default_credentials(tmp_path)
    assert {item: file_state(item) for item in pair(tmp_path)} == before


@pytest.mark.parametrize("invalid", ["not json", "[]", "null",
                                     '{"clients":[]}', '{"clients":[{"principal":42}]}'])
def test_malformed_config_is_not_repaired_or_overwritten(tmp_path, invalid):
    create_credentials(tmp_path, "existing_agent", ["read"])
    auth, token = pair(tmp_path)
    auth.write_text(invalid)
    before = {item: file_state(item) for item in (auth, token)}
    with pytest.raises(ValueError, match="mcp_default_credentials_invalid"):
        ensure_default_credentials(tmp_path)
    assert {item: file_state(item) for item in (auth, token)} == before


def test_interrupted_creation_preserves_partial_pair_and_requires_repair(tmp_path, monkeypatch):
    from audi_campermode import mcp_auth

    write = mcp_auth.private_write

    def disk_failure(path, value):
        if path.name == "auth.json":
            raise OSError("synthetic interrupted credential creation")
        write(path, value)

    with monkeypatch.context() as local:
        local.setattr(mcp_auth, "private_write", disk_failure)
        with pytest.raises(OSError):
            ensure_default_credentials(tmp_path)
    auth, token = pair(tmp_path)
    assert not auth.exists() and token.exists()
    original = file_state(token)
    with pytest.raises(ValueError, match="mcp_default_credentials_incomplete"):
        ensure_default_credentials(tmp_path)
    assert not auth.exists() and file_state(token) == original


def test_concurrent_threads_receive_one_stable_credential_pair(tmp_path):
    def bootstrap(_):
        path = ensure_default_credentials(tmp_path)
        return path, (tmp_path / "mcp/client-token").read_bytes()

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(bootstrap, range(16)))
    assert len({path for path, _ in results}) == 1
    assert len({secret for _, secret in results}) == 1
    auth, token = pair(tmp_path)
    assert Credentials(auth).authenticate("Bearer " + token.read_text().strip())


def test_concurrent_processes_share_bootstrap_lock(tmp_path):
    code = ("from pathlib import Path; import sys; "
            "from audi_campermode.mcp_auth import ensure_default_credentials; "
            "ensure_default_credentials(Path(sys.argv[1]))")
    workers = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=os.environ.copy()) for _ in range(4)]
    for worker in workers:
        output, errors = worker.communicate(timeout=10)
        assert worker.returncode == 0 and not output and not errors
    auth, token = pair(tmp_path)
    before = {path: file_state(path) for path in (auth, token)}
    ensure_default_credentials(tmp_path)
    assert {path: file_state(path) for path in (auth, token)} == before
