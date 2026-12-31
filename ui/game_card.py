"""Library Game Card widget and Per-Game Reconfigure (.exe / wrapper / artwork) dialog."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from core.installer import format_byte_size, scan_game_executables, scan_install_dir
from core.models import ExeCandidate, InstalledGame, LaunchPolicy
from core.pipeline import GamePipeline
from ui.background import run_async
from ui.covers import load_full_cover
from ui.messages import show_error
from ui.settings_dialog import LAUNCH_POLICY_OPTIONS, option_index

DISPLAY_MODE_OPTIONS: list[tuple[str, str]] = [
    ("auto", "Automatic"),
    ("wayland", "Wayland (with HDR if on)"),
    ("x11", "X11"),
]


COVER_WIDTH = 150
COVER_HEIGHT = 225


class GameCard(Gtk.Box):
    """A game in the library: cover, title, size, and buttons. Details are in its tooltip."""

    def __init__(
        self,
        game: InstalledGame,
        on_launch: Callable[[InstalledGame], None],
        on_configure: Callable[[InstalledGame], None],
        on_delete: Callable[[InstalledGame], None],
        shares_with: list[str] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["game-card"])
        self.game = game
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.START)
        self.set_tooltip_text(self._details(shares_with or []))

        # The image is much larger than the card; the clamp stops it stretching the card
        cover = Adw.Clamp(
            maximum_size=COVER_WIDTH,
            tightening_threshold=COVER_WIDTH,
            overflow=Gtk.Overflow.HIDDEN,
            css_classes=["cover-frame"],
            child=self._cover(),
        )
        cover.set_size_request(COVER_WIDTH, COVER_HEIGHT)
        self.append(cover)

        self.append(
            Gtk.Label(
                label=game.title, xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=1,
                css_classes=["heading"],
            )
        )

        size = format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes > 0 else "Size unknown"
        row = Gtk.Box(spacing=2)
        row.append(Gtk.Label(label=size, xalign=0, hexpand=True, css_classes=["caption", "dim-label"]))
        for icon, tooltip, action, style in (
            ("media-playback-start-symbolic", "Play", on_launch, "accent"),
            ("emblem-system-symbolic", "Settings & Artwork", on_configure, ""),
            ("user-trash-symbolic", "Uninstall", on_delete, ""),
        ):
            button = Gtk.Button(icon_name=icon, tooltip_text=tooltip, css_classes=["flat", "card-button", *([style] if style else [])])
            button.connect("clicked", lambda _button, action=action: action(self.game))
            row.append(button)
        self.append(row)

    def _cover(self) -> Gtk.Widget:
        game = self.game
        for path in (game.cover_vertical_path, game.cover_horizontal_path, game.hero_path):
            if not path:
                continue
            try:
                texture = load_full_cover(Path(path))
            except (GLib.Error, OSError):
                continue
            picture = Gtk.Picture(paintable=texture, content_fit=Gtk.ContentFit.COVER)
            picture.set_size_request(COVER_WIDTH, COVER_HEIGHT)
            return picture
        return Gtk.Label(
            label=self.game.title, wrap=True, justify=Gtk.Justification.CENTER, lines=4,
            ellipsize=Pango.EllipsizeMode.END, css_classes=["cover-placeholder-title"],
        )

    def _details(self, shares_with: list[str]) -> str:
        game = self.game
        lines = [game.title, f"Bottle: {game.bottle_name}"]
        if shares_with:
            lines.append(f"Shared with {', '.join(shares_with)}")
        if game.uses_own_shortcut:
            lines.append("Uses your own Steam shortcut")
        if game.wrapper_applied:
            lines.append("Steam keep-alive is on")
        if game.controller_template_path:
            lines.append("Back paddles are set up (L4→A, L5→X, R4→B, R5→Y)")
        return "\n".join(lines)


class ReconfigureGameDialog(Adw.Dialog):
    """Dialog allowing the user to override the detected `.exe`, adjust the Steam Keep-Alive
    wrapper or `LD_PRELOAD` filter, and refresh SteamGridDB artwork / controller bindings.
    """

    def __init__(
        self,
        parent: Gtk.Window,
        game: InstalledGame,
        pipeline: GamePipeline,
        on_updated: Callable[[InstalledGame, str], None],
    ) -> None:
        super().__init__()
        self.set_title(f"Configure — {game.title}")
        self.set_content_width(560)
        self.set_content_height(470)

        self._parent_win = parent
        self.game = game
        self.pipeline = pipeline
        self.on_updated = on_updated

        bottle_path = Path(game.bottle_path)
        install_dir = Path(game.install_dir) if game.install_dir else None
        if install_dir is not None:
            self._candidates = scan_install_dir(bottle_path, install_dir, game.title)
        else:
            _, self._candidates = scan_game_executables(bottle_path, None, game.title)
        # Ensure current exe is always in the list
        current_exe = Path(game.exe_path)
        if all(Path(c.path) != current_exe for c in self._candidates) and game.exe_path:
            self._candidates.insert(
                0,
                ExeCandidate(
                    path=game.exe_path,
                    rel_path=current_exe.name,
                    size_bytes=current_exe.stat().st_size if current_exe.is_file() else 0,
                    score=100,
                    notes="Current executable",
                ),
            )

        self._build_ui()

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        save_btn = Gtk.Button(label="Apply")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_apply)
        header.pack_end(save_btn)
        self._save_btn = save_btn

        clamp = Adw.Clamp(maximum_size=520)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(16)
        box.set_margin_bottom(20)
        box.set_margin_start(16)
        box.set_margin_end(16)
        clamp.set_child(box)

        # Executable override group
        exe_group = Adw.PreferencesGroup()
        exe_group.set_title("Primary Game Executable")
        exe_group.set_description(
            f"Bottle: {GLib.markup_escape_text(self.game.bottle_name)} • AppID: {self.game.appid_32}"
        )
        box.append(exe_group)

        labels = [
            f"{c.rel_path} ({format_byte_size(c.size_bytes)})"
            for c in self._candidates
        ] or [self.game.exe_path or "No executable detected"]
        self.exe_combo = Adw.ComboRow()
        self.exe_combo.set_title("Detected Executable")
        self.exe_combo.set_model(Gtk.StringList.new(labels))
        cur_idx = next(
            (i for i, c in enumerate(self._candidates) if c.path == self.game.exe_path),
            0,
        )
        self.exe_combo.set_selected(cur_idx)
        exe_group.add(self.exe_combo)

        browse_row = Adw.ActionRow()
        browse_row.set_title("Custom Executable Path")
        browse_row.set_subtitle(GLib.markup_escape_text(self.game.exe_path))
        self._custom_exe_path = Path(self.game.exe_path) if self.game.exe_path else None
        self._browse_row = browse_row

        browse_btn = Gtk.Button(label="Browse .exe…")
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.connect("clicked", self._on_browse_exe)
        browse_row.add_suffix(browse_btn)
        exe_group.add(browse_row)

        self.args_entry = Adw.EntryRow()
        self.args_entry.set_title("Launch Arguments")
        self.args_entry.set_text(self.game.launch_args)
        exe_group.add(self.args_entry)

        self.exe_combo.connect("notify::selected", self._on_combo_changed)

        # Steam Input & Keep-Alive Wrapper group
        wrap_group = Adw.PreferencesGroup()
        wrap_group.set_title("Steam Launch &amp; Controller Options")
        box.append(wrap_group)

        self.policy_combo = Adw.ComboRow()
        self.policy_combo.set_title("Steam Launch Method")
        self.policy_combo.set_model(
            Gtk.StringList.new([lbl for _, lbl in LAUNCH_POLICY_OPTIONS])
        )
        self.policy_combo.set_selected(option_index(LAUNCH_POLICY_OPTIONS, self.game.launch_policy))
        wrap_group.add(self.policy_combo)

        self.strip_overlay_switch = Adw.SwitchRow()
        self.strip_overlay_switch.set_title("Strip Steam Overlay LD_PRELOAD")
        self.strip_overlay_switch.set_subtitle(
            "Enable if the game hangs on startup with gameoverlayrenderer.so while keeping Steam Input active"
        )
        self.strip_overlay_switch.set_active(self.game.strip_overlay_preload)
        wrap_group.add(self.strip_overlay_switch)

        self.refresh_art_switch = Adw.SwitchRow()
        self.refresh_art_switch.set_title("Re-download SteamGridDB Artwork")
        self.refresh_art_switch.set_subtitle("Fetch fresh cover, horizontal grid, hero, and logo")
        self.refresh_art_switch.set_active(False)
        wrap_group.add(self.refresh_art_switch)

        display_group = Adw.PreferencesGroup(
            title="Display",
            description="Automatic picks Wayland with HDR when the monitor is scaled or in HDR. "
            "Choose X11 if the game misbehaves in Wayland.",
        )
        box.append(display_group)
        self.display_combo = Adw.ComboRow(title="Display Mode")
        self.display_combo.set_model(Gtk.StringList.new([label for _, label in DISPLAY_MODE_OPTIONS]))
        self.display_combo.set_selected(option_index(DISPLAY_MODE_OPTIONS, self.game.display_mode))
        display_group.add(self.display_combo)

        self.replace_switch = Adw.SwitchRow(active=not self.game.uses_own_shortcut)
        if self.game.uses_own_shortcut:
            own_group = Adw.PreferencesGroup(
                title="Your Steam Shortcut",
                description="This game starts with the Steam shortcut you made. Downloading artwork does not change it.",
            )
            self.replace_switch.set_title("Start through Bottles instead")
            self.replace_switch.set_subtitle(
                "Replaces your shortcut and copies your saves into the Bottle. Steam's copy of the saves is kept."
            )
            own_group.add(self.replace_switch)
            box.prepend(own_group)
            # These only apply to shortcuts made by GameCask
            for widget in (exe_group, self.policy_combo, self.strip_overlay_switch):
                self.replace_switch.bind_property(
                    "active", widget, "sensitive", GObject.BindingFlags.SYNC_CREATE
                )

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)
        self.set_child(toolbar_view)

    def _on_combo_changed(self, *_args: object) -> None:
        idx = self.exe_combo.get_selected()
        if 0 <= idx < len(self._candidates):
            cand = self._candidates[idx]
            self._custom_exe_path = Path(cand.path)
            self._browse_row.set_subtitle(GLib.markup_escape_text(str(self._custom_exe_path)))
            if cand.launch_args:
                self.args_entry.set_text(cand.launch_args)

    def _on_browse_exe(self, *_args: object) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Select Game Executable (.exe)")
        start_dir = Path(self.game.install_dir or self.game.bottle_path)
        if start_dir.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(start_dir)))

        exe_filter = Gtk.FileFilter()
        exe_filter.set_name("Windows Executables (*.exe)")
        exe_filter.add_pattern("*.exe")
        exe_filter.add_pattern("*.EXE")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(exe_filter)
        dialog.set_filters(filters)

        def _picked(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = dlg.open_finish(res)
                if gfile and gfile.get_path():
                    self._custom_exe_path = Path(gfile.get_path())
                    self._browse_row.set_subtitle(GLib.markup_escape_text(str(self._custom_exe_path)))
            except GLib.Error:
                pass

        dialog.open(self._parent_win, None, _picked)

    def _on_apply(self, *_args: object) -> None:
        if not self._custom_exe_path:
            return
        self._save_btn.set_sensitive(False)
        policy = LaunchPolicy(LAUNCH_POLICY_OPTIONS[self.policy_combo.get_selected()][0])
        strip_overlay = self.strip_overlay_switch.get_active()
        refresh_art = self.refresh_art_switch.get_active()
        target_exe = self._custom_exe_path
        launch_args = self.args_entry.get_text().strip()
        replace_own = self.replace_switch.get_active()
        display_mode = DISPLAY_MODE_OPTIONS[self.display_combo.get_selected()][0]

        def done(updated: InstalledGame | None, error: str) -> None:
            self._save_btn.set_sensitive(True)
            if error or updated is None:
                show_error(self, "Not Updated", error)
            else:
                self.on_updated(updated, f"Updated '{updated.title}'.")
                self.close()

        run_async(
            lambda: self.pipeline.reconfigure_game(
                self.game,
                new_exe_path=target_exe,
                launch_args=launch_args,
                launch_policy=policy,
                strip_overlay_preload=strip_overlay,
                refresh_artwork=refresh_art,
                replace_own_shortcut=replace_own,
                display_mode=display_mode,
            ),
            done,
        )
