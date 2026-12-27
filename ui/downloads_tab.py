"""Downloads tab: a torrent client. Add a magnet link, follow its progress, and install the result."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk
import os
import urllib.parse

from core.config import ConfigManager
from core.downloader import DownloadItem, DownloadManager, DownloaderError
from core.installer import format_byte_size
from core.models import clean_game_title, sanitize_windows_dir_name
from core.steamgriddb import SteamGridDBClient, title_cover_path
from ui.background import run_async
from ui.covers import load_cover_texture
from ui.library_view import chip, ghost_button, gradient_button, label, stagger
from ui.messages import show_error

_STATE_LABELS = {
    "queued": "Queued",
    "metadata": "Fetching metadata…",
    "downloading": "Downloading",
    "checking": "Checking files…",
    "completed": "Completed",
    "paused": "Paused",
    "error": "Error",
    "cancelled": "Cancelled",
}

_STATE_TONES = {
    "queued": "warn",
    "metadata": "info",
    "downloading": "info",
    "checking": "info",
    "completed": "good",
    "paused": "warn",
    "error": "bad",
    "cancelled": "bad",
}

_ACTIVE_STATES = frozenset({"queued", "metadata", "downloading", "checking"})
DOWNLOAD_COVER_W, DOWNLOAD_COVER_H = 46, 69


def format_eta(remaining_bytes: int, rate_bytes_per_sec: int) -> str:
    """Human-readable time remaining, or `""` when speed or size is unknown."""
    if remaining_bytes <= 0 or rate_bytes_per_sec <= 0:
        return ""
    seconds = int(remaining_bytes // rate_bytes_per_sec)
    if seconds < 60:
        return f"~{max(1, seconds)}s left"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"~{minutes}m left"
    hours, rem_mins = divmod(minutes, 60)
    return f"~{hours}h {rem_mins}m left" if rem_mins else f"~{hours}h left"


def download_stats_text(item: DownloadItem) -> str:
    """Formatted transfer summary line for a single download card."""
    if item.state == "error" and item.error:
        return item.error
    if item.total_bytes <= 0 and item.state in ("queued", "metadata"):
        base = "Connecting to peers and fetching torrent metadata…" if item.state == "metadata" else "Queued to start…"
        if item.num_peers > 0:
            return f"{base} · {item.num_peers} peer{'s' if item.num_peers != 1 else ''}"
        return base

    parts = [f"{format_byte_size(item.downloaded_bytes)} of {format_byte_size(item.total_bytes)}"]
    if item.state == "downloading" and item.download_rate > 0:
        parts.append(f"{format_byte_size(item.download_rate)}/s")
    if item.state in ("downloading", "metadata"):
        parts.append(f"{item.num_peers} peer{'s' if item.num_peers != 1 else ''}")
    return " · ".join(parts)


def _open_path_in_files(target: Path, parent_widget: Gtk.Widget) -> None:
    folder = target if target.is_dir() else target.parent
    try:
        folder.mkdir(parents=True, exist_ok=True)
        Gio.AppInfo.launch_default_for_uri(folder.resolve().as_uri(), None)
    except Exception as exc:
        show_error(parent_widget, "Could Not Open Folder", str(exc))



def default_cover_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "gamecask" / "download_covers"


def magnet_name(uri: str) -> str:
    """The name a magnet link gives its download, or "" if it gives none."""
    query = urllib.parse.urlsplit(uri.strip()).query
    return (urllib.parse.parse_qs(query).get("dn") or [""])[0].strip()


def is_magnet(uri: str) -> bool:
    """True for a magnet link that names a torrent by its hash."""
    uri = uri.strip()
    if not uri.lower().startswith("magnet:?"):
        return False
    topics = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query).get("xt") or []
    return any(t.lower().startswith(("urn:btih:", "urn:btmh:")) for t in topics)


class _SquareLayout(Gtk.LayoutManager):
    """Exact 1:1 height-for-width layout so square covers fill the full card width without side bars."""

    def __init__(self, min_size: int) -> None:
        super().__init__()
        self._min = min_size

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(
        self, _widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int
    ) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.VERTICAL and for_size > 0:
            side = max(self._min, for_size)
            return side, side, -1, -1
        return self._min, self._min, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, baseline: int) -> None:
        child = widget.get_first_child()
        while child is not None:
            if child.should_layout():
                child.allocate(width, height, baseline, None)
            child = child.get_next_sibling()


class CoverThumbnail(Adw.Bin):
    """A rounded cover frame that shows a game icon until a texture loads."""

    def __init__(
        self,
        width: int = DOWNLOAD_COVER_W,
        height: int = DOWNLOAD_COVER_H,
        *,
        expand_square: bool = False,
    ) -> None:
        super().__init__(valign=Gtk.Align.START if expand_square else Gtk.Align.CENTER)
        self.add_css_class("gc-download-cover")
        self.set_overflow(Gtk.Overflow.HIDDEN)

        # Keep an always-visible sizer box as the Overlay's main child so hiding
        # the placeholder icon never collapses the cover frame to 0x0.
        sizer = Gtk.Box(hexpand=expand_square, vexpand=expand_square)
        if not expand_square:
            sizer.set_size_request(width, height)

        icon_size = max(22, min(width, height) // 4)
        self.icon = Gtk.Image(
            icon_name="applications-games-symbolic",
            pixel_size=icon_size,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            css_classes=["gc-muted"],
        )
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        self.picture.set_can_shrink(True)

        overlay = Gtk.Overlay(child=sizer)
        overlay.add_overlay(self.icon)
        overlay.add_overlay(self.picture)
        overlay.set_clip_overlay(self.picture, True)

        if expand_square:
            self.set_hexpand(True)
            square = Gtk.Box(hexpand=True)
            square.set_layout_manager(_SquareLayout(width))
            square.append(overlay)
            self.set_child(square)
        else:
            self.set_child(overlay)

    def set_texture(self, texture: Gdk.Texture) -> None:
        self.picture.set_paintable(texture)
        self.icon.set_visible(False)



class DownloadRow(Gtk.Box):
    """One download card: cover thumbnail, title, state chip, progress bar, stats, and actions."""

    def __init__(
        self,
        manager: DownloadManager,
        on_changed: Callable[[], None] | None = None,
        on_install: Callable[[DownloadItem], None] | None = None,
        cover_cache_dir: Path | None = None,
        get_cover_client: Callable[[], SteamGridDBClient | None] | None = None,
    ) -> None:
        super().__init__(spacing=16, css_classes=["gc-card", "gc-download-card"])
        self.get_cover_client = get_cover_client
        self.manager = manager
        self.download_id = ""
        self._is_paused = False
        self.on_changed = on_changed
        self.on_install = on_install
        self.cover_cache_dir = cover_cache_dir or default_cover_cache_dir()
        self._item: DownloadItem | None = None
        self._loaded_cover_for = ""
        self._cover_requests: set[str] = set()

        self.cover = CoverThumbnail(DOWNLOAD_COVER_W, DOWNLOAD_COVER_H)
        self.append(self.cover)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, valign=Gtk.Align.CENTER)

        header = Gtk.Box(spacing=10)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        self.title_label = label("", "gc-tile-title", ellipsize=True)
        self.edition_label = label("", "gc-muted", "caption", ellipsize=True)
        self.edition_label.set_visible(False)
        titles.append(self.title_label)
        titles.append(self.edition_label)
        header.append(titles)

        self.state_chip = chip("Queued", "warn")
        self.state_chip.set_valign(Gtk.Align.CENTER)
        header.append(self.state_chip)

        controls = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)

        self.install_btn = Gtk.Button(
            child=Adw.ButtonContent(label="Install", icon_name="system-software-install-symbolic"),
            css_classes=["gc-primary"],
            valign=Gtk.Align.CENTER,
            tooltip_text="Install this game into Bottles & Steam",
            visible=False,
        )
        self.install_btn.connect("clicked", lambda *_: self.on_install and self._item and self.on_install(self._item))
        controls.append(self.install_btn)

        self.folder_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            css_classes=["gc-ghost", "gc-round-sm"],
            valign=Gtk.Align.CENTER,
            tooltip_text="Open download folder",
            visible=False,
        )
        self.folder_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Open download folder"])
        self.folder_btn.connect("clicked", self._on_open_item_folder)
        controls.append(self.folder_btn)

        self.pause_btn = Gtk.Button(
            icon_name="media-playback-pause-symbolic",
            css_classes=["gc-ghost", "gc-round-sm"],
            valign=Gtk.Align.CENTER,
            tooltip_text="Pause",
        )
        self.pause_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Pause download"])
        self.pause_btn.connect("clicked", lambda *_: self._act("pause"))
        controls.append(self.pause_btn)

        self.cancel_btn = Gtk.Button(
            icon_name="process-stop-symbolic",
            css_classes=["gc-danger", "gc-round-sm"],
            valign=Gtk.Align.CENTER,
            tooltip_text="Cancel download",
        )
        self.cancel_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Cancel download"])
        self.cancel_btn.connect("clicked", lambda *_: self._act("cancel"))
        controls.append(self.cancel_btn)

        header.append(controls)
        body.append(header)

        self.progress_bar = Gtk.ProgressBar(show_text=False)
        body.append(self.progress_bar)

        footer = Gtk.Box(spacing=12)
        self.stats_label = label("", "gc-muted", "caption", ellipsize=True)
        self.stats_label.set_hexpand(True)
        self.eta_label = label("", "gc-muted", "caption", xalign=1)
        footer.append(self.stats_label)
        footer.append(self.eta_label)
        body.append(footer)

        self.append(body)

    def _on_open_item_folder(self, *_args: object) -> None:
        if self._item is not None:
            _open_path_in_files(Path(self._item.save_path), self.get_root() or self)

    def _act(self, action: str) -> None:
        try:
            if action == "pause":
                if self._is_paused:
                    self.manager.resume(self.download_id)
                else:
                    self.manager.pause(self.download_id)
            else:
                self.manager.cancel(self.download_id)
        except DownloaderError as exc:
            show_error(self.get_root() or self, "Download Error", str(exc))
            return
        if self.on_changed:
            self.on_changed()

    def _maybe_load_cached_cover(self, raw_name: str) -> None:
        if not raw_name or raw_name == self._loaded_cover_for:
            return
        cached = title_cover_path(raw_name, self.cover_cache_dir)
        if not cached.is_file():
            client = self.get_cover_client() if self.get_cover_client else None
            if client is not None and raw_name not in self._cover_requests:
                self._cover_requests.add(raw_name)
                run_async(lambda: client.fetch_title_cover(raw_name, self.cover_cache_dir),
                          lambda path, _error: path and self._maybe_load_cached_cover(raw_name))
            return
        try:
            texture = load_cover_texture(cached, DOWNLOAD_COVER_W, DOWNLOAD_COVER_H)
        except (GLib.Error, OSError):
            return
        self.cover.set_texture(texture)
        self._loaded_cover_for = raw_name

    def update(self, item: DownloadItem) -> None:
        self._item = item
        self.download_id = item.id
        raw_name = item.name or item.id[:8]
        main_title = clean_game_title(raw_name) or raw_name
        edition = raw_name if main_title != raw_name else ""
        self.title_label.set_text(main_title)
        self.edition_label.set_text(edition)
        self.edition_label.set_visible(bool(edition))
        self.set_tooltip_text(f"{raw_name}\n{item.save_path}")
        self._maybe_load_cached_cover(item.name)

        state_text = _STATE_LABELS.get(item.state, item.state)
        self.state_chip.set_label(state_text)
        tone = _STATE_TONES.get(item.state, "")
        for tone_name in ("good", "warn", "info", "bad"):
            self.state_chip.remove_css_class(f"gc-{tone_name}")
        if tone:
            self.state_chip.add_css_class(f"gc-{tone}")

        for card_cls, enabled in (
            ("gc-download-active", item.state in ("downloading", "metadata", "checking")),
            ("gc-download-error", item.state == "error"),
            ("gc-download-dim", item.state == "cancelled"),
        ):
            if enabled:
                self.add_css_class(card_cls)
            else:
                self.remove_css_class(card_cls)

        fraction = min(max(item.progress, 0.0), 1.0)
        self.progress_bar.set_fraction(fraction)
        pct = int(round(fraction * 100))

        self.stats_label.set_text(download_stats_text(item))
        if item.state == "completed":
            self.eta_label.set_text("100% · Ready to install")
        elif item.state == "paused":
            self.eta_label.set_text(f"Paused · {pct}%")
        elif item.state == "cancelled":
            self.eta_label.set_text("Cancelled")
        elif item.state == "downloading":
            remaining = max(0, item.total_bytes - item.downloaded_bytes)
            eta = format_eta(remaining, item.download_rate)
            self.eta_label.set_text(f"{pct}% · {eta}" if eta else f"{pct}%")
        elif item.total_bytes > 0:
            self.eta_label.set_text(f"{pct}%")
        else:
            self.eta_label.set_text("")

        is_paused = item.state == "paused"
        self._is_paused = is_paused
        self.pause_btn.set_icon_name("media-playback-start-symbolic" if is_paused else "media-playback-pause-symbolic")
        self.pause_btn.set_tooltip_text("Resume" if is_paused else "Pause")
        self.pause_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Resume download" if is_paused else "Pause download"])

        finished = item.state in ("completed", "cancelled")
        self.pause_btn.set_visible(not finished)
        self.cancel_btn.set_visible(not finished)
        save_path = Path(item.save_path)
        self.folder_btn.set_visible(item.state != "cancelled" and (save_path.exists() or item.state == "completed"))
        self.install_btn.set_visible(item.state == "completed" and self.on_install is not None)


class DownloadsTab(Adw.Bin):
    def __init__(
        self,
        get_manager: Callable[[], DownloadManager | None],
        on_install: Callable[[DownloadItem], None] | None = None,
        config: ConfigManager | None = None,
        create_manager: Callable[[], DownloadManager | None] | None = None,
        on_open_preferences: Callable[[], None] | None = None,
        on_badge_changed: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__()
        self.get_manager = get_manager
        self.on_install = on_install
        self.config = config
        self.on_open_preferences = on_open_preferences
        self.create_manager = create_manager or get_manager
        self.on_badge_changed = on_badge_changed

        self._rows: dict[str, DownloadRow] = {}
        self._refresh_scheduled = False
        self._all_paused = False

        page = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=22,
            margin_top=8,
            margin_bottom=36,
            margin_start=36,
            margin_end=36,
        )

        # Page header matching Saves and Storage
        header = Gtk.Box(spacing=16, css_classes=["gc-rise"])
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        titles.append(label("Downloads", "gc-title-l"))
        titles.append(
            label(
                "Paste a magnet link, or open one from your browser. Finished downloads can be installed into Bottles and Steam.",
                "gc-muted",
                wrap=True,
            )
        )
        header.append(titles)

        actions = Gtk.Box(spacing=10, valign=Gtk.Align.CENTER)
        self.toggle_all_btn = Gtk.Button(
            label="Pause All",
            css_classes=["gc-ghost"],
            valign=Gtk.Align.CENTER,
            visible=False,
        )
        self.toggle_all_btn.connect("clicked", self._on_toggle_all)
        actions.append(self.toggle_all_btn)

        self.open_folder_btn = Gtk.Button(
            child=Adw.ButtonContent(label="Open Folder", icon_name="folder-open-symbolic"),
            css_classes=["gc-ghost"],
            valign=Gtk.Align.CENTER,
            tooltip_text="Open your downloads folder",
        )
        self.open_folder_btn.connect("clicked", self._on_open_downloads_dir)
        actions.append(self.open_folder_btn)

        add_btn = gradient_button("Add Magnet Link", "list-add-symbolic", self.ask_for_magnet)
        add_btn.set_valign(Gtk.Align.CENTER)
        actions.append(add_btn)

        header.append(actions)
        page.append(header)

        # 3-card overview strip (shown when downloads exist)
        self.overview_row = self._build_overview_cards()
        self.overview_row.set_visible(False)
        page.append(self.overview_row)

        # Queue section (shown when downloads exist)
        self.queue_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, visible=False)
        queue_header = Gtk.Box(spacing=12, css_classes=["gc-rise", "gc-d3"])
        queue_header.append(label("Queue", "gc-heading"))
        self.queue_summary_label = label("", "gc-muted", "caption")
        self.queue_summary_label.set_valign(Gtk.Align.BASELINE_CENTER)
        queue_header.append(self.queue_summary_label)
        self.queue_section.append(queue_header)

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.queue_section.append(self.list_box)
        page.append(self.queue_section)

        # Empty state (shown when no downloads exist)
        self.status = Adw.StatusPage(
            icon_name="folder-download-symbolic",
            title="No Downloads Yet",
            description="Paste a magnet link to start a download, or click one in your browser and choose GameCask.",
            css_classes=["gc-rise"],
            vexpand=True,
        )
        empty_buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        empty_buttons.append(gradient_button("Add Magnet Link", "list-add-symbolic", self.ask_for_magnet))
        if self.on_open_preferences is not None:
            empty_buttons.append(ghost_button("Download Settings", self.on_open_preferences))
        if empty_buttons.get_first_child() is not None:
            self.status.set_child(empty_buttons)
        page.append(self.status)

        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(page)
        self.set_child(scrolled)
        self._update_settings_card()

    def _build_overview_cards(self) -> Gtk.Widget:
        row = Gtk.Box(spacing=16, homogeneous=True)

        def make_card(index: int, icon_name: str, tone: str) -> tuple[Gtk.Box, Gtk.Image, Gtk.Label, Gtk.Label]:
            card = Gtk.Box(spacing=14, css_classes=["gc-card"])
            badge = Gtk.Image(icon_name=icon_name, css_classes=["gc-pc", f"gc-pc-{tone}"], valign=Gtk.Align.CENTER)
            card.append(badge)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
            title_lbl = label("", "gc-tile-title", ellipsize=True)
            note_lbl = label("", "gc-muted", "caption", wrap=True)
            text.append(title_lbl)
            text.append(note_lbl)
            card.append(text)
            return stagger(card, index), badge, title_lbl, note_lbl

        speed_card, _, self.speed_value_label, self.speed_note_label = make_card(
            1, "folder-download-symbolic", "orange"
        )
        queue_card, _, self.queue_value_label, self.queue_note_label = make_card(
            2, "drive-harddisk-symbolic", "purple"
        )
        setup_card, self.setup_badge, self.setup_value_label, self.setup_note_label = make_card(
            3, "emblem-system-symbolic", "green"
        )
        if self.on_open_preferences is not None:
            prefs_btn = Gtk.Button(
                icon_name="emblem-system-symbolic",
                tooltip_text="Download & proxy preferences",
                css_classes=["gc-ghost", "gc-round-sm"],
                valign=Gtk.Align.CENTER,
            )
            prefs_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Download & proxy preferences"])
            prefs_btn.connect("clicked", lambda *_: self.on_open_preferences and self.on_open_preferences())
            setup_card.append(prefs_btn)

        row.append(speed_card)
        row.append(queue_card)
        row.append(setup_card)
        return row

    def _update_settings_card(self) -> None:
        if self.config is None:
            self.setup_value_label.set_text("Downloads ready")
            self.setup_note_label.set_text("Click Install when a download completes")
            return

        s = self.config.settings
        self.setup_value_label.set_text("Auto-install on" if s.auto_install_downloads else "Manual install")
        proxy_note = f"SOCKS5 proxy ({s.proxy_host}:{s.proxy_port})" if s.proxy_enabled and s.proxy_host else "Direct connection"
        behavior_note = "installs when finished" if s.auto_install_downloads else "click Install when finished"
        self.setup_note_label.set_text(f"{proxy_note} · {behavior_note}")

        for tone_cls in ("gc-pc-green", "gc-pc-plain"):
            self.setup_badge.remove_css_class(tone_cls)
        self.setup_badge.add_css_class("gc-pc-green" if (s.auto_install_downloads or s.proxy_enabled) else "gc-pc-plain")

    def _set_empty(self, empty: bool) -> None:
        self.status.set_visible(empty)
        self.overview_row.set_visible(not empty)
        self.queue_section.set_visible(not empty)
        if empty:
            self.toggle_all_btn.set_visible(False)

    # ------------------------------------------------------------------ actions

    def _cover_client(self) -> SteamGridDBClient | None:
        key = self.config.settings.steamgriddb_api_key if self.config else ""
        if not key:
            return None
        if getattr(self, "_covers", None) is None or self._covers.api_key != key:
            self._covers = SteamGridDBClient(key)
        return self._covers

    def ask_for_magnet(self, uri: str = "") -> None:
        """Ask for a magnet link, filled in with `uri` (from the browser) or one on the clipboard."""
        entry = Gtk.Entry(placeholder_text="magnet:?xt=urn:btih:…", text=uri, activates_default=True)
        alert = Adw.AlertDialog(
            heading="Add a Magnet Link",
            body="Paste the magnet link of the torrent to download. It is saved to your downloads folder.",
            extra_child=entry,
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("add", "Download")
        alert.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        alert.set_default_response("add")
        alert.set_response_enabled("add", is_magnet(uri))
        entry.connect("changed", lambda e: alert.set_response_enabled("add", is_magnet(e.get_text())))
        alert.connect("response", lambda _a, r: r == "add" and self.add_magnet(entry.get_text()))
        if not uri:
            def pasted(clipboard: Gdk.Clipboard, result: Gio.AsyncResult) -> None:
                try:
                    text = clipboard.read_text_finish(result) or ""
                except GLib.Error:
                    return
                if is_magnet(text) and not entry.get_text():
                    entry.set_text(text.strip())
            self.get_clipboard().read_text_async(None, pasted)
        alert.present(self.get_root())

    def add_magnet(self, uri: str) -> None:
        uri = uri.strip()
        manager = self.create_manager()
        if manager is None:
            return
        name = magnet_name(uri)
        folder = sanitize_windows_dir_name(name) if name else "Download"
        downloads = Path(self.config.settings.downloads_dir) if self.config else Path.home() / "Downloads"
        try:
            manager.add_magnet(uri, downloads / folder, name=name)
        except DownloaderError as exc:
            show_error(self.get_root(), "Could Not Start Download", str(exc))
            return
        self.schedule_refresh()

    def _on_open_downloads_dir(self, *_args: object) -> None:
        if self.config is not None:
            target = Path(self.config.settings.downloads_dir)
        else:
            target = Path.home() / "Downloads" / "GameCask"
        _open_path_in_files(target, self.get_root() or self)

    def _on_toggle_all(self, *_args: object) -> None:
        manager = self.get_manager()
        if manager is None:
            return
        try:
            for item in manager.list_downloads():
                if self._all_paused and item.state == "paused":
                    manager.resume(item.id)
                elif not self._all_paused and item.state in _ACTIVE_STATES:
                    manager.pause(item.id)
        except DownloaderError as exc:
            show_error(self.get_root() or self, "Download Error", str(exc))
        self.schedule_refresh()

    # ------------------------------------------------------------------ refresh

    def schedule_refresh(self) -> None:
        """Coalesce rapid manager callbacks into a single UI-thread refresh."""
        if self._refresh_scheduled:
            return
        self._refresh_scheduled = True
        GLib.idle_add(self._do_refresh)

    def _do_refresh(self) -> bool:
        self._refresh_scheduled = False
        self._update_settings_card()
        manager = self.get_manager()
        if manager is None:
            self._set_empty(True)
            if self.on_badge_changed:
                self.on_badge_changed(0)
            return GLib.SOURCE_REMOVE

        items = manager.list_downloads()
        visible_items = [i for i in items if i.state != "cancelled"]
        self._set_empty(not visible_items)

        active = [i for i in visible_items if i.state in _ACTIVE_STATES]
        paused = [i for i in visible_items if i.state == "paused"]
        completed = [i for i in visible_items if i.state == "completed"]
        errored = [i for i in visible_items if i.state == "error"]

        if self.on_badge_changed:
            self.on_badge_changed(len(active))

        if visible_items:
            total_rate = sum(i.download_rate for i in active)
            total_peers = sum(i.num_peers for i in active)
            if active:
                self.speed_value_label.set_text(f"{format_byte_size(total_rate)}/s" if total_rate > 0 else "Connecting…")
                self.speed_note_label.set_text(
                    f"{len(active)} active · {total_peers} peer{'s' if total_peers != 1 else ''}"
                )
            elif paused:
                self.speed_value_label.set_text("Paused")
                self.speed_note_label.set_text(f"{len(paused)} paused download{'s' if len(paused) != 1 else ''}")
            else:
                self.speed_value_label.set_text("Idle")
                self.speed_note_label.set_text("All transfers finished")

            total_bytes = sum(i.total_bytes for i in visible_items)
            done_bytes = sum(i.downloaded_bytes for i in visible_items)
            if total_bytes > 0:
                overall_pct = int(round(min(1.0, done_bytes / total_bytes) * 100))
                self.queue_value_label.set_text(f"{format_byte_size(done_bytes)} of {format_byte_size(total_bytes)}")
                self.queue_note_label.set_text(
                    f"{overall_pct}% across {len(visible_items)} download{'s' if len(visible_items) != 1 else ''}"
                )
            else:
                self.queue_value_label.set_text(
                    f"{len(visible_items)} download{'s' if len(visible_items) != 1 else ''}"
                )
                self.queue_note_label.set_text("Fetching size information…")

            summary_bits = []
            if active:
                summary_bits.append(f"{len(active)} active")
            if paused:
                summary_bits.append(f"{len(paused)} paused")
            if completed:
                summary_bits.append(f"{len(completed)} completed")
            if errored:
                summary_bits.append(f"{len(errored)} failed")
            self.queue_summary_label.set_text(" · ".join(summary_bits))

            controllable = bool(active or paused)
            self.toggle_all_btn.set_visible(controllable)
            if controllable:
                self._all_paused = not active and bool(paused)
                self.toggle_all_btn.set_label("Resume All" if self._all_paused else "Pause All")

        seen = set()
        for idx, item in enumerate(visible_items):
            row = self._rows.get(item.id)
            if row is None:
                row = DownloadRow(
                    manager,
                    on_changed=self.schedule_refresh,
                    on_install=self.on_install,
                    get_cover_client=self._cover_client,
                )
                stagger(row, min(idx + 4, 10))
                self._rows[item.id] = row
                self.list_box.append(row)
            row.update(item)
            seen.add(item.id)

        for download_id, row in list(self._rows.items()):
            if download_id not in seen:
                self.list_box.remove(row)
                del self._rows[download_id]
        return GLib.SOURCE_REMOVE
