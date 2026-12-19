"""Helpers for showing text that may contain `&` or `<` (game titles, paths, errors)."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk


def plain_toast(text: str, timeout: int = 5) -> Adw.Toast:
    """A toast that shows `text` literally instead of parsing it as markup."""
    return Adw.Toast(title=text, use_markup=False, timeout=timeout)


def show_error(parent: Gtk.Widget, heading: str, body: str) -> None:
    """Show an error in a dialog, for messages too long for a one-line toast."""
    alert = Adw.AlertDialog.new(heading, body)
    alert.add_response("ok", "OK")
    alert.present(parent)
