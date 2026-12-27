"""The library in the new look: a "Continue playing" banner, a grid of covers, and a page per game."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from core.installer import format_byte_size
from core.models import InstalledGame
from core.storage import drive_for
from ui.background import run_async
from ui.covers import load_full_cover

if TYPE_CHECKING:
    from ui.window import MainWindow

COVER_W, COVER_H = 150, 225
STAGGER_STEPS = 10


def stagger(widget: Gtk.Widget, index: int, kind: str = "gc-rise") -> Gtk.Widget:
    """Animate `widget` in, a little after the one before it."""
    widget.add_css_class(kind)
    widget.add_css_class(f"gc-d{min(index, STAGGER_STEPS)}" if index else "gc-d1")
    return widget


def label(text: str, *classes: str, xalign: float = 0, wrap: bool = False, ellipsize: bool = False) -> Gtk.Label:
    widget = Gtk.Label(label=text, xalign=xalign, wrap=wrap, css_classes=list(classes))
    if ellipsize:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
        widget.set_max_width_chars(1)
    return widget


def chip(text: str, tone: str = "") -> Gtk.Label:
    return label(text, "gc-chip", *([f"gc-{tone}"] if tone else []))


def picture(path: str | None, width: int, height: int, *classes: str) -> Gtk.Overlay:
    """An image cropped to fill exactly `width` x `height` (-1: as wide as there is room for), or
    an empty tinted box if there is none. The image never makes the frame bigger.
    """
    frame = Gtk.Overlay(css_classes=list(classes), overflow=Gtk.Overflow.HIDDEN)
    size = Gtk.Box(hexpand=width < 0)
    size.set_size_request(max(width, 0), height)
    frame.set_child(size)
    if path:
        try:
            pic = Gtk.Picture(paintable=load_full_cover(Path(path)), content_fit=Gtk.ContentFit.COVER)
            pic.set_can_shrink(True)
            frame.add_overlay(pic)
            frame.set_clip_overlay(pic, True)
        except (GLib.Error, OSError):
            pass
    if width > 0:
        frame.set_halign(Gtk.Align.START)
    return frame


def art_for(game: InstalledGame) -> tuple[str, str]:
    """`(banner, cover)` image paths for a game, either of them "" if it has none."""
    wide = next((p for p in (game.hero_path, game.cover_horizontal_path) if p and Path(p).is_file()), "")
    tall = game.cover_vertical_path if game.cover_vertical_path and Path(game.cover_vertical_path).is_file() else ""
    return wide, tall


def gradient_button(text: str, icon: str = "", on_click: Callable[[], None] | None = None) -> Gtk.Button:
    content = Adw.ButtonContent(label=text, icon_name=icon) if icon else Gtk.Label(label=text)
    button = Gtk.Button(child=content, css_classes=["gc-primary"])
    if on_click:
        button.connect("clicked", lambda *_: on_click())
    return button


def ghost_button(text: str, on_click: Callable[[], None], *, danger: bool = False) -> Gtk.Button:
    button = Gtk.Button(label=text, css_classes=["gc-danger" if danger else "gc-ghost"], valign=Gtk.Align.CENTER)
    button.connect("clicked", lambda *_: on_click())
    return button


def clickable(widget: Gtk.Widget, on_click: Callable[[], None]) -> Gtk.Widget:
    gesture = Gtk.GestureClick()
    gesture.connect("released", lambda *_: on_click())
    widget.add_controller(gesture)
    widget.set_cursor_from_name("pointer")
    return widget


class LibraryView(Gtk.Stack):
    """The home page of the library, and the page for one game."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT, transition_duration=350)
        self.window = window
        self.config = window.config
        self.pipeline = window.pipeline
        self._query = ""
        self._last_played: dict[int, int] = {}
        self._drive_labels: dict[str, str] = {}
        self._game: InstalledGame | None = None

        self.home = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.add_named(self.home, "home")
        self.game_page = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.add_named(self.game_page, "game")

        self.search = Gtk.SearchEntry(placeholder_text="Search your games", css_classes=["gc-search"], hexpand=True)
        self.search.set_size_request(320, -1)
        self.search.set_halign(Gtk.Align.START)
        self.search.connect("search-changed", self._on_search)
        self.flowbox = Gtk.FlowBox(
            css_classes=["gc-grid"], homogeneous=True, selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=12, min_children_per_line=2, column_spacing=18, row_spacing=22,
            valign=Gtk.Align.START, activate_on_single_click=True,
        )
        self.flowbox.set_filter_func(lambda child: self._matches(child.get_child().game))
        self.flowbox.connect("child-activated", lambda _box, child: self.show_game(child.get_child().game))
        self.refresh()
        self._load_details()

    # ------------------------------------------------------------------
    # Data that takes a moment: when games were last played, and which drive they are on
    # ------------------------------------------------------------------

    def _load_details(self) -> None:
        def work() -> tuple[dict[int, int], dict[str, str]]:
            played: dict[int, int] = {}
            try:
                steam = self.pipeline.make_steam_manager()
                account = steam.resolve_account(steam.detect_steam_dir())
                for entry in steam.load_shortcuts(account.shortcuts_vdf_path).values():
                    appid = int(entry.get("appid", entry.get("AppId", 0)) or 0) & 0xFFFFFFFF
                    played[appid] = int(entry.get("LastPlayTime", 0) or 0)
            except Exception:
                pass
            labels: dict[str, str] = {}
            try:
                drives = self.pipeline.list_drives()
                for game in self.config.games:
                    drive = drive_for(Path(game.bottle_path), drives) if game.bottle_path else None
                    labels[game.id] = drive.label if drive else ""
            except Exception:
                pass
            return played, labels

        def done(result: tuple[dict[int, int], dict[str, str]] | None, _error: str) -> None:
            if result:
                self._last_played, self._drive_labels = result
                self.refresh()

        run_async(work, done)

    def played_at(self, game: InstalledGame) -> int:
        return self._last_played.get(game.appid_32 & 0xFFFFFFFF, 0) if game.appid_32 else 0

    # ------------------------------------------------------------------
    # Home
    # ------------------------------------------------------------------

    def refresh(self) -> None:
        games = sorted(self.config.games, key=lambda g: (self.played_at(g), g.installed_at), reverse=True)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=26, margin_top=8, margin_bottom=36,
                       margin_start=36, margin_end=36)
        top = Gtk.Box(spacing=12, css_classes=["gc-rise"])
        if self.search.get_parent():
            self.search.get_parent().remove(self.search)
        top.append(self.search)
        top.append(ghost_button("Import from Bottles", self.window._on_import_clicked))
        page.append(top)

        if not games:
            page.append(self._empty())
        else:
            if self._query == "":
                page.append(self._hero(games[0]))
            header = Gtk.Box(spacing=12, css_classes=["gc-rise", "gc-d2"])
            header.append(label("Your games", "gc-heading"))
            total = sum(g.disk_usage_bytes for g in games)
            count = f"{len(games)} game{'s' if len(games) != 1 else ''}"
            header.append(label(f"{count} · {format_byte_size(total)}" if total else count, "gc-muted", "caption"))
            page.append(header)
            if self.flowbox.get_parent():
                self.flowbox.get_parent().remove(self.flowbox)
            self.flowbox.remove_all()
            for index, game in enumerate(games):
                self.flowbox.append(stagger(GameTile(game), index + 3))
            page.append(self.flowbox)
        self.home.set_child(page)
        if self._game and self.get_visible_child_name() == "game":
            fresh = next((g for g in self.config.games if g.id == self._game.id), None)
            self.show_game(fresh) if fresh else self.show_home()

    def _empty(self) -> Gtk.Widget:
        status = Adw.StatusPage(
            icon_name="io.github.mjcrix.GameCask",
            title="No Games Yet",
            description="Install a game from its installer or its own folder, or bring in games you already set up in Bottles.",
            css_classes=["gc-rise"],
        )
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        buttons.append(gradient_button("Install a Game", "list-add-symbolic", self.window._on_install_clicked))
        buttons.append(ghost_button("Import from Bottles", self.window._on_import_clicked))
        status.set_child(buttons)
        return status

    def _hero(self, game: InstalledGame) -> Gtk.Widget:
        wide, tall = art_for(game)
        overlay = Gtk.Overlay(css_classes=["gc-hero", "gc-rise", "gc-d1"], overflow=Gtk.Overflow.HIDDEN)
        overlay.set_size_request(-1, 260)
        art = picture(wide or tall, -1, 260)
        art.add_css_class("gc-drift")
        overlay.set_child(art)
        overlay.add_overlay(Gtk.Box(css_classes=["gc-hero-shade"]))

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER,
                       halign=Gtk.Align.START, margin_start=36, css_classes=["gc-rise", "gc-d3"])
        played = self.played_at(game)
        text.append(label("CONTINUE PLAYING" if played else "LATEST GAME", "gc-eyebrow"))
        text.append(label(game.title, "gc-title-xl", wrap=True))
        chips = Gtk.Box(spacing=8)
        if played:
            chips.append(chip(f"Played {friendly_time(played)}"))
        size = format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes else ""
        drive = self._drive_labels.get(game.id, "")
        if size or drive:
            chips.append(chip(" · ".join(x for x in (size, drive) if x)))
        text.append(chips)
        play = gradient_button("Play", "media-playback-start-symbolic", lambda: self.window._on_launch_game(game))
        play.set_halign(Gtk.Align.START)
        play.set_margin_top(6)
        text.append(play)
        overlay.add_overlay(text)
        return clickable(overlay, lambda: self.show_game(game))

    def _matches(self, game: InstalledGame) -> bool:
        q = self._query.strip().lower()
        return not q or q in game.title.lower() or q in game.bottle_name.lower()

    def _on_search(self, entry: Gtk.SearchEntry) -> None:
        had_query = bool(self._query)
        self._query = entry.get_text()
        if had_query != bool(self._query):
            self.refresh()  # Hide or show the banner
            self.search.grab_focus()
            self.search.set_position(-1)
        else:
            self.flowbox.invalidate_filter()

    # ------------------------------------------------------------------
    # One game
    # ------------------------------------------------------------------

    def show_home(self) -> None:
        self._game = None
        self.set_visible_child_name("home")

    def show_game(self, game: InstalledGame) -> None:
        self._game = game
        self.game_page.set_child(GamePage(self, game))
        self.set_visible_child_name("game")


def friendly_time(timestamp: int) -> str:
    then = datetime.fromtimestamp(timestamp)
    days = (datetime.now().date() - then.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{days} days ago"
    return then.strftime("%-d %b %Y")


class GameTile(Gtk.Box):
    """A cover in the grid. Opens the game's page."""

    def __init__(self, game: InstalledGame) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["gc-tile"],
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.START)
        self.game = game
        self.set_tooltip_text(game.title)
        _, tall = art_for(game)
        cover = picture(tall, COVER_W, COVER_H, "gc-cover", "cover-frame")
        if not tall:
            cover.add_overlay(label(game.title, "cover-placeholder-title", xalign=0.5, wrap=True))
        self.append(cover)
        title = label(game.title, "gc-tile-title", ellipsize=True)
        title.set_size_request(COVER_W, -1)
        self.append(title)
        size = format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes > 0 else "Size unknown"
        self.append(label(size, "gc-muted", "caption"))


class GamePage(Gtk.Overlay):
    """Everything about one game: its art, Play, its saves, and how it is set up."""

    def __init__(self, library: LibraryView, game: InstalledGame) -> None:
        super().__init__()
        self.library = library
        self.window = library.window
        self.game = game
        wide, tall = art_for(game)

        backdrop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.START, overflow=Gtk.Overflow.HIDDEN)
        art = Gtk.Overlay(overflow=Gtk.Overflow.HIDDEN)
        image = picture(wide or tall, -1, 380)
        image.add_css_class("gc-drift")
        art.set_child(image)
        art.add_overlay(Gtk.Box(css_classes=["gc-game-shade"]))
        backdrop.append(art)
        self.set_child(backdrop)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, margin_start=44, margin_end=44,
                       margin_top=8, margin_bottom=36)
        back = Gtk.Button(child=Adw.ButtonContent(label="Library", icon_name="go-previous-symbolic"),
                          css_classes=["gc-ghost"], halign=Gtk.Align.START)
        back.connect("clicked", lambda *_: library.show_home())
        page.append(back)

        head = Gtk.Box(spacing=28, margin_top=150, valign=Gtk.Align.END)
        cover = picture(tall, COVER_W, COVER_H, "gc-cover-big", "cover-frame")
        if not tall:
            cover.add_overlay(label(game.title, "cover-placeholder-title", xalign=0.5, wrap=True))
        head.append(stagger(cover, 1, "gc-pop"))

        info = stagger(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True,
                               valign=Gtk.Align.END), 2)
        info.append(label(game.title, "gc-title-xl", wrap=True))
        chips = Gtk.Box(spacing=8)
        played = library.played_at(game)
        if played:
            chips.append(chip(f"Last played {friendly_time(played)}"))
        try:
            installed = datetime.fromisoformat(game.installed_at)
            chips.append(chip(f"Added {installed.strftime('%-d %b %Y')}"))
        except ValueError:
            pass
        if game.appid_64:
            chips.append(chip("In Steam"))
        info.append(chips)
        head.append(info)

        actions = stagger(Gtk.Box(spacing=10, valign=Gtk.Align.END), 3)
        settings = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="Settings and artwork",
                              css_classes=["gc-ghost", "gc-round"])
        settings.update_property([Gtk.AccessibleProperty.LABEL], ["Settings and artwork"])
        settings.connect("clicked", lambda *_: self.window._on_configure_game(game))
        actions.append(settings)
        actions.append(gradient_button("Play", "media-playback-start-symbolic", lambda: self.window._on_launch_game(game)))
        head.append(actions)
        page.append(head)

        columns = Gtk.Box(spacing=20, margin_top=30, homogeneous=True)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, hexpand=True)
        left.append(stagger(self._saves_card(), 4))
        left.append(self._stats())
        columns.append(left)
        columns.append(stagger(self._setup_card(), 5))
        page.append(columns)
        self.add_overlay(page)
        self.set_measure_overlay(page, True)

    def _card(self, title: str) -> tuple[Gtk.Box, Gtk.Box]:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, css_classes=["gc-card"])
        header = Gtk.Box(spacing=12)
        header.append(label(title, "heading"))
        card.append(header)
        return card, header

    def _saves_card(self) -> Gtk.Widget:
        card, header = self._card("Saves")
        status = chip("Checking…")
        header.append(status)
        detail = label("", "gc-muted", "caption", wrap=True)
        card.append(detail)
        store = self.window.saves_tab.store
        if not store.signed_in:
            status.set_label("Not syncing")
            detail.set_label("Sign in to Google Drive in Saves to keep this game's saves on all your PCs.")
            return card
        sync = self.window.saves_tab.sync

        def check():
            cloud = sync.cloud_games()
            return sync.status(self.game, cloud)

        def done(result, error: str) -> None:
            if result is None:
                status.set_label("Couldn't check")
                detail.set_label(error)
                return
            text, tone = {
                "synced": ("Up to date", "good"), "upload": ("Changed on this PC", "warn"),
                "download": ("Newer save in the cloud", "info"), "conflict": ("Changed on both PCs", "warn"),
                "choose": ("Choose which to keep", "warn"), "confirm": ("Is this the same game?", "info"),
                "no-saves": ("No saves yet", ""), "running": ("Running", "info"),
            }.get(result.state, (result.state, ""))
            status.set_label(text)
            for tone_name in ("good", "warn", "info"):
                status.remove_css_class(f"gc-{tone_name}")
            if tone:
                status.add_css_class(f"gc-{tone}")
            latest = result.cloud.latest if result.cloud else None
            detail.set_label(
                f"Last synced {friendly_time(int(latest['synced_at']))} from {latest['pc']}" if latest
                else "Not in the cloud yet."
            )
            if result.state in ("upload", "download", "conflict", "choose", "confirm"):
                header.append(Gtk.Box(hexpand=True))
                header.append(ghost_button("Open Saves", self._open_saves))

        run_async(check, done)
        return card

    def _open_saves(self) -> None:
        self.window.show_page("saves")

    def _stats(self) -> Gtk.Widget:
        game = self.game
        grid = Gtk.Box(spacing=14, homogeneous=True)
        drive = self.library._drive_labels.get(game.id, "")
        display = {"auto": "Automatic", "wayland": "Wayland", "x11": "X11"}.get(game.display_mode, game.display_mode)
        tiles = [
            ("Size", format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes else "Unknown", drive or "Drive unknown"),
            ("Display", display, "Matched to the monitor" if self.window.config.settings.match_display else "Not matched"),
            ("Bottle", game.bottle_name or "None", "Shared with other games" if self._shared() else "Its own Bottle"),
        ]
        for index, (title, value, note) in enumerate(tiles):
            tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, css_classes=["gc-card"])
            tile.append(label(title, "gc-muted", "caption"))
            tile.append(label(value, "gc-stat-value", ellipsize=True))
            tile.append(label(note, "caption", wrap=True))
            grid.append(stagger(tile, 5 + index))
        return grid

    def _shared(self) -> bool:
        return any(g.id != self.game.id and g.bottle_path == self.game.bottle_path for g in self.window.config.games)

    def _setup_card(self) -> Gtk.Widget:
        game = self.game
        card, _ = self._card("How it starts")
        rows = [
            ("Steam keep-alive", "Keeps Steam Input on until the game closes", game.wrapper_applied),
            ("Back paddles", "L4 → A · L5 → X · R4 → B · R5 → Y", bool(game.controller_template_path)),
            ("Your own Steam shortcut", "Started by a shortcut you made in Steam", game.uses_own_shortcut),
        ]
        for title, note, on in rows:
            row = Gtk.Box(spacing=14)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            text.append(label(title, "gc-tile-title"))
            text.append(label(note, "gc-muted", "caption", wrap=True))
            row.append(text)
            row.append(chip("On" if on else "Off", "good" if on else ""))
            card.append(row)
        buttons = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=8, row_spacing=8,
                              max_children_per_line=3, margin_top=8)
        buttons.append(ghost_button("Change setup…", lambda: self.window._on_configure_game(game)))
        buttons.append(ghost_button("Move to another drive…", self.window._on_storage_clicked))
        buttons.append(ghost_button("Uninstall", lambda: self.window._on_confirm_delete_game(game), danger=True))
        card.append(buttons)
        return card
