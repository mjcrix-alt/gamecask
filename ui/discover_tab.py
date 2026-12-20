"""Discover tab: search the game catalog and send magnets to the download manager."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from core import catalog
from core.config import ConfigManager
from core.downloader import DownloadManager, DownloaderError
from ui.background import run_async
from ui.messages import plain_toast, show_error


class DiscoverTab(Adw.Bin):
    def __init__(
        self,
        config: ConfigManager,
        get_downloads_manager: Callable[[], DownloadManager],
        on_toast: Callable[[str], None] | None = None,
        db_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.get_downloads_manager = get_downloads_manager
        self.on_toast = on_toast
        self.db_path = db_path or catalog.DEFAULT_DB_PATH
        self._entries: list[dict] = []

        toolbar = Gtk.Box(spacing=8, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search catalog…", hexpand=True)
        self.search_entry.connect("search-changed", lambda *_: self._show_results(self._entries))
        toolbar.append(self.search_entry)

        self.sync_btn = Gtk.Button(label="Sync Sources", tooltip_text="Re-fetch all configured catalog sources")
        self.sync_btn.connect("clicked", self._on_sync_sources)
        toolbar.append(self.sync_btn)

        self.spinner = Gtk.Spinner()
        toolbar.append(self.spinner)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        left.append(toolbar)

        self.clamp = Adw.Clamp()
        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(self.clamp)
        left.append(scrolled)

        self.set_child(left)
        self._show_results([])

    # ------------------------------------------------------------------ display

    def _show_results(self, entries: list[dict]) -> None:
        self._entries = entries
        query = self.search_entry.get_text().strip().lower()
        visible = [e for e in entries if not query or query in e["title"].lower()]

        if not visible:
            self.clamp.set_child(
                Adw.StatusPage(
                    icon_name="system-software-install-symbolic",
                    title="Your Catalog Is Empty",
                    description="Add catalog source URLs in Preferences, then sync them here.",
                )
            )
            return

        group = Adw.PreferencesGroup()
        for entry in visible:
            row = Adw.ActionRow(title=entry["title"])
            subtitle_bits = [bit for bit in (entry["file_size"], entry["upload_date"], entry["source_name"]) if bit]
            row.set_subtitle(" • ".join(subtitle_bits))
            has_magnet = any(u.startswith("magnet:") for u in entry.get("uris", []))
            btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
            btn.set_valign(Gtk.Align.CENTER)
            btn.add_css_class("flat")
            btn.set_tooltip_text("Start downloading")
            btn.set_sensitive(has_magnet)
            btn.connect("clicked", self._on_download, entry)
            row.add_suffix(btn)
            group.add(row)
        self.clamp.set_child(group)

    def refresh(self) -> None:
        """Re-read the catalog database and show the latest entries."""
        try:
            self._show_results(catalog.search("", limit=500, db_path=self.db_path))
        except Exception:
            self._show_results(self._entries)

    # ------------------------------------------------------------------ actions

    def _on_sync_sources(self, _button: Gtk.Button) -> None:
        sources = self.config.settings.catalog_sources
        if not sources:
            show_error(
                self.get_root() or self,
                "No Catalog Sources",
                "Add at least one catalog source URL in Preferences → Catalog & Downloads.",
            )
            return

        self.sync_btn.set_sensitive(False)
        self.spinner.start()

        def sync_all() -> list[str]:
            errors = []
            for url in sources:
                try:
                    catalog.sync_source(url, db_path=self.db_path)
                except Exception as exc:
                    errors.append(f"{url}\n{exc}")
            return errors

        def done(errors: list[str], error: str) -> None:
            self.sync_btn.set_sensitive(True)
            self.spinner.stop()
            parent = self.get_root() or self
            if error:
                show_error(parent, "Sync Failed", error)
            elif errors:
                show_error(parent, "Sync Finished With Problems", "\n\n".join(errors))
            elif self.on_toast:
                self.on_toast("Catalog sync complete.")
            self.refresh()

        run_async(sync_all, done)

    def _on_download(self, _button: Gtk.Button, entry: dict) -> None:
        magnets = [u for u in entry.get("uris", []) if u.startswith("magnet:")]
        if not magnets:
            show_error(self.get_root() or self, "No Magnet Link", "This catalog entry has no magnet URI to download.")
            return

        try:
            manager = self.get_downloads_manager()
            if manager is None:
                return
            manager.add_magnet(
                magnets[0],
                Path(self.config.settings.downloads_dir) / entry["title"],
                name=entry["title"],
            )
        except DownloaderError as exc:
            show_error(self.get_root() or self, "Could Not Start Download", str(exc))
            return
        if self.on_toast:
            self.on_toast(f"Downloading: {entry['title']}")
