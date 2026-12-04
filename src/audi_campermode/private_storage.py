"""Shared file locking and atomic writes for private application data."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import secrets
import stat
import time

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
    from . import windows_storage as native
else:
    import fcntl


@contextmanager
def private_directory(path):
    path = Path(path)
    if WINDOWS:
        with native.directories(path, create=True, protect=True) as checked:
            yield checked
    else:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise ValueError("private_storage_must_not_be_symlink")
        path.chmod(0o700)
        yield path


def validate_directory(path):
    if WINDOWS:
        with native.directories(path, validate=True):
            return
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("private_storage_unsafe_directory")


def open_private(path, flags=os.O_RDONLY, *, protect=False, validate=False):
    if WINDOWS:
        return native.open_file(path, flags, protect=protect, validate=validate)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (validate and info.st_mode & 0o077):
            raise ValueError("private_storage_unsafe_file")
        if protect:
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def lock_descriptor(fd, blocking):
    if not WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    while True:
        try:
            # Lock the first byte even when the lock file is empty.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if error.errno != errno.EACCES:
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "private file is locked") from None
            time.sleep(0.05)


@contextmanager
def file_lock(path, *, blocking=True):
    path = Path(path)
    with private_directory(path.parent):
        fd = open_private(path, os.O_CREAT | os.O_RDWR, protect=True)
        try:
            lock_descriptor(fd, blocking)
            yield
        finally:
            # Closing releases the OS lock, including after process failure.
            os.close(fd)


def replace_private(source, destination):
    if WINDOWS:
        native.replace(source, destination)
    else:
        os.replace(source, destination)


def sync_directory(path):
    if not WINDOWS:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def atomic_text(path, *, prefix=None):
    path = Path(path)
    with private_directory(path.parent):
        if WINDOWS:
            try:
                native.regular_file(path)
            except FileNotFoundError:
                pass
        elif path.is_symlink():
            raise ValueError("private_storage_must_not_be_symlink")
        name = secrets.token_hex(16)
        temporary = path.with_name(prefix + name if prefix else path.name + "." + name + ".tmp")
        fd = open_private(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, protect=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            replace_private(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def remove_windows_file(path):
    with native.directories(path.parent, protect=True):
        native.regular_file(path)
        # The protected, pinned parent prevents an untrusted rename here.
        path.unlink()
