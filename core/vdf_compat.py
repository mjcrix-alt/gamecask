"""Read and write Valve's VDF files safely, using the `vdf` library."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any

import vdf


def create_bak_backup(file_path: str | Path) -> Path | None:
    """Create a `.bak` backup of `file_path` if `file_path` exists.

    Returns the backup Path, or None if the source file did not exist yet.
    """
    src = Path(file_path)
    if not src.is_file():
        return None
    bak = src.with_name(f"{src.name}.bak")
    shutil.copy2(src, bak)
    return bak


def to_signed_int32(val: int) -> int:
    """Convert an unsigned or signed 32-bit integer into signed 32-bit range [-2^31, 2^31-1].

    Python's `vdf.binary_dumps` packs `int` values with `<i` (signed 32-bit). Steam's
    Non-Steam shortcut AppIDs have bit 31 set (`crc32 | 0x80000000`), so converting to
    signed int32 produces the exact 4 little-endian bytes Steam expects without raising
    `struct.error`.
    """
    masked = int(val) & 0xFFFFFFFF
    if masked >= 0x80000000:
        return masked - 0x100000000
    return masked


def to_unsigned_uint32(val: int) -> int:
    """Convert a signed/unsigned 32-bit integer into unsigned 32-bit range [0, 2^32-1]."""
    return int(val) & 0xFFFFFFFF


def _signed_ints(obj: dict[str, Any]) -> dict[str, Any]:
    """Ensure all 32-bit ints fit `<i` before passing to `vdf.binary_dumps`."""
    cleaned: dict[str, Any] = {}
    for k, v in obj.items():
        if isinstance(v, dict):
            cleaned[k] = _signed_ints(v)
        elif isinstance(v, bool):
            cleaned[k] = int(v)
        elif isinstance(v, int) and 0x80000000 <= v <= 0xFFFFFFFF:
            cleaned[k] = to_signed_int32(v)
        else:
            cleaned[k] = v
    return cleaned


def binary_loads(data: bytes) -> dict[str, Any]:
    """Parse a binary VDF such as `shortcuts.vdf`."""
    return vdf.binary_loads(data) if data else {}


def binary_dumps(obj: dict[str, Any]) -> bytes:
    return vdf.binary_dumps(_signed_ints(obj))


def text_loads(text: str) -> dict[str, Any]:
    """Parse a text VDF such as `localconfig.vdf`."""
    return vdf.loads(text) if text.strip() else {}


def text_dumps(obj: dict[str, Any]) -> str:
    return vdf.dumps(obj, pretty=True)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write binary data to `path`, preserving existing permissions when possible."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to `path`."""
    atomic_write_bytes(path, text.encode("utf-8"))
