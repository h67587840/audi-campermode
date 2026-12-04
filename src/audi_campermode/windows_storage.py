"""Private storage primitives for a local NTFS filesystem."""
import errno
import msvcrt
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

import ntsecuritycon as rights
import pywintypes
import win32api
import win32con as win
import win32file
import win32security as security

_SHARE = win.FILE_SHARE_READ | win.FILE_SHARE_WRITE
_OPEN_FLAGS = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win.FILE_FLAG_BACKUP_SEMANTICS


@contextmanager
def win_errors(path):
    try:
        yield
    except pywintypes.error as error:
        number = error.winerror
        code = {2: errno.ENOENT, 3: errno.ENOENT, 5: errno.EACCES,
                32: errno.EACCES, 80: errno.EEXIST, 183: errno.EEXIST}.get(number, errno.EIO)
        raise OSError(code, error.strerror, str(path), number) from None


def user_sid():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def private_acl(directory=False):
    acl = security.ACL()
    inheritance = 3 if directory else 0  # Objects and containers inherit.
    user = user_sid()
    system = security.CreateWellKnownSid(security.WinLocalSystemSid, None)
    for sid in (user,) if user == system else (user, system):
        acl.AddAccessAllowedAceEx(security.ACL_REVISION, inheritance, rights.FILE_ALL_ACCESS, sid)
    return acl


def private_attributes(directory=False):
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    descriptor = attributes.SECURITY_DESCRIPTOR
    descriptor.SetSecurityDescriptorDacl(1, private_acl(directory), 0)
    sddl = security.ConvertSecurityDescriptorToStringSecurityDescriptor(
        descriptor, 1, security.DACL_SECURITY_INFORMATION)
    attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{security.ConvertSidToStringSid(user_sid())}" + sddl.replace("D:", "D:P", 1), 1)
    return attributes


def _handle(path, access, disposition=win.OPEN_EXISTING, attributes=None, *, share=_SHARE):
    return win32file.CreateFile(str(path), access, share, attributes, disposition, _OPEN_FLAGS, None)


def _check(handle, directory):
    info = win32file.GetFileInformationByHandle(handle)
    attributes, links = info[0], info[7]
    if (attributes & win.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(attributes & win.FILE_ATTRIBUTE_DIRECTORY) != directory
            or (not directory and links != 1)):
        raise ValueError("private_storage_unsafe_path")
    if not directory and win32file.GetFileType(handle) != win.FILE_TYPE_DISK:
        raise ValueError("private_storage_must_be_regular_file")


def _acl(handle, directory, *, protect):
    flags = security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION
    descriptor = security.GetSecurityInfo(handle, security.SE_FILE_OBJECT, flags)
    owner = descriptor.GetSecurityDescriptorOwner()
    if owner != user_sid():
        # An elevated Windows token can default newly created objects to the
        # Administrators group. Accept that owner only for effective members.
        administrators = security.CreateWellKnownSid(security.WinBuiltinAdministratorsSid, None)
        if owner != administrators or not security.CheckTokenMembership(None, administrators):
            raise ValueError("private_storage_wrong_owner")
    if _private_dacl(descriptor):
        return
    if not protect:
        raise ValueError("private_storage_unsafe_acl")
    security.SetSecurityInfo(handle, security.SE_FILE_OBJECT,
                             security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
                             None, None, private_acl(directory), None)
    # Verify that the filesystem actually applied the restriction before using it.
    if not _private_dacl(security.GetSecurityInfo(handle, security.SE_FILE_OBJECT, flags)):
        raise ValueError("private_storage_unsafe_acl")


def _private_dacl(descriptor):
    acl = descriptor.GetSecurityDescriptorDacl()
    if not descriptor.GetSecurityDescriptorControl()[0] & 0x1000 or acl is None:
        return False
    # Administrators already have take-ownership rights. OWNER RIGHTS applies
    # only to the owner, whose SID is checked separately.
    trusted = {security.ConvertSidToStringSid(user_sid()), "S-1-5-18", "S-1-5-32-544", "S-1-3-4"}
    entries = [acl.GetAce(index) for index in range(acl.GetAceCount())]
    return bool(entries) and all(
        len(entry) == 3 and entry[0][0] == security.ACCESS_ALLOWED_ACE_TYPE
        and security.ConvertSidToStringSid(entry[2]) in trusted
        for entry in entries
    )


def _reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return Path(part).is_reserved()


@contextmanager
def _file_handle(*args, **options):
    handle = _handle(*args, **options)
    try:
        yield handle
    finally:
        handle.Close()


def local_path(path):
    path = Path(os.path.abspath(path))
    if (len(path.drive) != 2 or path.drive[1] != ':' or any(
            ':' in part or part.endswith((' ', '.')) or _reserved(part)
            for part in path.parts[1:])):
        raise ValueError("private_storage_requires_local_path")
    return path


@contextmanager
def directories(path, *, create=False, protect=False, validate=False):
    path = local_path(path)
    with win_errors(path), ExitStack() as stack:
        if win32file.GetDriveType(path.anchor) != win.DRIVE_FIXED:
            raise ValueError("private_storage_requires_fixed_drive")
        if win32api.GetVolumeInformation(path.anchor)[4].upper() != "NTFS":
            raise ValueError("private_storage_requires_ntfs")
        if (protect or validate) and path == Path(path.anchor):
            raise ValueError("private_storage_requires_subdirectory")
        for part in reversed((path, *path.parents)):
            leaf = part == path and (protect or validate)
            access = rights.FILE_READ_ATTRIBUTES
            if leaf:
                access |= win.READ_CONTROL
                if protect:
                    access |= win.WRITE_DAC
            try:
                with win_errors(part):
                    handle = _handle(part, access, share=win.FILE_SHARE_READ)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    with win_errors(part):
                        win32file.CreateDirectory(str(part), private_attributes(True))
                except FileExistsError:
                    pass
                handle = _handle(part, access, share=win.FILE_SHARE_READ)
            stack.callback(handle.Close)
            _check(handle, True)
            if leaf:
                _acl(handle, True, protect=protect)
        yield path


def open_file(path, flags, *, protect=False, validate=False):
    path = local_path(path)
    access = win.GENERIC_READ
    if flags & (os.O_WRONLY | os.O_RDWR):
        access |= win.GENERIC_WRITE
    if validate or protect:
        access |= win.READ_CONTROL
    if protect:
        access |= win.WRITE_DAC
    disposition = win.OPEN_EXISTING
    if flags & os.O_CREAT:
        disposition = win.CREATE_NEW if flags & os.O_EXCL else win.OPEN_ALWAYS
    attributes = private_attributes() if flags & os.O_CREAT else None
    share = _SHARE
    if not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
        share |= win.FILE_SHARE_DELETE  # A reader can finish on the original file after replacement.
    with directories(path.parent), win_errors(path):
        with _file_handle(path, access, disposition, attributes, share=share) as handle:
            _check(handle, False)
            if protect or validate:
                _acl(handle, False, protect=protect)
            return msvcrt.open_osfhandle(handle.Detach(), flags & (os.O_WRONLY | os.O_RDWR) | os.O_BINARY | os.O_NOINHERIT)


def regular_file(path):
    path = local_path(path)
    with directories(path.parent), win_errors(path):
        with _file_handle(path, rights.FILE_READ_ATTRIBUTES) as handle:
            _check(handle, False)


def replace(source, destination):
    with win_errors(destination):
        win32file.MoveFileEx(str(source), str(destination),
                             win.MOVEFILE_REPLACE_EXISTING | win32file.MOVEFILE_WRITE_THROUGH)
