"""Guvenlik yardimcilari: Windows DPAPI sirlari, oturum belirteci ve log maskeleme."""
from __future__ import annotations

import base64
import ctypes
import os
import re
import secrets
import sys
from ctypes import wintypes

DPAPI_PREFIX = "dpapi:"
APP_SESSION_TOKEN: str = os.environ.get("MTGA_COACH_TOKEN") or secrets.token_urlsafe(32)

_GEMINI_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")


def scrub_secrets(text: str | None) -> str:
    """Log ve hata mesajlarindaki olasi Gemini API anahtarlarini maskeler."""
    if not text:
        return ""
    return _GEMINI_KEY_RE.sub("AIza***REDACTED***", str(text))


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_encrypt_bytes(raw: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob), "MTGA_AI_Coach", None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise OSError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_decrypt_bytes(enc: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(enc, len(enc))
    in_blob = _DATA_BLOB(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise OSError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def protect_secret(plaintext: str) -> str:
    """Windows'ta sirri DPAPI ile sifreleyip 'dpapi:<base64>' olarak dondurur."""
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    if clean.startswith(DPAPI_PREFIX):
        return clean
    if sys.platform != "win32":
        return clean
    try:
        enc = _dpapi_encrypt_bytes(clean.encode("utf-8"))
        return DPAPI_PREFIX + base64.b64encode(enc).decode("ascii")
    except Exception:
        return clean


def unprotect_secret(stored: str | None) -> tuple[str, bool]:
    """Saklanan sirri cozer. (duz_metin, sifreli_tasima_gerekli_mi) doner."""
    raw = (stored or "").strip()
    if not raw:
        return "", False
    if raw.startswith(DPAPI_PREFIX):
        if sys.platform != "win32":
            return "", False
        try:
            enc = base64.b64decode(raw[len(DPAPI_PREFIX) :])
            return _dpapi_decrypt_bytes(enc).decode("utf-8"), False
        except Exception:
            return "", False
    # Eski duz metin anahtar -> Windows'ta ilk okumada DPAPI ile yeniden kaydet
    return raw, (sys.platform == "win32")
