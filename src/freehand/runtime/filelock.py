"""Advisory file locks with flock(2)'s meaning on every OS. Standard library only, Python 3.9.

Windows has no flock; LockFileEx gives shared and exclusive locks, but they are mandatory: a locked range cannot be
read or written through another handle. The lock is therefore taken on one byte far past the end of the file, which
no read or write ever reaches, so a lock file may hold data that others read without locking.
"""
from __future__ import annotations

import os
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

_kernel32: Any = None
if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p), ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.POINTER(_Overlapped)]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

_LOCKFILE_FAIL_IMMEDIATELY, _LOCKFILE_EXCLUSIVE_LOCK = 0x1, 0x2
_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING = 33, 997
_FAR = 0x7FFFFFFF                                 # high DWORD of the locked byte's offset: 8 EiB, past any file


def _fd(f: Any) -> int:
    return f if isinstance(f, int) else f.fileno()


def _overlapped() -> Any:
    o = _Overlapped()
    o.OffsetHigh = _FAR
    return o


def lock(f: Any, exclusive: bool = True, blocking: bool = True) -> None:
    """Lock the open file *f* (a file object or a descriptor). Without *blocking*, raises BlockingIOError when another
    holds a conflicting lock. A lock is held per open file, so a second open in the same process conflicts too."""
    if _kernel32 is not None:
        flags = (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0) | (0 if blocking else _LOCKFILE_FAIL_IMMEDIATELY)
        handle = msvcrt.get_osfhandle(_fd(f))
        if not _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(_overlapped())):
            err = ctypes.get_last_error()
            if err in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
                raise BlockingIOError(err, "the file is locked by another process")
            raise ctypes.WinError(err)
        return
    if fcntl is not None:
        fcntl.flock(_fd(f), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (0 if blocking else fcntl.LOCK_NB))


def unlock(f: Any) -> None:
    if _kernel32 is not None:
        _kernel32.UnlockFileEx(msvcrt.get_osfhandle(_fd(f)), 0, 1, 0, ctypes.byref(_overlapped()))
        return
    if fcntl is not None:
        fcntl.flock(_fd(f), fcntl.LOCK_UN)
