"""Windows per-user DPAPI encryption. Never serialize new plaintext keys."""
import base64
import ctypes
import os
from ctypes import wintypes


class Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _convert(data: bytes, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise OSError("Windows user profile is required")
    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.cast(buf, ctypes.c_void_p))
    out = Blob()
    api = ctypes.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
        raise OSError("无法访问当前 Windows 用户的凭据。")
    try:
        return ctypes.string_at(out.data, out.length)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


def protect(value: str) -> str:
    return base64.b64encode(_convert(value.encode(), False)).decode("ascii")


def reveal(value: str) -> str:
    return _convert(base64.b64decode(value, validate=True), True).decode()
