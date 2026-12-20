"""Discover tab: search the game catalog and send magnets to the download manager."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gtk, Pango

from core import catalog
from core.config import ConfigManager
from core.downloader import DownloadManager, DownloaderError
from core.models import sanitize_windows_dir_name
from core.steamgriddb import SteamGridDBClient
from ui.background import run_async
from ui.messages import show_error

PAGE_SIZE = 50
SEARCH_DELAY_MS = 150
SORT_OPTIONS: list[tuple[str, str]] = [("newest", "Newest"), ("title", "Title A–Z")]
COVER_WIDTH, COVER_HEIGHT = 48, 64
COVER_TIMEOUT = 10  # seconds


def default_cover_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "gamecask" / "discover_covers"


def row_markup(entry: dict) -> tuple[str, str]:
    """The title and subtitle of a catalog entry, escaped for `Adw.ActionRow`."""
    details = (entry["file_size"], catalog.format_upload_date(entry["upload_date"]), entry["source_name"])
    subtitle = " • ".join(bit for bit in details if bit)
    return GLib.markup_escape_text(entry["title"]), GLib.markup_escape_text(subtitle)


def count_text(shown: int, total: int, query: str) -> str:
    """The status line above the results, e.g. `Showing 50 of 7,428 games`."""
    if query:
        noun = "result" if total == 1 else "results"
        amount = f"Showing {shown:,} of {total:,}" if shown < total else f"{total:,}"
        return f'{amount} {noun} for "{query}"'
    return f"Showing {shown:,} of {total:,} {'game' if total == 1 else 'games'}"


def load_cover_texture(path: Path) -> Gdk.Texture:
    """Decode a cover at thumbnail size (doubled for HiDPI). Safe to call from any thread."""
    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), COVER_WIDTH * 2, -1, True)
    layout = Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
    return Gdk.MemoryTexture.new(
        pixbuf.get_width(), pixbuf.get_height(), layout, pixbuf.read_pixel_bytes(), pixbuf.get_rowstride()
    )


class CoverThumbnail(Adw.Bin):
    """A fixed-size rounded cover, showing a generic icon until it has a texture."""

    def __init__(self) -> None:
        super().__init__(valign=Gtk.Align.CENTER, margin_top=6, margin_bottom=6)
        self.add_css_class("discover-cover")
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.icon = Gtk.Image(icon_name="applications-games-symbolic", pixel_size=24)
        self.icon.set_size_request(COVER_WIDTH, COVER_HEIGHT)
        # An overlaid picture does not affect the size, whatever the size of its texture
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        overlay = Gtk.Overlay(child=self.icon)
        overlay.add_overlay(self.picture)
        self.set_child(overlay)

    def set_texture(self, texture: Gdk.Texture) -> None:
        self.picture.set_paintable(texture)
        self.icon.clear()


class DiscoverTab(Adw.Bin):
    def __init__(
        self,
        config: ConfigManager,
        get_downloads_manager: Callable[[], DownloadManager],
        on_toast: Callable[[str], None] | None = None,
        db_path: Path | None = None,
        cover_cache_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.get_downloads_manager = get_downloads_manager
        self.on_toast = on_toast
        self.db_path = db_path or catalog.DEFAULT_DB_PATH
        self.cover_cache_dir = cover_cache_dir or default_cover_cache_dir()

        self._shown: list[dict] = []
        self._total_count = 0
        self._query = ""  # what is on screen, which can lag behind the search entry
        self._sort = SORT_OPTIONS[0][0]
        self._search_timer = 0

        self._render_generation = 0
        self._covers: list[CoverThumbnail] = []  # one per shown entry
        self._cover_futures: list[Future] = []
        self._cover_client: SteamGridDBClient | None = None
        self._cover_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="discover-cover")

        toolbar = Gtk.Box(spacing=8, margin_top=12, margin_bottom=6, margin_start=12, margin_end=12)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search catalog…", hexpand=True)
        self.search_entry.set_search_delay(0)  # GTK's own delay would add to ours
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activated)
        toolbar.append(self.search_entry)

        self.sort_dropdown = Gtk.DropDown.new_from_strings([label for _, label in SORT_OPTIONS])
        self.sort_dropdown.set_tooltip_text("Sort order")
        self.sort_dropdown.connect("notify::selected", lambda *_: self.refresh())
        toolbar.append(self.sort_dropdown)

        self.sync_btn = Gtk.Button(label="Sync Sources", tooltip_text="Re-fetch all configured catalog sources")
        self.sync_btn.connect("clicked", self._on_sync_sources)
        toolbar.append(self.sync_btn)

        self.spinner = Gtk.Spinner()
        toolbar.append(self.spinner)

        self.count_label = Gtk.Label(
            xalign=0, ellipsize=Pango.EllipsizeMode.END, visible=False, margin_start=14, margin_end=14, margin_bottom=6
        )
        self.count_label.add_css_class("caption")
        self.count_label.add_css_class("dim-label")

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        left.append(toolbar)
        left.append(self.count_label)

        self.clamp = Adw.Clamp()
        self.clamp.set_maximum_size(920)
        self.scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_child(self.clamp)
        left.append(self.scrolled)

        self.load_more_btn = Gtk.Button(
            label="Load More", halign=Gtk.Align.CENTER, margin_top=18, margin_bottom=6
        )
        self.load_more_btn.add_css_class("pill")
        self.load_more_btn.connect("clicked", self._on_load_more)

        self.set_child(left)
        self.connect("unrealize", self._on_unrealize)
        self._show_empty_state(has_entries=False)

    def _on_unrealize(self, *_args: object) -> None:
        self._cancel_search_timer()
        self._start_generation()  # so quitting does not wait for every queued cover

    # ------------------------------------------------------------------ search

    def _cancel_search_timer(self) -> None:
        if self._search_timer:
            GLib.source_remove(self._search_timer)
            self._search_timer = 0

    def _on_search_changed(self, *_args: object) -> None:
        self._cancel_search_timer()
        self._search_timer = GLib.timeout_add(SEARCH_DELAY_MS, self._on_search_timeout)

    def _on_search_timeout(self) -> bool:
        self._search_timer = 0
        self.refresh()
        return GLib.SOURCE_REMOVE

    def _on_search_activated(self, *_args: object) -> None:
        self.refresh()

    # ------------------------------------------------------------------ display

    def refresh(self) -> None:
        """Show the first page of results for the current search text and sort order."""
        self._cancel_search_timer()
        query = self.search_entry.get_text().strip()
        sort = SORT_OPTIONS[self.sort_dropdown.get_selected()][0]
        try:
            total = catalog.count(query, db_path=self.db_path)
            entries = catalog.search(query, limit=PAGE_SIZE, sort=sort, db_path=self.db_path)
            has_entries = bool(total) or catalog.count(db_path=self.db_path) > 0
        except (sqlite3.Error, OSError) as exc:
            self._show_read_error(exc)
            return

        self._start_generation()
        self._query, self._sort, self._total_count = query, sort, total
        self._shown = []
        self.scrolled.get_vadjustment().set_value(0)
        if not entries:
            self._show_empty_state(has_entries)
            return

        self.results_group = Adw.PreferencesGroup()
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, margin_start=12, margin_end=12, margin_top=6, margin_bottom=18
        )
        content.append(self.results_group)
        if (old_parent := self.load_more_btn.get_parent()) is not None:
            old_parent.remove(self.load_more_btn)
        content.append(self.load_more_btn)
        self.clamp.set_child(content)
        self._append_entries(entries)

    def _on_load_more(self, _button: Gtk.Button) -> None:
        try:
            entries = catalog.search(
                self._query, limit=PAGE_SIZE, offset=len(self._shown), sort=self._sort, db_path=self.db_path
            )
        except (sqlite3.Error, OSError) as exc:
            self._show_read_error(exc)
            return
        if not entries:  # the catalog shrank since the first page was read
            self._total_count = len(self._shown)
        self._append_entries(entries)

    def _append_entries(self, entries: list[dict]) -> None:
        client = self._get_cover_client()
        for entry in entries:
            cover = CoverThumbnail()
            self.results_group.add(self._build_row(entry, cover))
            self._covers.append(cover)
            # The worker gets an index, not the widget: GTK widgets must not be freed in a thread
            self._cover_futures.append(
                self._cover_pool.submit(
                    self._load_cover, client, entry["title"], self._render_generation, len(self._covers) - 1
                )
            )
        self._shown.extend(entries)
        self.load_more_btn.set_visible(len(self._shown) < self._total_count)
        self.count_label.set_text(count_text(len(self._shown), self._total_count, self._query))
        self.count_label.set_visible(True)

    def _build_row(self, entry: dict, cover: CoverThumbnail) -> Adw.ActionRow:
        title, subtitle = row_markup(entry)
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        row.add_prefix(cover)
        btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        btn.set_valign(Gtk.Align.CENTER)
        btn.add_css_class("flat")
        btn.set_tooltip_text("Start downloading")
        btn.set_sensitive(any(u.startswith("magnet:") for u in entry["uris"]))
        btn.connect("clicked", self._on_download, entry)
        row.add_suffix(btn)
        return row

    def _show_empty_state(self, has_entries: bool) -> None:
        self.count_label.set_visible(False)
        if has_entries:
            page = Adw.StatusPage(
                icon_name="system-search-symbolic",
                title="No Matching Games",
                description=GLib.markup_escape_text(f'Nothing in your catalog matches "{self._query}".'),
            )
        else:
            page = Adw.StatusPage(
                icon_name="system-software-install-symbolic",
                title="Your Catalog Is Empty",
                description="Add catalog source URLs in Preferences, then sync them here.",
            )
        self.clamp.set_child(page)

    def _show_read_error(self, exc: Exception) -> None:
        """Keep the current results on screen, and say why they were not updated."""
        self.count_label.set_text(f"Could not read the catalog: {exc}")
        self.count_label.set_visible(True)

    # ------------------------------------------------------------------ covers

    def _start_generation(self) -> None:
        """Drop all pending covers: the rows they were for are about to go away."""
        self._render_generation += 1
        for future in self._cover_futures:
            future.cancel()
        self._cover_futures.clear()
        self._covers.clear()

    def _get_cover_client(self) -> SteamGridDBClient:
        api_key = self.config.settings.steamgriddb_api_key.strip()
        if self._cover_client is None or self._cover_client.api_key != api_key:
            self._cover_client = SteamGridDBClient(api_key, timeout=COVER_TIMEOUT)
        return self._cover_client

    def _load_cover(self, client: SteamGridDBClient, title: str, generation: int, index: int) -> None:
        """Runs in a worker thread."""
        if generation != self._render_generation:
            return
        path = client.fetch_discover_cover(title, self.cover_cache_dir)
        if path is None or generation != self._render_generation:
            return
        try:
            texture = load_cover_texture(path)
        except GLib.Error:
            client.discard_discover_cover(path)
            return
        GLib.idle_add(self._apply_cover, generation, index, texture)

    def _apply_cover(self, generation: int, index: int, texture: Gdk.Texture) -> bool:
        if generation == self._render_generation:
            self._covers[index].set_texture(texture)
        return GLib.SOURCE_REMOVE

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
            self._cover_client = None  # syncing also retries covers that were not found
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
                Path(self.config.settings.downloads_dir) / sanitize_windows_dir_name(entry["title"]),
                name=entry["title"],
            )
        except DownloaderError as exc:
            show_error(self.get_root() or self, "Could Not Start Download", str(exc))
            return
        if self.on_toast:
            self.on_toast(f"Downloading: {entry['title']}")
