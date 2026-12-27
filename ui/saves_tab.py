"""Saves tab: sign in to Google Drive, and see and sync each game's saves."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from core.cloud import DriveStore
from core.config import ConfigManager
from core.installer import format_byte_size
from core.models import InstalledGame
from core.savesync import CloudGame, SaveStatus, SaveSync, pc_name
from core import sync_service
from ui.background import run_async
from ui.library_view import chip, label, picture, stagger
from ui.messages import show_error

STATE_TEXT = {
    "synced": "Up to date",
    "upload": "Changed on this PC",
    "download": "Newer save in the cloud",
    "conflict": "Changed on both PCs",
    "choose": "Choose which saves to keep",
    "confirm": "Is this the same game?",
    "no-saves": "No saves found yet",
    "running": "Running",
    "not-installed": "Not installed on this PC",
}
STATE_TONE = {"synced": "good", "upload": "warn", "download": "info", "conflict": "warn", "choose": "warn", "confirm": "info", "running": "info"}
PC_TONES = ("orange", "blue", "green", "purple")
MAIN_PY = Path(__file__).resolve().parent.parent / "main.py"


def ago(timestamp: float) -> str:
    seconds = max(0, time.time() - timestamp)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%-d %b %Y, %H:%M")


class SavesTab(Gtk.Box):
    def __init__(self, config: ConfigManager, on_toast: Callable[[str], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.config = config
        self.on_toast = on_toast
        self.store = DriveStore(config.config_dir, config.data_dir)
        self.sync = SaveSync(config, self.store)
        self._busy = False
        self.refresh()

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------

    def _set_page(self, widget: Gtk.Widget) -> None:
        if child := self.get_first_child():
            self.remove(child)
        widget.set_vexpand(True)
        self.append(widget)

    def refresh(self) -> None:
        if not self.store.signed_in:
            self._show_sign_in()
            return
        self._set_page(Adw.StatusPage(title="Checking Saves…", child=Adw.Spinner(width_request=40, height_request=40)))
        run_async(self._load, self._show_games)

    def _show_sign_in(self) -> None:
        s = self.config.settings
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, halign=Gtk.Align.FILL)
        button = Gtk.Button(label="Sign In to Google Drive", halign=Gtk.Align.CENTER, css_classes=["gc-primary"])
        cancel = Gtk.Button(label="Cancel", halign=Gtk.Align.CENTER, css_classes=["pill"], visible=False)
        cancel.connect("clicked", lambda *_: self.store.cancel_sign_in())
        app = Adw.PreferencesGroup()
        own = Adw.ExpanderRow(
            title="Use Your Own Google App",
            subtitle="Optional. Only if you would rather not use GameCask's.",
            expanded=bool(s.google_client_id),
        )
        client_id = Adw.EntryRow(title="Client ID", text=s.google_client_id)
        client_secret = Adw.PasswordEntryRow(title="Client Secret", text=s.google_client_secret)
        own.add_row(client_id)
        own.add_row(client_secret)
        app.add(own)
        button.connect("clicked", lambda b: self._on_sign_in(b, cancel, client_id.get_text(), client_secret.get_text()))
        box.append(button)
        box.append(cancel)
        box.append(app)
        self._set_page(
            Adw.StatusPage(
                icon_name="gamecask-cloud-saves-symbolic",
                title="Sync Saves Between Your PCs",
                description=(
                    "GameCask keeps a copy of your games' saves in a GameCask folder in your Google Drive, "
                    "and brings them to your other PCs. It can only see files it creates, never the rest of your Drive."
                ),
                child=Adw.Clamp(maximum_size=560, child=box),
            )
        )

    def _on_sign_in(self, button: Gtk.Button, cancel: Gtk.Button, client_id: str, client_secret: str) -> None:
        self.config.settings.google_client_id = client_id.strip()
        self.config.settings.google_client_secret = client_secret.strip()
        self.config.save_settings()
        button.set_sensitive(False)
        button.set_label("Finish signing in in your browser…")
        cancel.set_visible(True)

        def done(_result: None, error: str) -> None:
            cancel.set_visible(False)
            if error:
                button.set_sensitive(True)
                button.set_label("Sign In to Google Drive")
                if error != "Sign-in cancelled.":
                    show_error(self.get_root(), "Could Not Sign In", error)
                return
            if self.config.settings.background_save_sync:
                self._set_background(True)
            self.refresh()
            self._ask_pc_name()

        run_async(lambda: self.store.sign_in(client_id, client_secret), done)

    def _ask_pc_name(self) -> None:
        entry = Gtk.Entry(text=pc_name(self.config), activates_default=True)
        alert = Adw.AlertDialog(
            heading="Name This PC",
            body="It is shown next to saves synced from this PC, so you can tell your PCs apart.",
            extra_child=entry,
        )
        alert.add_response("ok", "Save")
        alert.set_default_response("ok")
        alert.connect("response", lambda *_: (self._save_pc_name(entry.get_text()), self.refresh()))
        alert.present(self.get_root())

    def _load(self) -> tuple[dict[str, CloudGame], list[SaveStatus]]:
        cloud = self.sync.cloud_games()
        statuses = [self.sync.status(game, cloud) for game in self.config.games]
        linked = {s.cloud.key for s in statuses if s.cloud}
        statuses += [SaveStatus(None, entry, "not-installed") for key, entry in cloud.items() if key not in linked]
        return cloud, statuses

    def _show_games(self, result: tuple | None, error: str) -> None:
        if result is None:
            button = Gtk.Button(label="Try Again", halign=Gtk.Align.CENTER, css_classes=["gc-ghost"])
            button.connect("clicked", lambda *_: self.refresh())
            self._set_page(Adw.StatusPage(title="Could Not Reach Google Drive", description=GLib.markup_escape_text(error), child=button))
            return
        cloud, statuses = result
        statuses = sorted(statuses, key=lambda s: (s.game is None, (s.game.title if s.game else s.cloud.title).lower()))
        # Each PC gets a colour, so the version history shows where saves came from
        pcs = sorted({v["pc"] for entry in cloud.values() for v in entry.index.get("versions") or []} | {pc_name(self.config)})
        self._pc_tone = {pc: PC_TONES[i % len(PC_TONES)] for i, pc in enumerate(pcs)}

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22, margin_top=8, margin_bottom=36,
                       margin_start=36, margin_end=36)
        header = Gtk.Box(spacing=16, css_classes=["gc-rise"])
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        titles.append(label("Saves", "gc-title-l"))
        titles.append(label("Kept in the GameCask folder of your Google Drive, and brought to every PC you sign in on.",
                            "gc-muted", wrap=True))
        header.append(titles)
        sync_all = Gtk.Button(label="Sync All Now", css_classes=["gc-primary"], valign=Gtk.Align.CENTER)
        sync_all.connect("clicked", lambda *_: self._sync_all(statuses))
        header.append(sync_all)
        page.append(header)
        page.append(self._pc_cards(cloud))

        page.append(stagger(label("Games", "gc-heading"), 3))
        if not statuses:
            page.append(label("Install or import games, and their saves will appear here.", "gc-muted"))
        for index, status in enumerate(statuses):
            page.append(stagger(self._row(status), index + 4))
        self._set_page(Gtk.ScrolledWindow(child=page, hscrollbar_policy=Gtk.PolicyType.NEVER))

    def _pc_cards(self, cloud: dict[str, CloudGame]) -> Gtk.Widget:
        row = Gtk.Box(spacing=16, homogeneous=True)
        this_pc = pc_name(self.config)

        def card(index: int, letter: str, tone: str, title: str, note: str, extra: Gtk.Widget | None) -> Gtk.Box:
            box = Gtk.Box(spacing=14, css_classes=["gc-card"])
            box.append(label(letter, "gc-pc", f"gc-pc-{tone}", xalign=0.5))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
            text.append(label(title, "gc-tile-title", wrap=True))
            text.append(label(note, "gc-muted", "caption", wrap=True))
            box.append(text)
            if extra:
                box.append(extra)
            return stagger(box, index)

        rename = Gtk.Button(icon_name="document-edit-symbolic", tooltip_text="Rename this PC",
                            css_classes=["gc-ghost", "gc-round"], valign=Gtk.Align.CENTER)
        rename.update_property([Gtk.AccessibleProperty.LABEL], ["Rename this PC"])
        rename.connect("clicked", lambda *_: self._ask_pc_name())
        row.append(card(1, this_pc[:1].upper(), self._pc_tone.get(this_pc, "orange"), f"{this_pc} · this PC",
                        "Shown next to saves this PC uploads", rename))

        switch = Gtk.Switch(active=self.config.settings.background_save_sync and sync_service.is_installed(),
                            valign=Gtk.Align.CENTER, tooltip_text="Sync in the background")
        switch.update_property([Gtk.AccessibleProperty.LABEL], ["Sync in the background"])
        switch.connect("notify::active", lambda sw, _p: self._set_background(sw.get_active()))
        row.append(card(2, "↻", "plain", "Sync in the background",
                        "Uploads when you quit a game, even when GameCask is closed", switch))

        total = sum((e.latest or {}).get("size", 0) for e in cloud.values())
        sign_out = Gtk.Button(label="Sign Out", css_classes=["gc-danger"], valign=Gtk.Align.CENTER)
        sign_out.connect("clicked", self._on_sign_out)
        row.append(card(3, "G", "plain", "Google Drive",
                        f"{len(cloud)} game{'s' if len(cloud) != 1 else ''} · {format_byte_size(total)} of saves", sign_out))
        return row

    def _save_pc_name(self, name: str) -> None:
        self.config.settings.pc_name = name.strip()
        self.config.save_settings()
        self.on_toast("PC name saved.")

    def _set_background(self, enabled: bool) -> None:
        self.config.settings.background_save_sync = enabled
        self.config.save_settings()
        try:
            sync_service.install(MAIN_PY) if enabled else sync_service.uninstall()
        except Exception as exc:
            show_error(self.get_root(), "Background Sync Not Changed", str(exc))

    def _on_sign_out(self, *_args: object) -> None:
        alert = Adw.AlertDialog(
            heading="Sign Out of Google Drive?",
            body="Saves stop syncing on this PC. The saves already in your Drive are kept.",
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("out", "Sign Out")
        alert.set_response_appearance("out", Adw.ResponseAppearance.DESTRUCTIVE)

        def answered(_alert: Adw.AlertDialog, response: str) -> None:
            if response == "out":
                sync_service.uninstall()
                self.store.sign_out()
                self.refresh()

        alert.connect("response", answered)
        alert.present(self.get_root())

    # ------------------------------------------------------------------
    # Game rows
    # ------------------------------------------------------------------

    def _row(self, status: SaveStatus) -> Gtk.Widget:
        title = status.game.title if status.game else status.cloud.title
        latest = status.cloud.latest if status.cloud and status.state != "confirm" else None
        if latest:
            detail = f"Synced {ago(latest['synced_at'])} from {latest['pc']} · {format_byte_size(latest['size'])}"
        else:
            detail = "Not in the cloud yet"
        state = "Ready to upload" if status.state == "upload" and not latest else STATE_TEXT[status.state]
        row = Gtk.Box(spacing=16, css_classes=["gc-card", "gc-save-row"])
        cover = status.game.cover_vertical_path if status.game else ""
        row.append(picture(cover if cover and Path(cover).is_file() else None, 40, 60, "gc-thumb", "cover-frame"))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        text.set_size_request(230, -1)
        text.append(label(title, "gc-tile-title", ellipsize=True))
        text.append(label(detail, "gc-muted", "caption", wrap=True))
        row.append(text)
        status_chip = chip(state, STATE_TONE.get(status.state, ""))
        status_chip.set_valign(Gtk.Align.CENTER)
        row.append(status_chip)
        row.append(Gtk.Box(hexpand=True))

        if status.cloud and status.state != "confirm":
            history = Gtk.Box(spacing=5, valign=Gtk.Align.CENTER)
            for index, version in enumerate((status.cloud.index.get("versions") or [])[:5]):
                pc = version.get("pc", "?")
                chip_ = label(pc[:1].upper(), "gc-pc-chip", f"gc-pc-{self._pc_tone.get(pc, 'plain')}", xalign=0.5)
                chip_.set_tooltip_text(f"{pc} · {ago(version['synced_at'])}")
                history.append(stagger(chip_, min(index + 6, 10), "gc-pop"))
            history.update_property([Gtk.AccessibleProperty.LABEL], ["Last save versions, newest first"])
            row.append(history)

        action = {
            "upload": ("Upload", self._sync_one),
            "download": ("Download", self._sync_one),
            "conflict": ("Sync", self._sync_one),
            "choose": ("Choose…", self._choose),
            "confirm": ("Check…", self._confirm),
        }.get(status.state)
        if action and status.game:
            button = Gtk.Button(label=action[0], valign=Gtk.Align.CENTER, css_classes=["gc-ghost"])
            button.connect("clicked", lambda *_: action[1](status))
            row.append(button)
        if status.cloud and status.state != "confirm":
            row.append(self._menu(status))
        return row

    def _menu(self, status: SaveStatus) -> Gtk.MenuButton:
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        items = [("Earlier Versions…", lambda: self._versions(status)), ("Save a Copy…", lambda: self._save_copy(status)),
                 ("Delete From Cloud…", lambda: self._delete(status))]
        for label, callback in items:
            item = Gtk.Button(label=label, css_classes=["flat"])
            item.get_child().set_xalign(0)
            item.connect("clicked", lambda _b, cb=callback: (popover.popdown(), cb()))
            box.append(item)
        popover.set_child(box)
        return Gtk.MenuButton(icon_name="view-more-symbolic", popover=popover, valign=Gtk.Align.CENTER, css_classes=["flat"])

    def _run(self, work: Callable[[], object], done_text: str) -> None:
        if self._busy:
            return
        self._busy = True

        def done(_result: object, error: str) -> None:
            self._busy = False
            if error:
                show_error(self.get_root(), "Saves Not Synced", error)
            else:
                self.on_toast(done_text)
            self.refresh()

        run_async(work, done)

    def _sync_one(self, status: SaveStatus) -> None:
        self._run(lambda: self.sync.sync(status.game), f"Synced '{status.game.title}'.")

    def _sync_all(self, statuses: list[SaveStatus]) -> None:
        def work() -> None:
            for status in statuses:
                if status.game and status.state in ("upload", "download", "conflict"):
                    self.sync.sync(status.game)

        self._run(work, "Saves synced.")

    def _choose(self, status: SaveStatus) -> None:
        latest = status.cloud.latest
        alert = Adw.AlertDialog(
            heading=f"Which Saves for {status.game.title}?",
            body=(
                f"This PC and the cloud have different saves, and they have not been synced before.\n\n"
                f"Cloud: played {when(latest['played_at'])} on {latest['pc']}.\n\n"
                "The saves you do not keep are backed up, not deleted."
            ),
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("local", "Keep This PC's")
        alert.add_response("cloud", "Use the Cloud's")
        alert.connect("response", lambda _a, r: r in ("local", "cloud") and self._run(
            lambda: self.sync.sync(status.game, prefer=r), f"Synced '{status.game.title}'."))
        alert.present(self.get_root())

    def _confirm(self, status: SaveStatus) -> None:
        latest = status.cloud.latest
        alert = Adw.AlertDialog(
            heading="Is This the Same Game?",
            body=(
                f"The cloud has saves for '{status.cloud.title}', last played on {latest['pc']}. "
                f"It may be a different version or release of '{status.game.title}'."
            ),
        )
        alert.add_response("no", "Different Game")
        alert.add_response("yes", "Same Game")
        alert.set_response_appearance("yes", Adw.ResponseAppearance.SUGGESTED)

        def answered(_alert: Adw.AlertDialog, response: str) -> None:
            self.sync.confirm_match(status.game, status.cloud.key if response == "yes" else None)
            self.refresh()

        alert.connect("response", answered)
        alert.present(self.get_root())

    def _versions(self, status: SaveStatus) -> None:
        dialog = Adw.Dialog(title="Earlier Versions", content_width=520, content_height=420)
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            description="GameCask keeps the last five. Restoring one backs up your current saves first."
        )
        for version in status.cloud.index.get("versions") or []:
            row = Adw.ActionRow(
                title=when(version["played_at"]),
                subtitle=GLib.markup_escape_text(f"From {version['pc']} • {format_byte_size(version['size'])}"),
            )
            if status.game:
                button = Gtk.Button(label="Restore", valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _b, v=version: (dialog.close(), self._run(
                    lambda: self.sync.restore_version(status.game, status.cloud.key, v["file"]),
                    f"Restored '{status.game.title}'.")))
                row.add_suffix(button)
            group.add(row)
        page.add(group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        dialog.set_child(view)
        dialog.present(self.get_root())

    def _save_copy(self, status: SaveStatus) -> None:
        picker = Gtk.FileDialog(title="Save a Copy of the Saves To")

        def chosen(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error:
                return
            self._run(lambda: self.sync.download_copy(status.cloud.key, status.cloud.latest["file"], Path(folder.get_path())),
                      "Copy saved.")

        picker.select_folder(self.get_root(), None, chosen)

    def _delete(self, status: SaveStatus) -> None:
        alert = Adw.AlertDialog(
            heading=f"Delete {status.cloud.title} From the Cloud?",
            body="All its synced versions are deleted from your Drive. Saves on your PCs are not touched.",
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("delete", "Delete")
        alert.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.connect("response", lambda _a, r: r == "delete" and self._run(
            lambda: self.sync.delete_from_cloud(status.cloud.key), "Deleted from the cloud."))
        alert.present(self.get_root())

    # ------------------------------------------------------------------
    # After installing or importing
    # ------------------------------------------------------------------

    def offer_cloud_saves(self, games: list[InstalledGame]) -> None:
        """Ask whether to use cloud saves for newly added games that have them."""
        if not self.store.signed_in or not games:
            return

        def check() -> list[SaveStatus]:
            cloud = self.sync.cloud_games()
            return [s for s in (self.sync.status(g, cloud) for g in games) if s.state in ("download", "choose", "confirm")]

        def ask(found: list[SaveStatus] | None, _error: str) -> None:
            for status in found or []:
                {"download": self._offer_download, "choose": self._choose, "confirm": self._confirm}[status.state](status)

        run_async(check, ask)

    def _offer_download(self, status: SaveStatus) -> None:
        latest = status.cloud.latest
        alert = Adw.AlertDialog(
            heading=f"Use Your Saves for {status.game.title}?",
            body=f"Your Drive has saves from {latest['pc']}, played {when(latest['played_at'])}.",
        )
        alert.add_response("no", "Not Now")
        alert.add_response("yes", "Use Saves")
        alert.set_response_appearance("yes", Adw.ResponseAppearance.SUGGESTED)
        alert.connect("response", lambda _a, r: r == "yes" and self._run(
            lambda: self.sync.sync(status.game, prefer="cloud"), f"Saves for '{status.game.title}' are ready."))
        alert.present(self.get_root())
