"""Private, atomic, crash-durable token storage."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading

from .private_storage import atomic_text, file_lock, open_private, private_directory


class TokenStore:
    """One file contains tokens, service binding and the persistent auth block.

    Writers hold the same advisory lock across refresh + save, so two processes
    cannot refresh the same rotating credential concurrently. No secret repr/logs.
    """
    _locks: dict[str, threading.RLock] = {}
    _registry_lock = threading.Lock()

    def __init__(self, path: str | Path):
        self.path = Path(path).absolute()
        with private_directory(self.path.parent):
            if self.path.is_symlink():
                raise ValueError("token storage must not be a symlink")
        with self._registry_lock:
            self._lock = self._locks.setdefault(os.path.normcase(str(self.path)), threading.RLock())

    @contextmanager
    def locked(self):
        with self._lock, file_lock(str(self.path) + ".lock"):
            yield self

    def load_unlocked(self) -> dict:
        try:
            fd = open_private(self.path, protect=True)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        if not isinstance(value, dict):
            raise ValueError("invalid token store")
        return value

    def save_unlocked(self, value: dict) -> None:
        with atomic_text(self.path, prefix=".tokens-") as handle:
            json.dump(value, handle, separators=(",", ":"), allow_nan=False)

    def load(self) -> dict:
        with self.locked():
            return self.load_unlocked()

    def save(self, value: dict) -> None:
        with self.locked():
            self.save_unlocked(value)
