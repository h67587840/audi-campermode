"""Atomic private file writes for configured vehicle identity."""

from .private_storage import atomic_text


def private_write(path, data):
    with atomic_text(path) as stream:
        stream.write(data)
