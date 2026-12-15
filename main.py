#!/usr/bin/env python3
"""FitGirl Bottles & Steam Manager — GTK4 + libadwaita Desktop Application for Fedora Linux."""

from __future__ import annotations

from pathlib import Path
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from core.config import ConfigManager
from ui.window import MainWindow

APP_ID = "io.github.fitgirl.BottlesSteamManager"


class FitGirlBottlesApp(Adw.Application):
    """Main libadwaita application."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.config = ConfigManager()
        self._main_window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self._load_css()

    def _load_css(self) -> None:
        css_path = Path(__file__).resolve().parent / "ui" / "style.css"
        if not css_path.is_file():
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(css_path))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    def do_activate(self) -> None:
        if self._main_window is None:
            self._main_window = MainWindow(self, self.config)
        self._main_window.present()


def main() -> int:
    app = FitGirlBottlesApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
