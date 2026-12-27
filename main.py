#!/usr/bin/env python3
"""GameCask — GTK4 + libadwaita Desktop Application for Fedora Linux."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from core.config import ConfigManager
from ui.window import MainWindow

APP_ID = "io.github.mjcrix.GameCask"


class GameCaskApp(Adw.Application):
    """Main libadwaita application."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self.config = ConfigManager()
        self._main_window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        # GameCask's look is dark, like its website
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self._load_css()
        self._load_icon()

    def _load_icon(self) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            icons = Path(__file__).resolve().parent / "icons"
            Gtk.IconTheme.get_for_display(display).add_search_path(str(icons))
        Gtk.Window.set_default_icon_name(APP_ID)

    def _load_css(self) -> None:
        css_path = Path(__file__).resolve().parent / "ui" / "style.css"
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

    def do_open(self, files: list[Gio.File], _n_files: int, _hint: str) -> None:
        """Magnet links clicked in a browser arrive here, once GameCask is the handler for them."""
        self.activate()
        for file in files:
            uri = re.sub(r"(?i)^magnet:/+\?", "magnet:?", file.get_uri())  # GIO adds "///"
            if uri.lower().startswith("magnet:?"):
                self._main_window.open_magnet(uri)
                break


def main() -> int:
    if "--sync-service" in sys.argv:
        from core.sync_service import run

        run()
        return 0
    app = GameCaskApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
