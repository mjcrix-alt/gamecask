"""Main libadwaita Library & Uninstaller Application Window."""

from __future__ import annotations

import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk

from core.config import ConfigManager
from core.installer import InstallProgress, format_byte_size
from core.models import InstalledGame
from core.pipeline import GamePipeline
from core.steam import SteamManager
from ui.game_card import GameCard, ReconfigureGameDialog
from ui.install_dialog import InstallRepackDialog
from ui.settings_dialog import SettingsDialog


class MainWindow(Adw.ApplicationWindow):
    """Main Library window showing all managed FitGirl Bottles games."""

    def __init__(self, app: Adw.Application, config: ConfigManager) -> None:
        super().__init__(application=app)
        self.set_title("FitGirl Bottles & Steam Manager")
        self.set_default_size(1040, 740)

        self.config = config
        self.pipeline = GamePipeline(config)
        self._search_query = ""
        self._active_install_dialog: InstallRepackDialog | None = None

        self._build_ui()
        self.refresh_library_view()

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        # Header Bar
        header = Adw.HeaderBar()
        install_btn = Gtk.Button()
        install_btn.add_css_class("suggested-action")
        install_content = Adw.ButtonContent()
        install_content.set_icon_name("list-add-symbolic")
        install_content.set_label("Install Repack")
        install_btn.set_child(install_content)
        install_btn.set_tooltip_text("Install a FitGirl repack into an isolated Gaming Bottle")
        install_btn.connect("clicked", self._on_install_clicked)
        header.pack_start(install_btn)

        # Right-side header controls: Search, Refresh Disk Usage, Preferences
        settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        settings_btn.set_tooltip_text("Preferences (SteamGridDB API Key, Bottles, Controller)")
        settings_btn.connect("clicked", self._on_settings_clicked)
        header.pack_end(settings_btn)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Recalculate Bottle disk usage")
        refresh_btn.connect("clicked", self._on_refresh_sizes_clicked)
        header.pack_end(refresh_btn)

        self.search_toggle = Gtk.ToggleButton()
        self.search_toggle.set_icon_name("system-search-symbolic")
        self.search_toggle.set_tooltip_text("Search installed games")
        header.pack_end(self.search_toggle)

        toolbar_view.add_top_bar(header)

        # Search Bar + Steam Reload Banner
        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.search_bar = Gtk.SearchBar()
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Filter games by title or Bottle name…")
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_bar.set_child(self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        self.search_toggle.bind_property(
            "active",
            self.search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        top_box.append(self.search_bar)

        self.steam_banner = Adw.Banner.new(
            "Steam was running while shortcuts or controller layouts changed — restart Steam once so new shortcuts appear."
        )
        self.steam_banner.set_button_label("Dismiss")
        self.steam_banner.connect("button-clicked", lambda b: b.set_revealed(False))
        self.steam_banner.set_revealed(False)
        top_box.append(self.steam_banner)

        self.install_banner = Adw.Banner.new("Installing repack in background…")
        self.install_banner.set_button_label("Show Progress")
        self.install_banner.connect("button-clicked", self._on_show_active_install)
        self.install_banner.set_revealed(False)
        top_box.append(self.install_banner)

        toolbar_view.add_top_bar(top_box)

        # Main Stack: Empty StatusPage vs Library Grid
        self.content_stack = Gtk.Stack()
        self.content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # Empty State
        empty_page = Adw.StatusPage()
        empty_page.set_icon_name("applications-games-symbolic")
        empty_page.set_title("No Repack Games Installed Yet")
        empty_page.set_description(
            "Install FitGirl repacks into dedicated Gaming Bottles with automatic VC++/DirectX dependencies, "
            "silent headless unpacking, SteamGridDB artwork, keep-alive tracking, and L4/L5/R4/R5 Steam Controller paddles."
        )
        empty_cta = Gtk.Button(label="Select Repack Folder…")
        empty_cta.add_css_class("suggested-action")
        empty_cta.add_css_class("pill")
        empty_cta.set_halign(Gtk.Align.CENTER)
        empty_cta.connect("clicked", self._on_install_clicked)
        empty_page.set_child(empty_cta)
        self.content_stack.add_named(empty_page, "empty")

        # Populated Library Grid + Footer Summary
        lib_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        self.flowbox = Gtk.FlowBox()
        self.flowbox.set_valign(Gtk.Align.START)
        self.flowbox.set_max_children_per_line(6)
        self.flowbox.set_min_children_per_line(1)
        self.flowbox.set_column_spacing(16)
        self.flowbox.set_row_spacing(16)
        self.flowbox.set_homogeneous(True)
        self.flowbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.flowbox.set_margin_top(18)
        self.flowbox.set_margin_bottom(18)
        self.flowbox.set_margin_start(18)
        self.flowbox.set_margin_end(18)
        scrolled.set_child(self.flowbox)
        lib_box.append(scrolled)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        footer.set_margin_top(8)
        footer.set_margin_bottom(10)
        footer.set_margin_start(18)
        footer.set_margin_end(18)
        self.summary_label = Gtk.Label(label="")
        self.summary_label.add_css_class("caption")
        self.summary_label.add_css_class("dim-label")
        self.summary_label.set_halign(Gtk.Align.START)
        footer.append(self.summary_label)
        lib_box.append(footer)

        self.content_stack.add_named(lib_box, "library")

        toolbar_view.set_content(self.content_stack)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

    # ------------------------------------------------------------------
    # Library Rendering
    # ------------------------------------------------------------------

    def refresh_library_view(self) -> None:
        # Remove existing FlowBox children
        while True:
            child = self.flowbox.get_first_child()
            if child is None:
                break
            self.flowbox.remove(child)

        all_games = list(self.config.games)
        if not all_games:
            self.content_stack.set_visible_child_name("empty")
            return

        q = self._search_query.strip().lower()
        filtered = [
            g
            for g in all_games
            if not q or q in g.title.lower() or q in g.bottle_name.lower()
        ]

        for game in filtered:
            card = GameCard(
                game=game,
                on_launch=self._on_launch_game,
                on_configure=self._on_configure_game,
                on_delete=self._on_confirm_delete_game,
            )
            self.flowbox.append(card)

        total_bytes = sum(g.disk_usage_bytes for g in all_games)
        self.summary_label.set_label(
            f"{len(all_games)} installed {'game' if len(all_games) == 1 else 'games'} • "
            f"Total Bottle prefix disk usage: {format_byte_size(total_bytes)}"
        )
        self.content_stack.set_visible_child_name("library")

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text()
        self.refresh_library_view()

    def _on_settings_clicked(self, *_args: object) -> None:
        dlg = SettingsDialog(self.config)
        dlg.present(self)

    def _on_show_active_install(self, *_args: object) -> None:
        if self._active_install_dialog is not None:
            self._active_install_dialog.present(self)

    def _on_install_clicked(self, *_args: object) -> None:
        if self._active_install_dialog is not None and self._active_install_dialog.is_running:
            self._active_install_dialog.present(self)
            return

        def _after_install(game: InstalledGame) -> None:
            self.install_banner.set_revealed(False)
            self._active_install_dialog = None
            self.refresh_library_view()
            if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                self.steam_banner.set_revealed(True)
            self.toast_overlay.add_toast(
                Adw.Toast.new(f"Added '{game.title}' to Library & Steam.")
            )

        def _on_bg_progress(title: str, prog: InstallProgress) -> None:
            pct = f"{int(prog.fraction * 100)}%" if prog.fraction >= 0 else "unpacking…"
            self.install_banner.set_title(
                f"Installing '{title}' — {prog.stage_title} ({pct})"
            )

        def _on_state_changed(running: bool, err_msg: str) -> None:
            if running:
                self.install_banner.set_revealed(True)
            else:
                self.install_banner.set_revealed(False)
                if err_msg:
                    self.toast_overlay.add_toast(Adw.Toast.new(f"Install error: {err_msg}"))

        dlg = InstallRepackDialog(
            parent=self,
            pipeline=self.pipeline,
            on_completed=_after_install,
            on_background_progress=_on_bg_progress,
            on_state_changed=_on_state_changed,
        )
        self._active_install_dialog = dlg
        dlg.present(self)

    def _on_refresh_sizes_clicked(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)

        def _worker() -> None:
            self.pipeline.refresh_disk_sizes()

            def _done() -> bool:
                btn.set_sensitive(True)
                self.refresh_library_view()
                self.toast_overlay.add_toast(Adw.Toast.new("Updated Bottle disk usage."))
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_launch_game(self, game: InstalledGame) -> None:
        try:
            SteamManager.launch_via_steam(game.appid_64)
            self.toast_overlay.add_toast(
                Adw.Toast.new(f"Launching '{game.title}' via Steam (steam://rungameid/{game.appid_64})…")
            )
        except Exception as exc:
            self.toast_overlay.add_toast(Adw.Toast.new(f"Launch error: {exc}"))

    def _on_configure_game(self, game: InstalledGame) -> None:
        def _updated(_g: InstalledGame, msg: str) -> None:
            self.refresh_library_view()
            if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                self.steam_banner.set_revealed(True)
            self.toast_overlay.add_toast(Adw.Toast.new(msg))

        dlg = ReconfigureGameDialog(
            parent=self,
            game=game,
            pipeline=self.pipeline,
            on_updated=_updated,
        )
        dlg.present(self)

    def _on_confirm_delete_game(self, game: InstalledGame) -> None:
        size_str = format_byte_size(game.disk_usage_bytes)
        body = (
            f"This will permanently delete:\n"
            f"• Isolated Gaming Bottle '{game.bottle_name}' ({size_str})\n"
            f"• Steam Non-Steam shortcut (AppID {game.appid_32}) from shortcuts.vdf\n"
            f"• Artwork files in config/grid/ and Steam Input controller profile"
        )
        if game.wrapper_script_path:
            body += f"\n• Launch wrapper script ({game.wrapper_script_path})"

        alert = Adw.AlertDialog.new(
            f"Uninstall {game.title}?",
            body,
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("uninstall", "Delete & Uninstall")
        alert.set_response_appearance("uninstall", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_resp(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "uninstall":
                return
            self._perform_uninstall(game)

        alert.connect("response", _on_resp)
        alert.present(self)

    def _perform_uninstall(self, game: InstalledGame) -> None:
        self.toast_overlay.add_toast(
            Adw.Toast.new(f"Uninstalling '{game.title}' and cleaning Bottle & Steam files…")
        )

        def _worker() -> None:
            err = ""
            try:
                self.pipeline.uninstall_game(game)
            except Exception as exc:
                err = str(exc)

            def _done() -> bool:
                self.refresh_library_view()
                if err:
                    self.toast_overlay.add_toast(Adw.Toast.new(f"Uninstall error: {err}"))
                else:
                    if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                        self.steam_banner.set_revealed(True)
                    self.toast_overlay.add_toast(
                        Adw.Toast.new(f"Completely uninstalled '{game.title}'.")
                    )
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()
