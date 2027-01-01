from __future__ import annotations

import ctypes
from ctypes import wintypes
import os

TARGET = "RealMinute/desktop/gemini"
DATABASE_TARGET = "RealMinute/desktop/postgres"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class WindowsCredentialStore:
    def __init__(self, target: str = TARGET) -> None:
        self.target = target
        api = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer = ctypes.POINTER(_Credential)
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer)]
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = [pointer, wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        api.CredFree.restype = None
        self._api = api

    def read(self) -> str | None:
        found = ctypes.POINTER(_Credential)()
        if not self._api.CredReadW(self.target, CRED_TYPE_GENERIC, 0, ctypes.byref(found)):
            return self._missing_or_raise(None)
        try:
            entry = found.contents
            return ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize).decode("utf-8")
        finally:
            self._api.CredFree(found)

    def write(self, secret: str) -> None:
        raw = secret.encode("utf-8")
        blob = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        entry = _Credential(Type=CRED_TYPE_GENERIC, TargetName=self.target, CredentialBlobSize=len(raw),
                            CredentialBlob=blob, Persist=CRED_PERSIST_LOCAL_MACHINE, UserName="RealMinute")
        if not self._api.CredWriteW(ctypes.byref(entry), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def delete(self) -> None:
        if not self._api.CredDeleteW(self.target, CRED_TYPE_GENERIC, 0):
            self._missing_or_raise(None)

    @staticmethod
    def _missing_or_raise(value):
        error = ctypes.get_last_error()
        if error != ERROR_NOT_FOUND:
            raise ctypes.WinError(error)
        return value


def default_store() -> WindowsCredentialStore | None:
    return WindowsCredentialStore() if os.name == "nt" else None


def old_store() -> WindowsCredentialStore | None:
    return WindowsCredentialStore(f"{TARGET}-old") if os.name == "nt" else None


def shared_store() -> WindowsCredentialStore | None:
    return WindowsCredentialStore(f"{TARGET}-shared") if os.name == "nt" else None


def account_store(account: str) -> WindowsCredentialStore | None:
    return WindowsCredentialStore(f"{TARGET}/{account}") if os.name == "nt" else None


def database_store() -> WindowsCredentialStore | None:
    return WindowsCredentialStore(DATABASE_TARGET) if os.name == "nt" else None
