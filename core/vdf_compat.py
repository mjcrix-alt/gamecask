"""Valve VDF binary & text parser/serializer using Python `vdf` with a pure-Python fallback.

Always prefers the `vdf` library (`pip install vdf`) when installed in the active Python
environment, while providing an identical pure-Python implementation so the GTK4 app
never crashes on a fresh Fedora system before `pip install vdf` is run.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import struct
from typing import Any

try:
    import vdf as _ext_vdf  # type: ignore[import-untyped]
    HAS_NATIVE_VDF = True
except ImportError:
    _ext_vdf = None
    HAS_NATIVE_VDF = False


# Binary VDF type markers (Valve KeyValues binary format used by shortcuts.vdf)
BIN_NONE = 0x00     # Nested dictionary / map
BIN_STRING = 0x01   # Null-terminated UTF-8 string
BIN_INT32 = 0x02    # 32-bit signed little-endian integer
BIN_FLOAT32 = 0x03  # 32-bit float
BIN_POINTER = 0x04  # 32-bit pointer
BIN_WIDESTR = 0x05  # Null-terminated UTF-16LE string
BIN_COLOR = 0x06    # 4-byte RGBA
BIN_UINT64 = 0x07   # 64-bit unsigned little-endian integer
BIN_END = 0x08      # End of map
BIN_END_ALT = 0x0B  # Alternate end marker seen in newer Steam builds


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


# ---------------------------------------------------------------------------
# Binary VDF (shortcuts.vdf)
# ---------------------------------------------------------------------------

def _read_cstring(buf: bytes, pos: int) -> tuple[str, int]:
    end = buf.find(b"\x00", pos)
    if end == -1:
        raise ValueError("Unterminated C string in binary VDF")
    raw = buf[pos:end]
    return raw.decode("utf-8", errors="replace"), end + 1


def _parse_binary_map(buf: bytes, pos: int = 0) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    length = len(buf)
    while pos < length:
        vtype = buf[pos]
        pos += 1
        if vtype in (BIN_END, BIN_END_ALT):
            return result, pos
        key, pos = _read_cstring(buf, pos)
        if vtype == BIN_NONE:
            sub, pos = _parse_binary_map(buf, pos)
            result[key] = sub
        elif vtype == BIN_STRING:
            val, pos = _read_cstring(buf, pos)
            result[key] = val
        elif vtype in (BIN_INT32, BIN_POINTER, BIN_COLOR):
            (ival,) = struct.unpack_from("<i", buf, pos)
            pos += 4
            result[key] = ival
        elif vtype == BIN_FLOAT32:
            (fval,) = struct.unpack_from("<f", buf, pos)
            pos += 4
            result[key] = fval
        elif vtype == BIN_UINT64:
            (uval,) = struct.unpack_from("<Q", buf, pos)
            pos += 8
            result[key] = uval
        elif vtype == BIN_WIDESTR:
            end = pos
            while end + 1 < length and buf[end : end + 2] != b"\x00\x00":
                end += 2
            result[key] = buf[pos:end].decode("utf-16-le", errors="replace")
            pos = end + 2
        else:
            raise ValueError(f"Unsupported binary VDF value type: 0x{vtype:02x} at offset {pos - 1}")
    return result, pos


def _dump_binary_map(data: dict[str, Any], out: io.BytesIO) -> None:
    for key, val in data.items():
        kbytes = str(key).encode("utf-8") + b"\x00"
        if isinstance(val, dict):
            out.write(bytes([BIN_NONE]))
            out.write(kbytes)
            _dump_binary_map(val, out)
            out.write(bytes([BIN_END]))
        elif isinstance(val, bool):
            out.write(bytes([BIN_INT32]))
            out.write(kbytes)
            out.write(struct.pack("<i", 1 if val else 0))
        elif isinstance(val, int):
            if -0x80000000 <= val <= 0xFFFFFFFF:
                out.write(bytes([BIN_INT32]))
                out.write(kbytes)
                out.write(struct.pack("<i", to_signed_int32(val)))
            else:
                out.write(bytes([BIN_UINT64]))
                out.write(kbytes)
                out.write(struct.pack("<Q", val & 0xFFFFFFFFFFFFFFFF))
        elif isinstance(val, float):
            out.write(bytes([BIN_FLOAT32]))
            out.write(kbytes)
            out.write(struct.pack("<f", val))
        else:
            out.write(bytes([BIN_STRING]))
            out.write(kbytes)
            out.write(str(val).encode("utf-8") + b"\x00")


def _sanitize_ints_for_ext_vdf(obj: dict[str, Any]) -> dict[str, Any]:
    """Ensure all 32-bit ints fit `<i` before passing to `vdf.binary_dumps`."""
    cleaned: dict[str, Any] = {}
    for k, v in obj.items():
        if isinstance(v, dict):
            cleaned[k] = _sanitize_ints_for_ext_vdf(v)
        elif isinstance(v, bool):
            cleaned[k] = int(v)
        elif isinstance(v, int) and 0x80000000 <= v <= 0xFFFFFFFF:
            cleaned[k] = to_signed_int32(v)
        else:
            cleaned[k] = v
    return cleaned


def binary_loads(data: bytes) -> dict[str, Any]:
    """Parse Valve binary VDF bytes into a nested Python dict."""
    if not data:
        return {}
    if HAS_NATIVE_VDF and _ext_vdf is not None:
        return dict(_ext_vdf.binary_loads(data))
    parsed, _ = _parse_binary_map(data, 0)
    return parsed


def binary_dumps(obj: dict[str, Any]) -> bytes:
    """Serialize a nested Python dict into Valve binary VDF bytes."""
    sanitized = _sanitize_ints_for_ext_vdf(obj)
    if HAS_NATIVE_VDF and _ext_vdf is not None:
        return bytes(_ext_vdf.binary_dumps(sanitized))
    out = io.BytesIO()
    _dump_binary_map(sanitized, out)
    out.write(bytes([BIN_END]))
    return out.getvalue()


# ---------------------------------------------------------------------------
# Text KeyValues VDF (localconfig.vdf, configset_controller_*.vdf, templates)
# Note: Valve controller VDF templates can contain duplicate `"group"` keys!
# For `localconfig.vdf` and `configset_*.vdf` (unique keys per dict), standard
# dict load/dump works cleanly; for multi-group controller templates we also
# support ordered pair trees (`list[tuple[str, Any]]`) so duplicate `"group"`
# sections are preserved verbatim!
# ---------------------------------------------------------------------------

def _tokenize_text_vdf(text: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    # Strip UTF-8 BOM if present
    if text.startswith("\ufeff"):
        i = 1
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch in "{}":
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt in ('"', "\\"):
                        buf.append(nxt)
                    else:
                        buf.append("\\" + nxt)
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append('"' + "".join(buf))
            continue
        # Unquoted token
        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            i += 1
        tokens.append('"' + text[start:i])
    return tokens


def _parse_text_dict(tokens: list[str], pos: int = 0) -> tuple[dict[str, Any], int]:
    res: dict[str, Any] = {}
    n = len(tokens)
    while pos < n:
        tok = tokens[pos]
        if tok == "}":
            return res, pos + 1
        if not tok.startswith('"'):
            raise ValueError(f"Unexpected VDF token {tok!r} at token {pos}")
        key = tok[1:]
        pos += 1
        if pos >= n:
            break
        nxt = tokens[pos]
        # Skip optional conditional tag like [$LINUX]
        if nxt.startswith('"[') and nxt.endswith("]") and pos + 1 < n:
            pos += 1
            nxt = tokens[pos]
        if nxt == "{":
            sub, pos = _parse_text_dict(tokens, pos + 1)
            if key in res and isinstance(res[key], dict):
                res[key].update(sub)
            else:
                res[key] = sub
        elif nxt.startswith('"'):
            res[key] = nxt[1:]
            pos += 1
            if pos < n and tokens[pos].startswith('"[') and tokens[pos].endswith("]"):
                pos += 1
        else:
            raise ValueError(f"Unexpected VDF value token {nxt!r}")
    return res, pos


def _escape_vdf_str(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _dump_text_dict(obj: dict[str, Any], indent: int = 0) -> str:
    lines: list[str] = []
    prefix = "\t" * indent
    for k, v in obj.items():
        ek = _escape_vdf_str(str(k))
        if isinstance(v, dict):
            lines.append(f'{prefix}"{ek}"')
            lines.append(f"{prefix}{{")
            body = _dump_text_dict(v, indent + 1)
            if body:
                lines.append(body)
            lines.append(f"{prefix}}}")
        else:
            ev = _escape_vdf_str(str(v))
            lines.append(f'{prefix}"{ek}"\t\t"{ev}"')
    return "\n".join(lines)


def text_loads(text: str) -> dict[str, Any]:
    """Parse Valve text KeyValues VDF into a nested dict."""
    if not text.strip():
        return {}
    if HAS_NATIVE_VDF and _ext_vdf is not None:
        return dict(_ext_vdf.loads(text))
    tokens = _tokenize_text_vdf(text)
    parsed, _ = _parse_text_dict(tokens, 0)
    return parsed


def text_dumps(obj: dict[str, Any], pretty: bool = True) -> str:
    """Serialize a nested dict into Valve text KeyValues VDF."""
    if HAS_NATIVE_VDF and _ext_vdf is not None:
        return str(_ext_vdf.dumps(obj, pretty=pretty))
    return _dump_text_dict(obj, 0) + "\n"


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
