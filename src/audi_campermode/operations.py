"""Durable intent deduplication. Never persists telemetry or resumes work."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from .private_storage import WINDOWS, open_private, private_directory, sync_directory

ID = re.compile(r"[A-Za-z0-9_-]{8,96}\Z")


def valid_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("invalid_request_id")
    return value


def private_database(directory, filename):
    """Open a private, durable SQLite database without following symlinks."""
    with private_directory(directory):
        path = directory / filename
        os.close(open_private(path, os.O_CREAT | os.O_RDWR, protect=True))
        if WINDOWS:
            for suffix in ('-journal', '-wal', '-shm'):
                try:
                    os.close(open_private(directory / (filename + suffix), protect=True))
                except FileNotFoundError:
                    pass
        db = sqlite3.connect(path, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA secure_delete=ON')
            sync_directory(directory)
        except BaseException:
            db.close()
            raise
        return db


class OperationStore:
    def __init__(self, directory: Path):
        self.lock = threading.RLock()
        self.db = private_database(directory, 'operations.sqlite3')
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT PRIMARY KEY, principal TEXT NOT NULL, request_id TEXT NOT NULL,
                command TEXT NOT NULL, parameters TEXT NOT NULL, source TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT, created_at REAL NOT NULL,
                UNIQUE(principal, request_id))""")
            self.db.execute("CREATE TABLE IF NOT EXISTS flags (key TEXT PRIMARY KEY, value INTEGER)")
            pending = self.db.execute("SELECT 1 FROM operations WHERE state IN ('accepted','running') AND command IN ('start','camper')").fetchone()
            if pending:
                self.db.execute("INSERT OR REPLACE INTO flags VALUES ('recovery',1)")
            self.db.execute("UPDATE operations SET state='outcome_unknown' WHERE state IN ('accepted','running')")
        sync_directory(directory)

    def begin(self, principal, request_id, command, params, source):
        valid_id(request_id)
        encoded = json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM operations WHERE principal=? AND request_id=?", (principal, request_id)).fetchone()
            if row:
                if row['command'] != command or row['parameters'] != encoded:
                    raise ValueError("request_conflict")
                return self.public(row), False
            operation_id = uuid.uuid4().hex
            self.db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,NULL,?)",
                            (operation_id, principal, request_id, command, encoded, source, 'accepted', time.time()))
            return self.get(principal, operation_id=operation_id), True

    @staticmethod
    def public(row):
        return {key: (json.loads(row[key]) if row[key] else None) if key == 'result' else row[key]
                for key in ('operation_id','request_id','command','source','state','result','created_at')}

    def get(self, principal, *, operation_id=None, request_id=None):
        if (operation_id is None) == (request_id is None):
            raise ValueError("one_operation_identifier_required")
        value = operation_id if operation_id is not None else request_id
        valid_id(value)
        with self.lock:
            # Everyone with status scope may inspect this single shared vehicle's
            # operation by opaque ID. Request-ID lookup remains principal-bound.
            if operation_id is not None:
                row = self.db.execute("SELECT * FROM operations WHERE operation_id=?", (value,)).fetchone()
            else:
                row = self.db.execute("SELECT * FROM operations WHERE principal=? AND request_id=?", (principal, value)).fetchone()
            if row is None:
                raise ValueError("operation_not_found")
            return self.public(row)

    def finish(self, operation_id, state, result):
        # result is an application-owned safe DTO, never a provider payload.
        with self.lock, self.db:
            self.db.execute("UPDATE operations SET state=?,result=? WHERE operation_id=?",
                            (state, json.dumps(result, allow_nan=False), operation_id))

    def recovery_required(self):
        with self.lock:
            return bool(self.db.execute("SELECT 1 FROM flags WHERE key='recovery' AND value=1").fetchone())

    def clear_recovery(self):
        with self.lock, self.db:
            self.db.execute("DELETE FROM flags WHERE key='recovery'")

    def clear_account_results(self):
        """Retain deduplication tombstones so old requests cannot target a new VIN."""
        with self.lock, self.db:
            self.db.execute("UPDATE operations SET state='failed',result=?",
                            (json.dumps({'error': {'code': 'account_reset'}}),))
            self.db.execute("DELETE FROM flags WHERE key='recovery'")

    def close(self):
        self.db.close()
