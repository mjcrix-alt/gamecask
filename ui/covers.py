"""Load cover images, and remember them."""

from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf


def load_full_cover(path: Path) -> Gdk.Texture:
    """A cover at its own size. Raises `GLib.Error` or `OSError` if it cannot be read."""
    return _load_full(str(path), path.stat().st_mtime_ns)


@lru_cache(maxsize=64)
def _load_full(path: str, _modified: int) -> Gdk.Texture:
    return Gdk.Texture.new_from_filename(path)


def load_cover_texture(path: Path, width: int, height: int) -> Gdk.Texture:
    """A texture that covers `width` x `height`, at double resolution for HiDPI screens.

    Safe to call from any thread. Raises `GLib.Error` or `OSError` if it cannot be read.
    """
    return _load(str(path), path.stat().st_mtime_ns, width * 2, height * 2)


@lru_cache(maxsize=256)
def _load(path: str, _modified: int, width: int, height: int) -> Gdk.Texture:
    _, full_width, full_height = GdkPixbuf.Pixbuf.get_file_info(path)
    scale = min(1.0, max(width / full_width, height / full_height)) if full_width and full_height else 1.0
    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
        path, math.ceil(full_width * scale) or -1, math.ceil(full_height * scale) or -1, False
    )
    layout = Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
    return Gdk.MemoryTexture.new(
        pixbuf.get_width(), pixbuf.get_height(), layout, pixbuf.read_pixel_bytes(), pixbuf.get_rowstride()
    )
