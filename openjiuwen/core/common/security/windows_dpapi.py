# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Small, bytes-only adapter for Windows CurrentUser DPAPI.

``context`` is a caller-visible description and is verified when decrypting.
Use ``optional_entropy`` for application-specific authenticated context. Both
operations forbid UI and never request LocalMachine scope.
"""

import ctypes
import os
from typing import Optional


class DPAPIError(RuntimeError):
    """Base error for DPAPI operations."""


class DPAPIUnavailableError(DPAPIError):
    """Raised when DPAPI is not available on this platform."""


class DPAPIProtectionError(DPAPIError):
    """Raised when Windows cannot protect or unprotect the supplied bytes."""


class DPAPIContextMismatchError(DPAPIProtectionError):
    """Raised when the decrypted description differs from ``context``."""


_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_BYTE = ctypes.c_ubyte


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(_BYTE)),
    ]


def _validate_bytes(value: bytes, name: str) -> None:
    if not isinstance(value, bytes):
        raise TypeError(f"{name} must be bytes")


def _validate_context(context: Optional[str]) -> None:
    if context is not None and not isinstance(context, str):
        raise TypeError("context must be str or None")


def _blob_from_bytes(value: bytes) -> tuple[_DATA_BLOB, object]:
    # Windows rejects a null pbData even when cbData is zero.
    buffer = (_BYTE * max(1, len(value))).from_buffer_copy(value or b"\x00")
    blob = _DATA_BLOB(
        cbData=len(value),
        pbData=ctypes.cast(buffer, ctypes.POINTER(_BYTE)),
    )
    return blob, buffer


def _load_windows_api():
    if os.name != "nt":
        raise DPAPIUnavailableError("Windows DPAPI is only available on Windows")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def protect_data(
        data: bytes,
        *,
        context: Optional[str] = None,
        optional_entropy: Optional[bytes] = None,
) -> bytes:
    """Protect bytes for the current Windows user.

    Args:
        data: Plaintext bytes to protect.
        context: Optional DPAPI description, checked again by ``unprotect_data``.
        optional_entropy: Optional additional application-specific entropy. The
            same value is required for unprotection.

    Raises:
        DPAPIUnavailableError: The current platform is not Windows.
        DPAPIProtectionError: Windows rejected the protection request.
    """
    _validate_bytes(data, "data")
    _validate_context(context)
    if optional_entropy is not None:
        _validate_bytes(optional_entropy, "optional_entropy")

    crypt32, kernel32 = _load_windows_api()
    input_blob, input_buffer = _blob_from_bytes(data)
    entropy_blob = entropy_buffer = None
    entropy_pointer = None
    if optional_entropy is not None:
        entropy_blob, entropy_buffer = _blob_from_bytes(optional_entropy)
        entropy_pointer = ctypes.byref(entropy_blob)

    output_blob = _DATA_BLOB()
    ctypes.set_last_error(0)
    succeeded = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        context,
        entropy_pointer,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    # Keep the Python-owned native buffers alive through the Windows call.
    _ = input_buffer, entropy_buffer
    if not succeeded:
        error_code = ctypes.get_last_error()
        raise DPAPIProtectionError(f"CryptProtectData failed with Windows error {error_code}")

    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            if output_blob.cbData:
                ctypes.memset(output_blob.pbData, 0, output_blob.cbData)
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


def unprotect_data(
        data: bytes,
        *,
        context: Optional[str] = None,
        optional_entropy: Optional[bytes] = None,
) -> bytes:
    """Unprotect CurrentUser DPAPI bytes without displaying UI.

    The expected ``context`` and ``optional_entropy`` must match those used for
    protection. Any platform, authentication, or context failure is explicit;
    this function never returns the input bytes as a fallback.
    """
    _validate_bytes(data, "data")
    _validate_context(context)
    if optional_entropy is not None:
        _validate_bytes(optional_entropy, "optional_entropy")

    crypt32, kernel32 = _load_windows_api()
    input_blob, input_buffer = _blob_from_bytes(data)
    entropy_blob = entropy_buffer = None
    entropy_pointer = None
    if optional_entropy is not None:
        entropy_blob, entropy_buffer = _blob_from_bytes(optional_entropy)
        entropy_pointer = ctypes.byref(entropy_blob)

    output_blob = _DATA_BLOB()
    description = ctypes.c_wchar_p()
    ctypes.set_last_error(0)
    succeeded = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        ctypes.byref(description),
        entropy_pointer,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    _ = input_buffer, entropy_buffer
    if not succeeded:
        error_code = ctypes.get_last_error()
        raise DPAPIProtectionError(f"CryptUnprotectData failed with Windows error {error_code}")

    try:
        actual_context = description.value
        context_matches = actual_context == context
        if context is None:
            # Windows may return an empty string when no description was supplied.
            context_matches = actual_context in (None, "")
        if not context_matches:
            raise DPAPIContextMismatchError("DPAPI context does not match")
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if description.value is not None:
            kernel32.LocalFree(ctypes.cast(description, ctypes.c_void_p))
        if output_blob.pbData:
            if output_blob.cbData:
                ctypes.memset(output_blob.pbData, 0, output_blob.cbData)
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


__all__ = [
    "DPAPIContextMismatchError",
    "DPAPIError",
    "DPAPIProtectionError",
    "DPAPIUnavailableError",
    "protect_data",
    "unprotect_data",
]
