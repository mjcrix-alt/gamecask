"""Downloads tab: live torrent progress with pause, resume, and cancel controls."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from core.downloader import DownloadItem, DownloadManager, DownloaderError
from core.installer import format_byte_size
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


class DownloadRow(Gtk.Box):
    """One download: title, progress bar, stats line, and action buttons."""

    def __init__(
        self,
        manager: DownloadManager,
        on_changed: Callable[[], None] | None = None,
        on_install: Callable[[DownloadItem], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_bottom=6)
        self.manager = manager
        self.download_id = ""
        self._is_paused = False
        self.on_changed = on_changed
        self.on_install = on_install
        self._item: DownloadItem | None = None

        header = Gtk.Box(spacing=8)
        self.title_label = Gtk.Label(xalign=0, hexpand=True, ellipsize=3, css_classes=["heading"])
        self.state_label = Gtk.Label(xalign=1, css_classes=["dim-label", "caption"])
        header.append(self.title_label)
        header.append(self.state_label)
        self.append(header)

        self.progress_bar = Gtk.ProgressBar(show_text=False)
        self.progress_bar.set_size_request(-1, 8)
        self.append(self.progress_bar)

        footer = Gtk.Box(spacing=8)
        self.stats_label = Gtk.Label(xalign=0, hexpand=True, css_classes=["caption", "dim-label"])
        footer.append(self.stats_label)

        self.install_btn = Gtk.Button(label="Install")
        self.install_btn.add_css_class("suggested-action")
        self.install_btn.set_tooltip_text("Install this downloaded repack")
        self.install_btn.set_visible(False)
        self.install_btn.connect("clicked", lambda *_: self.on_install(self._item))
        footer.append(self.install_btn)

        self.pause_btn = Gtk.Button.new_from_icon_name("media-playback-pause-symbolic")
        self.pause_btn.set_tooltip_text("Pause")
        self.pause_btn.add_css_class("flat")
        self.pause_btn.connect("clicked", lambda *_: self._act("pause"))
        footer.append(self.pause_btn)

        self.cancel_btn = Gtk.Button.new_from_icon_name("process-stop-symbolic")
        self.cancel_btn.set_tooltip_text("Cancel and remove from the list")
        self.cancel_btn.add_css_class("flat")
        self.cancel_btn.connect("clicked", lambda *_: self._act("cancel"))
        footer.append(self.cancel_btn)

        self.append(footer)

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

    def update(self, item: DownloadItem) -> None:
        self._item = item
        self.download_id = item.id
        self.title_label.set_text(item.name or item.id[:8])
        self.state_label.set_text(_STATE_LABELS.get(item.state, item.state))
        self.progress_bar.set_fraction(min(max(item.progress, 0.0), 1.0))

        stats = [f"{format_byte_size(item.downloaded_bytes)} / {format_byte_size(item.total_bytes)}"]
        if item.state == "downloading" and item.download_rate > 0:
            stats.append(f"{format_byte_size(item.download_rate)}/s")
        if item.state == "downloading":
            stats.append(f"{item.num_peers} peers")
        if item.state == "error" and item.error:
            stats.append(item.error)
        self.stats_label.set_text(" • ".join(stats))

        is_paused = item.state == "paused"
        self._is_paused = is_paused
        self.pause_btn.set_icon_name("media-playback-start-symbolic" if is_paused else "media-playback-pause-symbolic")
        self.pause_btn.set_tooltip_text("Resume" if is_paused else "Pause")
        finished = item.state in ("completed", "cancelled")
        self.pause_btn.set_visible(not finished)
        self.cancel_btn.set_visible(item.state != "cancelled")
        self.progress_bar.set_show_text(finished and item.progress >= 1.0)
        self.install_btn.set_visible(item.state == "completed" and self.on_install is not None)


class DownloadsTab(Adw.Bin):
    def __init__(
        self,
        get_manager: Callable[[], DownloadManager | None],
        on_install: Callable[[DownloadItem], None] | None = None,
    ) -> None:
        super().__init__()
        self.get_manager = get_manager
        self.on_install = on_install
        self._rows: dict[str, DownloadRow] = {}
        self._refresh_scheduled = False

        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, margin_top=12, margin_start=12, margin_end=12)
        scrolled.set_child(self.list_box)

        self.status = Adw.StatusPage(
            icon_name="folder-download-symbolic",
            title="No Downloads Yet",
            description="Find games in the Discover tab and start a download.",
        )

        self._stack = Gtk.Stack()
        self._stack.add_named(self.status, "empty")
        self._stack.add_named(scrolled, "list")
        self._stack.set_visible_child_name("empty")
        self.set_child(self._stack)

    def _set_empty(self, empty: bool) -> None:
        self._stack.set_visible_child_name("empty" if empty else "list")

    # ------------------------------------------------------------------ refresh

    def schedule_refresh(self) -> None:
        """Coalesce rapid manager callbacks into a single UI-thread refresh."""
        if self._refresh_scheduled:
            return
        self._refresh_scheduled = True
        GLib.idle_add(self._do_refresh)

    def _do_refresh(self) -> None:
        self._refresh_scheduled = False
        manager = self.get_manager()
        if manager is None:
            return
        items = manager.list_downloads()
        self._set_empty(not items)

        seen = set()
        for item in items:
            row = self._rows.get(item.id)
            if row is None:
                row = DownloadRow(
                    manager,
                    on_changed=self.schedule_refresh,
                    on_install=self.on_install,
                )
                self._rows[item.id] = row
                self.list_box.append(row)
            row.update(item)
            seen.add(item.id)

        for download_id, row in list(self._rows.items()):
            if download_id not in seen:
                self.list_box.remove(row)
                del self._rows[download_id]
