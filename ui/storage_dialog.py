"""Storage manager: space used on each drive, each game's size, and moving games."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from core.installer import format_byte_size
from core.models import InstalledGame
from core.pipeline import GamePipeline
from core.storage import Drive, drive_for
from ui.messages import show_error


class StorageDialog(Adw.Dialog):
    def __init__(
        self,
        pipeline: GamePipeline,
        on_changed: Callable[[], None],
        on_working: Callable[[bool], None],
    ) -> None:
        super().__init__(title="Storage", content_width=640, content_height=680)
        self.pipeline = pipeline
        self.on_changed = on_changed
        self.on_working = on_working
        self._cancel = threading.Event()

        self.spinner = Adw.Spinner(tooltip_text="Measuring games…")
        header = Adw.HeaderBar()
        header.pack_start(self.spinner)
        self.view = Adw.ToolbarView()
        self.view.add_top_bar(header)
        self.set_child(self.view)
        self._reload()

    def _reload(self) -> None:
        """Show the last known sizes at once, then measure again in the background."""
        self._show_drives()
        self.spinner.set_visible(True)

        def worker() -> None:
            try:
                self.pipeline.refresh_disk_sizes()
            finally:
                GLib.idle_add(self._measured)

        threading.Thread(target=worker, daemon=True).start()

    def _measured(self) -> None:
        self.spinner.set_visible(False)
        if self.get_can_close():  # Not while a move is being shown
            self._show_drives()
        self.on_changed()

    def _show_drives(self) -> None:
        self.drives = self.pipeline.list_drives()
        by_drive: dict[Drive | None, list[InstalledGame]] = {d: [] for d in self.drives}
        for game in self.pipeline.config.games:
            by_drive.setdefault(drive_for(Path(game.bottle_path), self.drives), []).append(game)

        page = Adw.PreferencesPage()
        for drive, games in by_drive.items():
            games.sort(key=lambda g: g.disk_usage_bytes, reverse=True)
            if drive is None:
                group = Adw.PreferencesGroup(
                    title="Not Available", description="These games are on a drive that is not connected."
                )
            else:
                group = Adw.PreferencesGroup(title=GLib.markup_escape_text(drive.label))
                used = drive.total_bytes - drive.free_bytes
                in_games = min(sum(g.disk_usage_bytes for g in games), used)
                row = Adw.PreferencesRow(activatable=False, title="Space used")
                box = Gtk.Box(
                    orientation=Gtk.Orientation.VERTICAL, spacing=8,
                    margin_top=12, margin_bottom=12, margin_start=12, margin_end=12,
                )
                box.append(Gtk.ProgressBar(fraction=used / drive.total_bytes if drive.total_bytes else 0))
                box.append(
                    Gtk.Label(
                        label=f"Games {format_byte_size(in_games)} • Other {format_byte_size(used - in_games)} • "
                        f"Free {format_byte_size(drive.free_bytes)} of {format_byte_size(drive.total_bytes)}",
                        xalign=0, wrap=True, css_classes=["caption"],
                    )
                )
                row.set_child(box)
                group.add(row)
            for game in games:
                group.add(self._game_row(game, drive))
            page.add(group)
        self.view.set_content(page)

    def _game_row(self, game: InstalledGame, drive: Drive | None) -> Adw.ActionRow:
        sharing = any(
            g.id != game.id and g.bottle_path == game.bottle_path for g in self.pipeline.config.games
        )
        shared = " (shared, so its games move together)" if sharing else ""
        row = Adw.ActionRow(
            title=GLib.markup_escape_text(game.title),
            subtitle=GLib.markup_escape_text(f"Bottle: {game.bottle_name}{shared}"),
        )
        size = format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes else "Measuring…"
        row.add_suffix(Gtk.Label(label=size, css_classes=["numeric"]))
        if drive is not None and len(self.drives) > 1:
            button = Gtk.Button(label="Move…", valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda *_: self._ask_where(game, drive))
            row.add_suffix(button)
        return row

    def _ask_where(self, game: InstalledGame, current: Drive) -> None:
        targets = [d for d in self.drives if d != current]
        picker = Gtk.DropDown.new_from_strings(
            [f"{d.label} ({format_byte_size(d.free_bytes)} free)" for d in targets]
        )
        body = "The game is copied and checked before the original is deleted. Large games can take a while."
        others = self.pipeline.other_games_in_bottle(game)
        if others:
            body = f"This Bottle also holds {', '.join(others)}, which will move too.\n\n{body}"
        alert = Adw.AlertDialog(heading=f"Move {game.title}", body=body, extra_child=picker)
        alert.add_response("cancel", "Cancel")
        alert.add_response("move", "Move")
        alert.set_response_appearance("move", Adw.ResponseAppearance.SUGGESTED)

        def answered(_dialog: Adw.AlertDialog, response: str) -> None:
            if response == "move":
                self._move(game, targets[picker.get_selected()])

        alert.connect("response", answered)
        alert.present(self)

    def _move(self, game: InstalledGame, drive: Drive) -> None:
        self._cancel.clear()
        self.set_can_close(False)
        self.on_working(True)
        bar = Gtk.ProgressBar(show_text=True, text="Preparing…")
        cancel = Gtk.Button(label="Cancel", halign=Gtk.Align.CENTER, css_classes=["pill"])

        def on_cancel(*_args: object) -> None:
            self._cancel.set()
            cancel.set_sensitive(False)

        cancel.connect("clicked", on_cancel)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        box.append(bar)
        box.append(cancel)
        self.view.set_content(
            Adw.StatusPage(
                title=GLib.markup_escape_text(f"Moving {game.title} to {drive.label}"),
                icon_name="drive-harddisk-symbolic",
                child=box,
            )
        )

        def show(done: int, total: int) -> None:
            bar.set_fraction(done / total if total else 0)
            bar.set_text(
                "Checking and finishing…"
                if done >= total
                else f"{format_byte_size(done)} of {format_byte_size(total)}"
            )

        def worker() -> None:
            heading, text = "", ""
            try:
                text = self.pipeline.move_game(
                    game, drive,
                    on_progress=lambda done, total: GLib.idle_add(show, done, total),
                    is_cancelled=self._cancel.is_set,
                )
                heading = "Game Moved"
            except Exception as exc:
                if not self._cancel.is_set():
                    heading, text = "Game Not Moved", str(exc)
            GLib.idle_add(finish, heading, text)

        def finish(heading: str, text: str) -> None:
            self.on_working(False)
            self.set_can_close(True)
            self._reload()
            if text:
                show_error(self, heading, text)

        threading.Thread(target=worker, daemon=True).start()
