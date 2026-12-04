"""Crash-recoverable removal of local vehicle data; never contacts Audi."""
import os
from pathlib import Path
import stat

from .market import ConnectionFailure
from .token_store import TokenStore
from .private_storage import WINDOWS, remove_windows_file

MARKER = "account-reset"


def reset_pending(directory):
    return os.path.lexists(directory / MARKER)


def require_account_ready(directory):
    if reset_pending(directory):
        raise ConnectionFailure("local_state", "account_reset_incomplete")


def remove_private_file(directory, relative):
    """Unlink only a regular file beneath real directories, then fsync its parent."""
    path = Path(relative)
    if path.anchor or not path.parts or '..' in path.parts:
        raise ValueError('invalid_private_storage_path')
    if WINDOWS:
        try:
            remove_windows_file(directory / path)
        except FileNotFoundError:
            pass
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory, flags)
    try:
        for name in path.parts[:-1]:
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                return
            os.close(fd)
            fd = child
        try:
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("private_storage_must_be_regular_file")
            os.unlink(path.name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_account_data(directory, operations):
    """Idempotent cleanup under runtime.lock, with MARKER retained on failure."""
    for name in ("tokens.json", "switch.json"):
        store = TokenStore(directory / "auth0" / name)
        with store.locked():
            remove_private_file(directory, "auth0/" + name)
    # Interrupted atomic token writes may leave temporary files. Never keep a
    # backup that could restore an old rotating refresh token.
    for path in (directory / "auth0").glob(".tokens-*"):
        remove_private_file(directory, path.relative_to(directory))
    remove_private_file(directory, "vehicle-id")
    for path in directory.glob("vehicle-id.*.tmp"):
        remove_private_file(directory, path.relative_to(directory))
    operations.clear_account_results()
    for suffix in ("", "-journal", "-wal", "-shm"):
        remove_private_file(directory, "telemetry/live/telemetry.sqlite3" + suffix)
