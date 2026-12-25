"""Filename, date, and path helpers. All stored paths are relative to the backup folder."""

from __future__ import annotations

import ctypes
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SPACES = re.compile(r"\s+")
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_CONTENT_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
    "image/tiff": ".tiff",
    "image/x-adobe-dng": ".dng",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "application/zip": ".zip",
}


def _limit_name(name: str, max_len: int) -> str:
    if len(name) <= max_len:
        return name
    stem, ext = os.path.splitext(name)
    if len(ext) > 16:
        stem, ext = name, ""
    keep = max(1, max_len - len(ext))
    return stem[:keep].rstrip(" .") + ext


def sanitize_filename(name: str | None, fallback: str = "file", max_len: int = 150) -> str:
    """Return one safe filename (not a path) for Windows, macOS, and Linux."""
    if not name:
        name = fallback
    name = str(name).replace("\\", "/").rstrip("/").split("/")[-1]
    name = _INVALID_CHARS.sub("_", name)
    name = _SPACES.sub(" ", name).strip().rstrip(" .")
    if not name or name in {".", ".."}:
        name = fallback
    name = _limit_name(name, max_len).rstrip(" .")
    if not name:
        name = fallback
    stem, ext = os.path.splitext(name)
    if stem.upper() in _RESERVED:
        name = "_" + name
    elif not stem:
        name = "_" + name
    return _limit_name(name, max_len)


def sanitize_album_name(title: str | None, fallback: str = "Album") -> str:
    """Return a safe folder name for an album. Illegal characters become underscores."""
    text = (title or "").strip()
    text = _INVALID_CHARS.sub("_", text)
    text = _SPACES.sub(" ", text).strip().rstrip(" .")
    if not text or text in {".", ".."}:
        text = fallback
    text = _limit_name(text, 80).rstrip(" .") or fallback
    if text.split(".")[0].upper() in _RESERVED:
        text = "_" + text
    return text


def split_collision_name(name: str, number: int) -> str:
    stem, ext = os.path.splitext(name)
    tagged = f"{stem} ({number}){ext}"
    return _limit_name(tagged, 170)


def unique_component(name: str, used_casefold: set[str], max_len: int = 170) -> str:
    """Return name, or 'name (2).ext' etc. so it does not collide (case-insensitive)."""
    candidate = _limit_name(name, max_len)
    if candidate.casefold() not in used_casefold:
        return candidate
    stem, ext = os.path.splitext(candidate)
    number = 2
    while True:
        tag = f" ({number})"
        keep = max(1, max_len - len(ext) - len(tag))
        candidate = f"{stem[:keep].rstrip(' .')}{tag}{ext}"
        if candidate.casefold() not in used_casefold:
            return candidate
        number += 1


def filename_from_content_disposition(value: str | None) -> str | None:
    if not value:
        return None
    # RFC 5987: filename*=UTF-8''encoded
    match = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", value, re.IGNORECASE)
    if match:
        from urllib.parse import unquote

        raw = match.group(2).strip().strip('"')
        try:
            return unquote(raw, encoding=match.group(1) or "utf-8", errors="replace")
        except LookupError:
            return unquote(raw)
    match = re.search(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', value, re.IGNORECASE)
    if match:
        return match.group(1).replace('\\"', '"').replace("\\\\", "\\")
    match = re.search(r"filename\s*=\s*([^;]+)", value, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip('"')
    return None


def extension_for_content_type(content_type: str | None) -> str:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return _CONTENT_EXTENSIONS.get(mime, ".bin")


def is_zip_file(path: str | os.PathLike[str]) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(4) in (b"PK\x03\x04", b"PK\x05\x06")
    except OSError:
        return False


def parse_wiz_global_data(html: str) -> dict:
    """Read window.WIZ_global_data from the Photos bootstrap page."""
    match = re.search(r"window\.WIZ_global_data\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.DOTALL)
    if not match:
        match = re.search(r"window\.WIZ_global_data\s*=\s*(\{.*?\})\s*;\s*</script>", html, re.DOTALL)
    if not match:
        raise ValueError("WIZ_global_data not found in the Photos page")
    data = json.loads(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("WIZ_global_data is not an object")
    return data


def _valid_ms(value) -> bool:
    return isinstance(value, (int, float)) and 0 < value < 253402300799000


def capture_datetime(taken_ts, tz_offset=None, upload_ts=None) -> tuple[datetime, str]:
    """Return (local capture time, source). Falls back to upload time, then 1970-01-01 UTC."""
    offset = (
        timedelta(milliseconds=tz_offset)
        if isinstance(tz_offset, (int, float)) and abs(tz_offset) <= 86_400_000
        else timedelta(0)
    )
    zone = timezone(offset)
    for value, source in ((taken_ts, "taken"), (upload_ts, "upload")):
        if _valid_ms(value):
            try:
                return datetime.fromtimestamp(value / 1000.0, tz=zone), source
            except (OverflowError, OSError, ValueError):
                continue
    return datetime(1970, 1, 1, tzinfo=timezone.utc), "unknown"


def library_folder(rel_path: str) -> str:
    """Relative folder part of a stored path, e.g. 'Library/2024/05'."""
    return rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""


def posix_join(*parts: str) -> str:
    return "/".join(part.strip("/\\") for part in parts if part.strip("/\\"))


def rel_to_abs(target: Path, rel_path: str) -> Path:
    return target.joinpath(*[part for part in rel_path.replace("\\", "/").split("/") if part])


def abs_to_rel(target: Path, path: Path) -> str:
    return path.resolve().relative_to(target.resolve()).as_posix()


def human_size(value) -> str:
    if value is None:
        return "?"
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(amount) < 1024 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{amount:.1f} TiB"


def set_file_times(path: str | os.PathLike[str], when: datetime) -> None:
    """Set access/modification time and, on Windows, creation time. Best effort for creation time."""
    timestamp = when.timestamp()
    os.utime(path, (timestamp, timestamp))
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        set_file_time = kernel32.SetFileTime
        set_file_time.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        set_file_time.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        # FILE_WRITE_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL.
        handle = create_file(str(path), 0x0100, 0x7, None, 3, 0x80, None)
        if not handle or handle == wintypes.HANDLE(-1).value:
            return
        try:
            ticks = int((timestamp + 11644473600) * 10_000_000)
            file_time = wintypes.FILETIME(ticks & 0xFFFFFFFF, (ticks >> 32) & 0xFFFFFFFF)
            set_file_time(handle, ctypes.byref(file_time), None, None)
        finally:
            close_handle(handle)
    except Exception:
        # os.utime above already set the modification time. Creation time is a bonus.
        pass
