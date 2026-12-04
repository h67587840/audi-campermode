"""Assertions and fixtures for filesystem permissions on both platforms."""
import os

import pytest

from audi_campermode.private_storage import open_private, validate_directory


def assert_private(path, mode):
    if os.name == "nt":
        if mode == 0o700:
            validate_directory(path)
        else:
            os.close(open_private(path, validate=True))
    else:
        assert path.stat().st_mode & 0o777 == mode


def relax_file_permissions(path):
    if os.name != "nt":
        path.chmod(0o644)
        return
    # Recreate with the parent DACL. Windows rejects an unprotected
    # credential file even when the inherited entries happen to be private.
    contents = path.read_bytes()
    path.unlink()
    path.write_bytes(contents)


def make_symlink(path, target, **options):
    try:
        path.symlink_to(target, **options)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows requires Developer Mode or SeCreateSymbolicLinkPrivilege")
        raise
