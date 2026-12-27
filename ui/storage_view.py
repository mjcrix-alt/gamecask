"""Storage page: how full each drive is, what each game takes, and moving games between drives."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from core.installer import format_byte_size
from core.models import InstalledGame
from core.storage import Drive, drive_for
from ui.background import run_async
from ui.library_view import art_for, label, picture, stagger
from ui.messages import show_error

if TYPE_CHECKING:
    from ui.window import MainWindow

SEGMENT_COLOURS = ("#ff9a5a", "#f4506c", "#d64a9a", "#b534b8")
FULL_AT = 0.85


def _rgba(spec: str) -> Gdk.RGBA:
    colour = Gdk.RGBA()
    colour.parse(spec)
    return colour


class DriveBar(Gtk.DrawingArea):
    """A drive's space as one bar: a slice for each game, then other files, then free space.
    The slices grow in when the bar first appears.
    """

    def __init__(self, slices: list[tuple[float, str, str]]) -> None:
        super().__init__(content_height=14, hexpand=True)
        self.slices = slices  # (fraction of the drive, colour, description)
        self.progress = 0.0
        self.set_draw_func(self._draw)
        self.set_tooltip_text("\n".join(text for _, _, text in slices))
        target = Adw.CallbackAnimationTarget.new(self._step)
        self.animation = Adw.TimedAnimation.new(self, 0.0, 1.0, 1200, target)
        self.animation.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        self.connect("map", lambda *_: self.animation.play())

    def _step(self, value: float) -> None:
        self.progress = value
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr, width: int, height: int) -> None:
        radius = height / 2

        def rounded(x: float, w: float) -> None:
            cr.new_sub_path()
            cr.arc(x + w - radius, radius, radius, -1.5708, 1.5708)
            cr.arc(x + radius, radius, radius, 1.5708, 4.7124)
            cr.close_path()

        rounded(0, width)
        cr.set_source_rgba(1, 1, 1, 0.07)
        cr.fill_preserve()
        cr.clip()
        x = 0.0
        for fraction, colour, _ in self.slices:
            w = width * fraction * self.progress
            rgba = _rgba(colour)
            cr.set_source_rgba(rgba.red, rgba.green, rgba.blue, rgba.alpha)
            cr.rectangle(x, 0, max(0.0, w - 2), height)  # A thin gap between slices
            cr.fill()
            x += w


class StorageView(Gtk.Box):
    def __init__(self, window: MainWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.pipeline = window.pipeline
        self._cancel = threading.Event()
        self._move: dict | None = None  # The move being shown, if any
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.append(self.scroll)
        self.spinner = Adw.Spinner(tooltip_text="Measuring games…", visible=False)

    # ------------------------------------------------------------------
    # Showing the drives
    # ------------------------------------------------------------------

    def reload(self) -> None:
        """Show the last known sizes at once, then measure again in the background."""
        self._show()
        if self._move:
            return
        self.spinner.set_visible(True)
        run_async(self.pipeline.refresh_disk_sizes, lambda _result, _error: self._measured())

    def _measured(self) -> None:
        self.spinner.set_visible(False)
        if not self._move:
            self._show()
        self.window.refresh_library_view()

    def _show(self) -> None:
        try:
            self.drives = self.pipeline.list_drives()
        except Exception as exc:
            self.scroll.set_child(Adw.StatusPage(title="Bottles Is Not Available", description=GLib.markup_escape_text(str(exc))))
            return
        games = list(self.pipeline.config.games)
        by_drive: dict[Drive | None, list[InstalledGame]] = {d: [] for d in self.drives}
        for game in games:
            by_drive.setdefault(drive_for(Path(game.bottle_path), self.drives), []).append(game)
        biggest = max((g.disk_usage_bytes for g in games), default=0) or 1

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, margin_top=8, margin_bottom=36,
                       margin_start=36, margin_end=36)
        header = Gtk.Box(spacing=16, css_classes=["gc-rise"])
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        titles.append(label("Storage", "gc-title-l"))
        titles.append(label("What each game takes on each drive. Moving a game copies it, checks the copy, "
                            "then removes the original.", "gc-muted", wrap=True))
        header.append(titles)
        if self.spinner.get_parent():
            self.spinner.get_parent().remove(self.spinner)
        header.append(self.spinner)
        page.append(header)

        if self._move:
            page.append(self._move_card())
        for index, (drive, drive_games) in enumerate(by_drive.items()):
            drive_games.sort(key=lambda g: g.disk_usage_bytes, reverse=True)
            page.append(stagger(self._drive_card(drive, drive_games, biggest), index + 1))
        self.scroll.set_child(page)

    def _drive_card(self, drive: Drive | None, games: list[InstalledGame], biggest: int) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, css_classes=["gc-drive-card"])
        top = Gtk.Box(spacing=12)
        icon = Gtk.Image(icon_name="drive-harddisk-symbolic", css_classes=["gc-drive-icon"])
        top.append(icon)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        if drive is None:
            text.append(label("Not connected", "gc-tile-title"))
            text.append(label("These games are on a drive that is not plugged in.", "gc-muted", "caption"))
            top.append(text)
            card.append(top)
        else:
            used = drive.total_bytes - drive.free_bytes
            full = used / drive.total_bytes if drive.total_bytes else 0
            text.append(label(drive.label, "gc-tile-title"))
            text.append(label(f"{format_byte_size(drive.free_bytes)} free of {format_byte_size(drive.total_bytes)}",
                              "gc-muted", "caption"))
            top.append(text)
            top.append(label(f"{round(full * 100)}% full", "caption"))
            if full >= FULL_AT:
                card.add_css_class("gc-full")
            card.append(top)
            in_games = min(sum(g.disk_usage_bytes for g in games), used)
            slices = [
                (g.disk_usage_bytes / drive.total_bytes, SEGMENT_COLOURS[i % len(SEGMENT_COLOURS)],
                 f"{g.title}: {format_byte_size(g.disk_usage_bytes)}")
                for i, g in enumerate(games) if g.disk_usage_bytes
            ]
            slices.append(((used - in_games) / drive.total_bytes, "rgba(255,255,255,0.22)",
                           f"Other files: {format_byte_size(used - in_games)}"))
            card.append(DriveBar(slices))
            summary = (f"{len(games)} game{'s' if len(games) != 1 else ''} · {format_byte_size(in_games)} · "
                       f"other files {format_byte_size(used - in_games)}") if games else "No games here yet"
            card.append(label(summary, "caption"))
        for index, game in enumerate(games):
            card.append(stagger(self._game_row(game, drive, biggest), index + 3))
        return card

    def _game_row(self, game: InstalledGame, drive: Drive | None, biggest: int) -> Gtk.Widget:
        row = Gtk.Box(spacing=14, margin_top=4)
        _, tall = art_for(game)
        row.append(picture(tall or None, 34, 51, "gc-thumb", "cover-frame"))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        text.set_size_request(200, -1)
        text.append(label(game.title, "gc-tile-title", ellipsize=True))
        shared = any(g.id != game.id and g.bottle_path == game.bottle_path for g in self.pipeline.config.games)
        text.append(label(f"Bottle {game.bottle_name}{' (shared)' if shared else ''}", "gc-muted", "caption", ellipsize=True))
        row.append(text)
        bar = Gtk.ProgressBar(fraction=game.disk_usage_bytes / biggest if game.disk_usage_bytes else 0,
                              hexpand=True, valign=Gtk.Align.CENTER)
        row.append(bar)
        size = label(format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes else "Measuring…",
                     "gc-tile-title", xalign=1)
        size.set_size_request(80, -1)
        row.append(size)
        if drive is not None and len(self.drives) > 1:
            move = Gtk.Button(label="Move…", css_classes=["gc-ghost"], valign=Gtk.Align.CENTER,
                              sensitive=self._move is None)
            move.connect("clicked", lambda *_: self._ask_where(game, drive))
            row.append(move)
        return row

    # ------------------------------------------------------------------
    # Moving a game
    # ------------------------------------------------------------------

    def _ask_where(self, game: InstalledGame, current: Drive) -> None:
        if self.window._is_busy():
            return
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
        alert.connect("response", lambda _a, r: r == "move" and self._start_move(game, targets[picker.get_selected()]))
        alert.present(self.get_root())

    def _move_card(self) -> Gtk.Widget:
        move = self._move
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, css_classes=["gc-move-card", "gc-pop"])
        top = Gtk.Box(spacing=14)
        _, tall = art_for(move["game"])
        top.append(picture(tall or None, 40, 60, "gc-thumb", "cover-frame"))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        text.append(label(f"Moving {move['game'].title}", "heading"))
        text.append(label(f"To {move['drive'].label}", "gc-muted", "caption"))
        top.append(text)
        cancel = Gtk.Button(label="Cancel", css_classes=["gc-ghost"], valign=Gtk.Align.CENTER,
                            sensitive=not self._cancel.is_set())
        cancel.connect("clicked", lambda b: (self._cancel.set(), b.set_sensitive(False)))
        top.append(cancel)
        card.append(top)
        card.append(move["bar"])
        card.append(move["text"])
        return card

    def _start_move(self, game: InstalledGame, drive: Drive) -> None:
        self._cancel.clear()
        self.window._set_working(True)
        self._move = {
            "game": game, "drive": drive, "bar": Gtk.ProgressBar(),
            "text": label("Preparing…", "caption", wrap=True),
        }
        self._show()

        def show(done: int, total: int) -> bool:
            if self._move:
                self._move["bar"].set_fraction(done / total if total else 0)
                self._move["text"].set_label(
                    "Checking the copy and finishing…" if done >= total
                    else f"{format_byte_size(done)} of {format_byte_size(total)} copied. "
                         "The copy is checked before the original is removed."
                )
            return False

        def done(warning: str | None, error: str) -> None:
            self._move = None
            self.window._set_working(False)
            self.reload()
            if error and not self._cancel.is_set():
                show_error(self.get_root(), "Game Not Moved", error)
            elif warning:
                show_error(self.get_root(), "Game Moved", warning)

        run_async(
            lambda: self.pipeline.move_game(
                game, drive,
                on_progress=lambda copied, total: GLib.idle_add(show, copied, total),
                is_cancelled=self._cancel.is_set,
            ),
            done,
        )
