"""Main libadwaita Library & Uninstaller Application Window."""

from __future__ import annotations

from pathlib import Path
from typing import Callable


import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk

from core.bottles import BottlesError
from core.catalog import DEFAULT_DB_PATH
from core.config import ConfigManager
from core.downloader import DownloadItem, DownloadManager, DownloaderError, ProxyConfig
from core.installer import InstallProgress, format_byte_size
from core.models import InstalledGame
from core.pipeline import GamePipeline
from core.steam import SteamManager
from ui.background import run_async
from ui.downloads_tab import DownloadsTab
from ui.discover_tab import DiscoverTab
from ui.messages import plain_toast, show_error
from ui.storage_dialog import StorageDialog
from ui.import_dialog import ImportDialog
from ui.game_card import GameCard, ReconfigureGameDialog
from ui.install_dialog import InstallRepackDialog
from ui.settings_dialog import SettingsDialog


class MainWindow(Adw.ApplicationWindow):
    """Main Library window showing all managed GameCask Bottles games."""

    def __init__(self, app: Adw.Application, config: ConfigManager) -> None:
        super().__init__(application=app)
        self.set_title("GameCask")
        self.set_default_size(1040, 740)

        self.config = config
        self.pipeline = GamePipeline(config)
        self._search_query = ""
        self._active_install_dialog: InstallRepackDialog | None = None
        self._working = False
        self._downloads_manager: DownloadManager | None = None
        self.connect("close-request", self._on_close_request)

        self._build_ui()
        self.refresh_library_view()
        # Finding Bottles takes a moment, so do it before a window needs it
        run_async(self.pipeline.list_drives, lambda _drives, _error: None)
        for warning in config.load_warnings:
            self.toast_overlay.add_toast(plain_toast(warning, timeout=0))

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        # Header Bar
        header = Adw.HeaderBar()
        self.install_btn = Gtk.Button()
        self.install_btn.add_css_class("suggested-action")
        install_content = Adw.ButtonContent()
        install_content.set_icon_name("list-add-symbolic")
        install_content.set_label("Install Repack")
        self.install_btn.set_child(install_content)
        self.install_btn.set_tooltip_text("Install a repack into an isolated Gaming Bottle")
        self.install_btn.connect("clicked", self._on_install_clicked)
        header.pack_start(self.install_btn)

        # Right-side header controls: Search, Refresh Disk Usage, Preferences
        settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        settings_btn.set_tooltip_text("Preferences (SteamGridDB API Key, Bottles, Controller)")
        settings_btn.connect("clicked", self._on_settings_clicked)
        header.pack_end(settings_btn)

        self.refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.refresh_btn.set_tooltip_text("Recalculate Bottle disk usage")
        self.refresh_btn.connect("clicked", self._on_refresh_sizes_clicked)
        header.pack_end(self.refresh_btn)

        storage_btn = Gtk.Button.new_from_icon_name("drive-harddisk-symbolic")
        storage_btn.set_tooltip_text("Storage: game sizes, drives, and moving games")
        storage_btn.connect("clicked", self._on_storage_clicked)
        header.pack_end(storage_btn)

        self.import_btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        self.import_btn.set_tooltip_text("Import games already installed in Bottles")
        self.import_btn.connect("clicked", self._on_import_clicked)
        header.pack_start(self.import_btn)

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

        # Navigation stack: Library, Discover, Downloads
        self.view_stack = Adw.ViewStack()
        self.view_stack.set_transition_type(Adw.ViewStackTransitionType.SLIDE_LEFT_RIGHT)

        # Library content: Empty State vs Populated Grid
        self.library_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        empty_page = Adw.StatusPage()
        empty_page.set_icon_name("io.github.mjcrix.GameCask")
        empty_page.set_title("No Repack Games Installed Yet")
        empty_page.set_description(
            "Install repacks into dedicated Gaming Bottles with automatic VC++/DirectX dependencies, "
            "silent headless unpacking, SteamGridDB artwork, keep-alive tracking, and L4/L5/R4/R5 Steam Controller paddles."
        )
        empty_cta = Gtk.Button(label="Select Repack Folder…")
        empty_cta.add_css_class("suggested-action")
        empty_cta.add_css_class("pill")
        empty_cta.set_halign(Gtk.Align.CENTER)
        empty_cta.connect("clicked", self._on_install_clicked)
        import_cta = Gtk.Button(label="Import From Bottles…")
        import_cta.add_css_class("pill")
        import_cta.connect("clicked", self._on_import_clicked)
        empty_buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        empty_buttons.append(empty_cta)
        empty_buttons.append(import_cta)
        empty_page.set_child(empty_buttons)
        self.library_box.append(empty_page)

        # Populated Library Grid + Footer Summary
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        self.flowbox = Gtk.FlowBox()
        self.flowbox.set_valign(Gtk.Align.START)
        self.flowbox.set_max_children_per_line(20)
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
        self.library_box.append(scrolled)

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
        self.library_box.append(footer)

        self.view_stack.add_titled_with_icon(
            self.library_box, "library", "Library", "view-grid-symbolic"
        )

        self.discover_tab = DiscoverTab(
            self.config,
            self._get_downloads_manager,
            on_toast=lambda msg: self.toast_overlay.add_toast(plain_toast(msg)),
            db_path=DEFAULT_DB_PATH,
        )
        self.view_stack.add_titled_with_icon(
            self.discover_tab, "discover", "Discover", "system-software-install-symbolic"
        )

        self.downloads_tab = DownloadsTab(
            lambda: self._downloads_manager,
            on_install=self._on_install_from_download,
        )
        self.view_stack.add_titled_with_icon(
            self.downloads_tab, "downloads", "Downloads", "folder-download-symbolic"
        )

        self.view_switcher_bar = Adw.ViewSwitcherBar()
        self.view_switcher_bar.set_stack(self.view_stack)
        self.view_switcher_bar.set_reveal(True)
        toolbar_view.add_bottom_bar(self.view_switcher_bar)

        self.view_stack.connect("notify::visible-child-name", self._on_visible_child_changed)
        self.view_stack.set_visible_child_name("library")

        toolbar_view.set_content(self.view_stack)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

    # ------------------------------------------------------------------
    # Downloads manager (created lazily so libtorrent is only needed on demand)
    # ------------------------------------------------------------------

    def _get_downloads_manager(self) -> DownloadManager | None:
        if self._downloads_manager is None:
            s = self.config.settings
            proxy = ProxyConfig(
                enabled=s.proxy_enabled,
                host=s.proxy_host,
                port=s.proxy_port,
                username=s.proxy_username,
                password=s.proxy_password,
            )
            self._downloads_manager = DownloadManager(
                on_progress=lambda _item: self.downloads_tab.schedule_refresh(),
                on_complete=self._on_download_complete,
                proxy=proxy,
            )
            try:
                self._downloads_manager.start()
            except DownloaderError as exc:
                self._downloads_manager = None
                show_error(self, "Downloads Unavailable", str(exc))
                return None
        return self._downloads_manager

    def _on_download_complete(self, item: DownloadItem) -> None:
        self.downloads_tab.schedule_refresh()
        toast = plain_toast(f"Finished downloading: {item.name or item.id[:8]}")
        toast.set_button_label("Install")
        toast.connect("button-clicked", lambda *_: self._on_install_from_download(item))
        GLib.idle_add(self.toast_overlay.add_toast, toast)

    def _on_visible_child_changed(self, *_args: object) -> None:
        name = self.view_stack.get_visible_child_name()
        on_library = name in ("library", "empty")
        self.install_btn.set_visible(on_library)
        self.import_btn.set_visible(on_library)
        self.refresh_btn.set_visible(on_library)
        self.search_toggle.set_visible(on_library)
        self.search_bar.set_visible(on_library and self.search_toggle.get_active())
        if name == "discover":
            self.discover_tab.refresh()
        elif name == "downloads":
            self.downloads_tab.schedule_refresh()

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
            self._show_library_child("empty")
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
                shares_with=[
                    g.title for g in all_games if g.id != game.id and g.bottle_path == game.bottle_path
                ],
            )
            self.flowbox.append(card)

        total_bytes = sum(g.disk_usage_bytes for g in all_games)
        self.summary_label.set_label(
            f"{len(all_games)} installed {'game' if len(all_games) == 1 else 'games'} • "
            f"Total size: {format_byte_size(total_bytes)}"
        )
        self._show_library_child("library")

    def _show_library_child(self, name: str) -> None:
        """Toggle the empty-status page vs the populated grid inside the Library page."""
        children = []
        child = self.library_box.get_first_child()
        while child is not None:
            children.append(child)
            child = child.get_next_sibling()
        empty_page, scrolled, footer = (children + [None, None, None])[:3]
        if empty_page is not None:
            empty_page.set_visible(name == "empty")
        if scrolled is not None:
            scrolled.set_visible(name == "library" and self.flowbox.get_first_child() is not None)
        if footer is not None:
            footer.set_visible(name == "library" and self.flowbox.get_first_child() is not None)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _set_working(self, working: bool) -> None:
        self._working = working

    def _on_close_request(self, *_args: object) -> bool:
        if self._working:
            self.toast_overlay.add_toast(plain_toast("Wait for the current task to finish, or cancel it, before closing."))
            return True
        if self._downloads_manager is not None:
            try:
                self._downloads_manager.stop()
            except DownloaderError:
                pass
            self._downloads_manager = None
        return False

    def _is_busy(self) -> bool:
        """Moves, imports and installs all change Bottles and Steam, so run one at a time."""
        dlg = self._active_install_dialog
        busy = self._working or (dlg is not None and dlg.is_running)
        if busy:
            self.toast_overlay.add_toast(plain_toast("Wait for the current task to finish first."))
        return busy

    def _on_storage_clicked(self, *_args: object) -> None:
        if not self._is_busy():
            self._open(lambda: StorageDialog(self.pipeline, self.refresh_library_view, self._set_working))

    def _open(self, make_dialog: Callable[[], Adw.Dialog]) -> Adw.Dialog | None:
        """Open a dialog that needs Bottles, or explain why it cannot."""
        try:
            dialog = make_dialog()
        except BottlesError as exc:
            show_error(self, "Bottles Is Not Available", str(exc))
            return None
        dialog.present(self)
        return dialog

    def _on_import_clicked(self, *_args: object) -> None:
        if not self._is_busy():
            ImportDialog(self.pipeline, self.refresh_library_view, self._set_working).present(self)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text()
        self.refresh_library_view()

    def _on_settings_clicked(self, *_args: object) -> None:
        dlg = SettingsDialog(self.config, on_saved=self._on_settings_saved)
        dlg.connect("closed", self._on_settings_closed)
        dlg.present(self)

    def _on_settings_saved(self) -> None:
        """Settings changed while the dialog is open: keep running downloads' proxy in sync."""
        manager = self._downloads_manager
        if manager is None:
            return
        s = self.config.settings
        try:
            manager.apply_proxy(
                ProxyConfig(
                    enabled=s.proxy_enabled,
                    host=s.proxy_host,
                    port=s.proxy_port,
                    username=s.proxy_username,
                    password=s.proxy_password,
                )
            )
        except DownloaderError:
            pass

    def _on_settings_closed(self, *_args: object) -> None:
        self.downloads_tab.schedule_refresh()
        self.discover_tab.refresh()

    def _on_show_active_install(self, *_args: object) -> None:
        if self._active_install_dialog is not None:
            self._active_install_dialog.present(self)

    def _on_install_clicked(self, *_args: object) -> None:
        self._open_install_dialog()

    def _on_install_from_download(self, item: DownloadItem) -> None:
        folder = Path(item.save_path)
        if not folder.is_dir():
            show_error(
                self,
                "Download Folder Not Found",
                f"Could not find '{folder}'. It may have been moved or deleted.",
            )
            return
        self._open_install_dialog(initial_folder=folder)

    def _open_install_dialog(self, initial_folder: Path | None = None) -> None:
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
                plain_toast(f"Added '{game.title}' to Library & Steam.")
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
                    show_error(self, "Install Failed", err_msg)

        self._active_install_dialog = self._open(
            lambda: InstallRepackDialog(
                parent=self,
                pipeline=self.pipeline,
                on_completed=_after_install,
                on_background_progress=_on_bg_progress,
                on_state_changed=_on_state_changed,
                initial_folder=initial_folder,
            )
        )

    def _on_refresh_sizes_clicked(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)

        def done(_result: None, error: str) -> None:
            btn.set_sensitive(True)
            self.refresh_library_view()
            self.toast_overlay.add_toast(plain_toast(error or "Updated game sizes."))

        run_async(self.pipeline.refresh_disk_sizes, done)

    def _on_launch_game(self, game: InstalledGame) -> None:
        try:
            SteamManager.launch_via_steam(game.appid_64)
            self.toast_overlay.add_toast(
                plain_toast(f"Launching '{game.title}' via Steam (steam://rungameid/{game.appid_64})…")
            )
        except Exception as exc:
            self.toast_overlay.add_toast(plain_toast(f"Launch error: {exc}"))

    def _on_configure_game(self, game: InstalledGame) -> None:
        def _updated(_g: InstalledGame, msg: str) -> None:
            self.refresh_library_view()
            if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                self.steam_banner.set_revealed(True)
            self.toast_overlay.add_toast(plain_toast(msg))

        dlg = ReconfigureGameDialog(
            parent=self,
            game=game,
            pipeline=self.pipeline,
            on_updated=_updated,
        )
        dlg.present(self)

    def _on_confirm_delete_game(self, game: InstalledGame) -> None:
        size_str = format_byte_size(game.disk_usage_bytes)
        others = self.pipeline.other_games_in_bottle(game)
        files = (
            f"• This game's files ({size_str}). Its Bottle stays because it also holds: {', '.join(others)}\n"
            if others
            else f"• The whole Bottle '{game.bottle_name}' ({size_str}), including any saves in it\n"
        )
        body = (
            f"This will permanently delete:\n"
            f"{files}"
            f"• Steam Non-Steam shortcut (AppID {game.appid_32}) from shortcuts.vdf\n"
            f"• Artwork files in config/grid/ and Steam Input controller profile"
        )
        remove_hint = "\n\nRemove From List only hides it from GameCask and deletes nothing."
        if game.wrapper_script_path:
            body += f"\n• Launch wrapper script ({game.wrapper_script_path})"

        alert = Adw.AlertDialog.new(
            f"Uninstall {game.title}?",
            body + remove_hint,
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("forget", "Remove From List")
        alert.add_response("uninstall", "Delete & Uninstall")
        alert.set_response_appearance("uninstall", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_resp(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "forget":
                self.config.remove_game(game.id)
                self.refresh_library_view()
            if response != "uninstall" or self._is_busy():
                return
            self._perform_uninstall(game)

        alert.connect("response", _on_resp)
        alert.present(self)

    def _perform_uninstall(self, game: InstalledGame) -> None:
        self.toast_overlay.add_toast(
            plain_toast(f"Uninstalling '{game.title}' and cleaning Bottle & Steam files…")
        )

        def done(_result: None, error: str) -> None:
            self.refresh_library_view()
            if error:
                show_error(self, "Uninstall Problem", error)
                return
            if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                self.steam_banner.set_revealed(True)
            self.toast_overlay.add_toast(plain_toast(f"Completely uninstalled '{game.title}'."))

        run_async(lambda: self.pipeline.uninstall_game(game), done)
