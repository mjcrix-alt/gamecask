"""Library Game Card widget and Per-Game Reconfigure (.exe / wrapper / artwork) dialog."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from core.installer import format_byte_size, scan_game_executables
from core.models import ExeCandidate, InstalledGame, LaunchPolicy
from core.pipeline import GamePipeline
from ui.messages import show_error
from ui.settings_dialog import LAUNCH_POLICY_OPTIONS


class GameCard(Gtk.Box):
    """Card widget displaying cover art, title, Bottle name, disk size, badges, Launch & Delete."""

    def __init__(
        self,
        game: InstalledGame,
        on_launch: Callable[[InstalledGame], None],
        on_configure: Callable[[InstalledGame], None],
        on_delete: Callable[[InstalledGame], None],
        shares_with: list[str] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.game = game
        self.add_css_class("card")
        self.add_css_class("game-card")
        self.set_size_request(230, 390)
        self.set_valign(Gtk.Align.START)

        # 1. Cover Art Container (200x300 2:3 aspect frame)
        cover_overlay = Gtk.Overlay()
        cover_overlay.add_css_class("cover-frame")
        cover_overlay.set_size_request(206, 286)
        cover_overlay.set_halign(Gtk.Align.FILL)

        cover_path = self._resolve_cover_path(game)
        if cover_path:
            picture = Gtk.Picture.new_for_filename(str(cover_path))
            picture.set_content_fit(Gtk.ContentFit.COVER)
            picture.set_can_shrink(True)
            picture.set_size_request(206, 286)
            cover_overlay.set_child(picture)
        else:
            placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            placeholder.set_valign(Gtk.Align.CENTER)
            placeholder.set_halign(Gtk.Align.CENTER)
            placeholder.set_margin_start(14)
            placeholder.set_margin_end(14)

            icon = Gtk.Image.new_from_icon_name("applications-games-symbolic")
            icon.set_pixel_size(48)
            icon.add_css_class("dim-label")
            placeholder.append(icon)

            ph_label = Gtk.Label(label=game.title)
            ph_label.set_wrap(True)
            ph_label.set_justify(Gtk.Justification.CENTER)
            ph_label.set_max_width_chars(18)
            ph_label.set_ellipsize(Pango.EllipsizeMode.END)
            ph_label.set_lines(3)
            ph_label.add_css_class("cover-placeholder-title")
            placeholder.append(ph_label)
            cover_overlay.set_child(placeholder)

        self.append(cover_overlay)

        # 2. Title & Metadata
        title_lbl = Gtk.Label(label=game.title)
        title_lbl.set_halign(Gtk.Align.START)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_lbl.set_max_width_chars(24)
        title_lbl.add_css_class("title-4")
        title_lbl.set_tooltip_text(game.title)
        self.append(title_lbl)

        meta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        shared = f" (shared with {', '.join(shares_with)})" if shares_with else ""
        bottle_lbl = Gtk.Label(label=f"Bottle: {game.bottle_name}{shared}")
        bottle_lbl.set_halign(Gtk.Align.START)
        bottle_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        bottle_lbl.add_css_class("caption")
        bottle_lbl.add_css_class("dim-label")
        bottle_lbl.set_tooltip_text(f"{game.bottle_path}{shared}")
        meta_box.append(bottle_lbl)

        size_str = format_byte_size(game.disk_usage_bytes) if game.disk_usage_bytes > 0 else "Size unknown"
        size_lbl = Gtk.Label(label=f"Size: {size_str}")
        size_lbl.set_halign(Gtk.Align.START)
        size_lbl.add_css_class("caption")
        size_lbl.add_css_class("dim-label")
        meta_box.append(size_lbl)
        self.append(meta_box)

        # 3. Feature Pills (Keep-Alive Wrapper & Controller Paddles)
        badges_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if game.wrapper_applied:
            w_lbl = Gtk.Label(label="Steam Keep-Alive")
            w_lbl.add_css_class("badge-pill")
            w_lbl.add_css_class("badge-wrapper")
            w_lbl.set_tooltip_text(
                f"Steam process-tracking & fresh wineserver script active:\n{game.wrapper_reason}\n({game.wrapper_script_path})"
            )
            badges_box.append(w_lbl)

        if game.controller_template_path:
            c_lbl = Gtk.Label(label="L4-R5 Paddles")
            c_lbl.add_css_class("badge-pill")
            c_lbl.add_css_class("badge-controller")
            c_lbl.set_tooltip_text("Rear paddles pre-mapped: L4→A, L5→X, R4→B, R5→Y")
            badges_box.append(c_lbl)

        if badges_box.get_first_child() is not None:
            self.append(badges_box)

        # 4. Action Buttons Row (Launch via Steam, Configure .exe, Delete)
        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions_box.set_margin_top(4)

        launch_btn = Gtk.Button()
        launch_btn.set_hexpand(True)
        launch_btn.add_css_class("suggested-action")
        launch_content = Adw.ButtonContent()
        launch_content.set_icon_name("media-playback-start-symbolic")
        launch_content.set_label("Launch")
        launch_btn.set_child(launch_content)
        launch_btn.set_tooltip_text(f"Launch via Steam (steam://rungameid/{game.appid_64})")
        launch_btn.connect("clicked", lambda *_: on_launch(self.game))
        actions_box.append(launch_btn)

        cfg_btn = Gtk.Button.new_from_icon_name("document-properties-symbolic")
        cfg_btn.set_tooltip_text("Override Game .exe / Wrapper / Refresh Artwork")
        cfg_btn.connect("clicked", lambda *_: on_configure(self.game))
        actions_box.append(cfg_btn)

        del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        del_btn.add_css_class("destructive-action")
        del_btn.set_tooltip_text("Uninstall Game, Delete Bottle & Clean Up Steam")
        del_btn.connect("clicked", lambda *_: on_delete(self.game))
        actions_box.append(del_btn)

        self.append(actions_box)

    @staticmethod
    def _resolve_cover_path(game: InstalledGame) -> Path | None:
        for cand_str in (game.cover_vertical_path, game.cover_horizontal_path, game.hero_path):
            if cand_str:
                p = Path(cand_str)
                if p.is_file():
                    return p
        return None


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
        _, self._candidates = scan_game_executables(
            bottle_path=bottle_path,
            preferred_game_dir=install_dir if (install_dir and install_dir.is_dir()) else None,
            game_title=game.title,
        )
        # In a shared Bottle the scan can also return another game's programs
        if install_dir is not None:
            self._candidates = [c for c in self._candidates if Path(c.path).is_relative_to(install_dir)]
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
        pol_idx = next(
            (
                i
                for i, (k, _) in enumerate(LAUNCH_POLICY_OPTIONS)
                if k == self.game.launch_policy
            ),
            0,
        )
        self.policy_combo.set_selected(pol_idx)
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
            self._custom_exe_path = Path(self._candidates[idx].path)
            self._browse_row.set_subtitle(GLib.markup_escape_text(str(self._custom_exe_path)))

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
        replace_own = self.replace_switch.get_active()

        def _worker() -> None:
            try:
                updated = self.pipeline.reconfigure_game(
                    self.game,
                    new_exe_path=target_exe,
                    launch_policy=policy,
                    strip_overlay_preload=strip_overlay,
                    refresh_artwork=refresh_art,
                    replace_own_shortcut=replace_own,
                )
                err = ""
            except Exception as exc:
                updated = self.game
                err = str(exc)

            def _finish() -> bool:
                self._save_btn.set_sensitive(True)
                if err:
                    show_error(self, "Not Updated", err)
                else:
                    self.on_updated(updated, f"Updated '{updated.title}'.")
                    self.close()
                return False

            GLib.idle_add(_finish)

        threading.Thread(target=_worker, daemon=True).start()
