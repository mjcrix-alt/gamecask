"""Main libadwaita Library & Uninstaller Application Window."""

from __future__ import annotations

from collections import deque
from pathlib import Path
import subprocess
import sys
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk

from core.bottles import BottlesError
from core.config import ConfigManager
from core.downloader import DownloadItem, DownloadManager, DownloaderError, ProxyConfig
from core.installer import InstallProgress, find_setup_program, format_byte_size
from core.models import InstalledGame
from core.pipeline import GamePipeline
from core.steam import SteamManager
from core.updater import UpdateInfo, Updater
from ui.background import run_async
from ui.downloads_tab import DownloadsTab
from ui.messages import plain_toast, show_error
from ui.saves_tab import SavesTab
from ui.storage_view import StorageView
from ui.import_dialog import ImportDialog
from ui.game_card import ReconfigureGameDialog
from ui.library_view import LibraryView
from ui.install_dialog import InstallRepackDialog, resolve_repack_folder
from ui.settings_dialog import SettingsView


UPDATE_CHECK_SECONDS = 6 * 3600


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
        self._auto_installs: deque[DownloadItem] = deque()
        self.connect("close-request", self._on_close_request)

        self._build_ui()
        self.refresh_library_view()
        # Finding Bottles takes a moment, so do it before a window needs it
        run_async(self.pipeline.list_drives, lambda _drives, _error: None)
        # A game installed on another PC, or before the monitor changed, gets this monitor's settings
        run_async(self.pipeline.match_display_for_all_games, lambda _results, _error: None)
        # Shortcuts made by older versions could stop Steam from seeing that the game is running
        run_async(
            lambda: self.pipeline.make_steam_manager().fix_all_start_dirs(self.config.games),
            lambda _done, _error: None,
        )
        for warning in config.load_warnings:
            self._toast(warning, timeout=0)

        self.updater = Updater()
        self._update: UpdateInfo | None = None
        self._updated = False
        GLib.timeout_add_seconds(5, self._check_for_updates)
        GLib.timeout_add_seconds(UPDATE_CHECK_SECONDS, self._check_for_updates)

    def _build_ui(self) -> None:
        self.add_css_class("gc-window")
        self.toast_overlay = Adw.ToastOverlay()
        split = Adw.OverlaySplitView(min_sidebar_width=220, max_sidebar_width=250, sidebar_width_fraction=0.2)
        content = Adw.ToolbarView()
        content.add_top_bar(Adw.HeaderBar(show_title=False))

        banners = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.steam_banner = Adw.Banner.new(
            "Steam was running while shortcuts or controller layouts changed. Restart Steam once so new shortcuts appear."
        )
        self.steam_banner.set_button_label("Dismiss")
        self.steam_banner.connect("button-clicked", lambda b: b.set_revealed(False))
        banners.append(self.steam_banner)
        self.install_banner = Adw.Banner.new("Installing a game in the background…")
        self.install_banner.set_button_label("Show Progress")
        self.install_banner.connect("button-clicked", self._on_show_active_install)
        banners.append(self.install_banner)
        self.update_banner = Adw.Banner.new("A new version of GameCask is available")
        self.update_banner.set_button_label("Update…")
        self.update_banner.connect("button-clicked", self._on_update_banner_clicked)
        banners.append(self.update_banner)
        content.add_top_bar(banners)

        self.view_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=220)
        self.saves_tab = SavesTab(self.config, on_toast=self._toast)
        self.library = LibraryView(self)
        self.downloads_badge = Gtk.Label(visible=False, valign=Gtk.Align.CENTER, css_classes=["gc-nav-badge"])
        self.downloads_tab = DownloadsTab(
            lambda: self._downloads_manager,
            on_install=self._on_install_from_download,
            config=self.config,
            create_manager=self._get_downloads_manager,
            on_open_preferences=self._on_settings_clicked,
            on_badge_changed=self._update_downloads_badge,
        )
        self.storage_view = StorageView(self)
        self.settings_view = SettingsView(self.config, on_saved=self._on_settings_saved, on_toast=self._toast)
        for name, page in (("library", self.library), ("saves", self.saves_tab), ("storage", self.storage_view), ("preferences", self.settings_view),
                           ("downloads", self.downloads_tab)):
            self.view_stack.add_named(page, name)
        content.set_content(self.view_stack)

        split.set_sidebar(self._build_sidebar())
        split.set_content(content)
        self.toast_overlay.set_child(split)
        self.set_content(self.toast_overlay)
        self.show_page("library")

    NAV_PAGES = (
        ("library", "Library", "view-grid-symbolic"),
        ("saves", "Saves", "gamecask-cloud-saves-symbolic"),
        ("storage", "Storage", "drive-harddisk-symbolic"),
        ("downloads", "Downloads", "folder-download-symbolic"),
    )

    def _build_sidebar(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["gc-sidebar"])
        brand = Gtk.Box(spacing=10, css_classes=["gc-brand"])
        brand.append(Gtk.Image(icon_name="io.github.mjcrix.GameCask", pixel_size=34))
        brand.append(Gtk.Label(label="GameCask"))
        box.append(brand)

        self.nav = Gtk.ListBox(css_classes=["gc-nav"], selection_mode=Gtk.SelectionMode.SINGLE)
        self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
        for name, title, icon in self.NAV_PAGES:
            inner = Gtk.Box(spacing=12)
            inner.append(Gtk.Image(icon_name=icon))
            inner.append(Gtk.Label(label=title, xalign=0, hexpand=True))
            if name == "downloads":
                inner.append(self.downloads_badge)
            row = Gtk.ListBoxRow(child=inner)
            row.page = name
            self.nav.append(row)
            self._nav_rows[name] = row
        self.nav.connect("row-activated", lambda _list, row: self.show_page(row.page))
        box.append(self.nav)

        install = Gtk.Button(child=Adw.ButtonContent(label="Install a Game", icon_name="list-add-symbolic"),
                             css_classes=["gc-ghost"], margin_top=12)
        install.connect("clicked", self._on_install_clicked)
        box.append(install)
        box.append(Gtk.Box(vexpand=True))

        self.sync_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, css_classes=["gc-sync-status"])
        top = Gtk.Box(spacing=8)
        top.append(Gtk.Box(css_classes=["gc-dot"], valign=Gtk.Align.CENTER))
        self.sync_title = Gtk.Label(xalign=0, css_classes=["heading"])
        top.append(self.sync_title)
        self.sync_status.append(top)
        self.sync_detail = Gtk.Label(xalign=0, wrap=True, css_classes=["gc-muted", "caption"])
        self.sync_status.append(self.sync_detail)
        clickable_status = Gtk.GestureClick()
        clickable_status.connect("released", lambda *_: self.show_page("saves"))
        self.sync_status.add_controller(clickable_status)
        self.sync_status.set_cursor_from_name("pointer")
        box.append(self.sync_status)
        self._update_sync_status()

        prefs = Gtk.Button(css_classes=["flat", "gc-prefs-button"], margin_top=4)
        self.prefs_button = prefs
        prefs.set_child(Adw.ButtonContent(label="Preferences", icon_name="emblem-system-symbolic", halign=Gtk.Align.START))
        prefs.connect("clicked", self._on_settings_clicked)
        box.append(prefs)
        return box

    def _update_downloads_badge(self, active_count: int) -> None:
        self.downloads_badge.set_label(str(active_count))
        self.downloads_badge.set_visible(active_count > 0)

    def _update_sync_status(self) -> None:
        store = self.saves_tab.store
        if store.signed_in:
            from core.savesync import pc_name

            self.sync_status.remove_css_class("gc-off")
            self.sync_title.set_label("Save sync on")
            background = self.config.settings.background_save_sync
            self.sync_detail.set_label(f"{pc_name(self.config)} · {'in the background' if background else 'by hand'}")
        else:
            self.sync_status.add_css_class("gc-off")
            self.sync_title.set_label("Save sync off")
            self.sync_detail.set_label("Sign in from Saves")

    def show_page(self, name: str) -> None:
        leaving = self.view_stack.get_visible_child_name()
        self.view_stack.set_visible_child_name(name)
        if name in self._nav_rows:
            self.nav.select_row(self._nav_rows[name])
        else:
            self.nav.unselect_all()
        self.prefs_button.set_state_flags(Gtk.StateFlags.CHECKED, False) if name == "preferences" else self.prefs_button.unset_state_flags(Gtk.StateFlags.CHECKED)
        if leaving == "preferences" and name != "preferences":
            self._on_settings_closed()
        self._update_sync_status()
        if name == "saves":
            self.saves_tab.refresh()
        elif name == "storage":
            self.storage_view.reload()
        elif name == "downloads":
            self.downloads_tab.schedule_refresh()

    # ------------------------------------------------------------------
    # Downloads manager (created lazily so libtorrent is only needed on demand)
    # ------------------------------------------------------------------

    def _proxy_config(self) -> ProxyConfig:
        s = self.config.settings
        return ProxyConfig(
            enabled=s.proxy_enabled,
            host=s.proxy_host,
            port=s.proxy_port,
            username=s.proxy_username,
            password=s.proxy_password,
        )

    def _get_downloads_manager(self) -> DownloadManager | None:
        if self._downloads_manager is None:
            self._downloads_manager = DownloadManager(
                on_progress=lambda _item: self.downloads_tab.schedule_refresh(),
                on_complete=self._on_download_complete,
                proxy=self._proxy_config(),
            )
            try:
                self._downloads_manager.start()
            except DownloaderError as exc:
                self._downloads_manager = None
                show_error(self, "Downloads Unavailable", str(exc))
                return None
        return self._downloads_manager

    def _on_download_complete(self, item: DownloadItem) -> None:
        """Runs in the downloads thread."""
        self.downloads_tab.schedule_refresh()
        GLib.idle_add(self._download_finished, item)

    def _download_finished(self, item: DownloadItem) -> bool:
        if self.config.settings.auto_install_downloads:
            self._auto_installs.append(item)
            self._start_next_auto_install()
        else:
            toast = plain_toast(f"Finished downloading: {item.name or item.id[:8]}")
            toast.set_button_label("Install")
            toast.connect("button-clicked", lambda *_: self._on_install_from_download(item))
            self.toast_overlay.add_toast(toast)
        return GLib.SOURCE_REMOVE

    def _start_next_auto_install(self) -> None:
        """Install the next finished download, unless something else is still running."""
        while self._auto_installs and not self._task_running():
            item = self._auto_installs.popleft()
            name = item.name or Path(item.save_path).name
            folder = resolve_repack_folder(Path(item.save_path))
            if find_setup_program(folder) is None:
                self._toast(f"'{name}' was downloaded, but has no setup program to install.")
                continue
            try:
                dialog = self._make_install_dialog(folder)
            except BottlesError as exc:
                show_error(self, "Bottles Is Not Available", str(exc))
                continue
            self._active_install_dialog = dialog
            if dialog.start_automatically():
                self._toast(f"Installing '{name}' in the background.")

    # ------------------------------------------------------------------
    # Library Rendering
    # ------------------------------------------------------------------

    def refresh_library_view(self) -> None:
        self.library.refresh()
        self._update_sync_status()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _toast(self, text: str, timeout: int = 5) -> None:
        self.toast_overlay.add_toast(plain_toast(text, timeout))

    def _suggest_steam_restart(self) -> None:
        if not self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
            self.steam_banner.set_revealed(True)

    def _set_working(self, working: bool) -> None:
        self._working = working
        if not working:
            self._start_next_auto_install()

    def _on_close_request(self, *_args: object) -> bool:
        if self._task_running():
            self._toast("Wait for the current task to finish, or cancel it, before closing.")
            return True
        if self._downloads_manager is not None:
            try:
                self._downloads_manager.stop()
            except DownloaderError:
                pass
            self._downloads_manager = None
        return False

    def _task_running(self) -> bool:
        dialog = self._active_install_dialog
        return self._working or (dialog is not None and dialog.is_running)

    def _is_busy(self) -> bool:
        """Moves, imports and installs all change Bottles and Steam, so run one at a time."""
        busy = self._task_running()
        if busy:
            self._toast("Wait for the current task to finish first.")
        return busy

    def _on_storage_clicked(self, *_args: object) -> None:
        self.show_page("storage")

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
            before = {g.id for g in self.config.games}

            def imported() -> None:
                self.refresh_library_view()
                self.saves_tab.offer_cloud_saves([g for g in self.config.games if g.id not in before])

            ImportDialog(self.pipeline, imported, self._set_working).present(self)

    def _on_settings_clicked(self, *_args: object) -> None:
        self.show_page("preferences")

    def _on_settings_saved(self) -> None:
        """Settings changed while the dialog is open: keep running downloads' proxy in sync."""
        manager = self._downloads_manager
        if manager is None:
            return
        try:
            manager.apply_proxy(self._proxy_config())
        except DownloaderError:
            pass

    def _on_settings_closed(self, *_args: object) -> None:
        self._update_sync_status()
        self.downloads_tab.schedule_refresh()

    def open_magnet(self, uri: str) -> None:
        """A magnet link opened from the browser: show Downloads and confirm it."""
        self.show_page("downloads")
        self.downloads_tab.ask_for_magnet(uri)

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def _check_for_updates(self) -> bool:
        """Runs at start-up and every few hours. Returns True to keep the timer going."""
        if self.config.settings.check_for_updates and not self._updated:
            run_async(self.updater.check, self._update_checked)
        return True

    def _update_checked(self, update: UpdateInfo | None, _error: str) -> None:
        if update is None:
            return  # Up to date, offline, or not a git checkout: say nothing
        self._update = update
        self.update_banner.set_title("A new version of GameCask is available")
        self.update_banner.set_button_label("Update…")
        self.update_banner.set_revealed(True)

    def _on_update_banner_clicked(self, *_args: object) -> None:
        if self._updated:
            self._restart()
            return
        update = self._update
        if update is None:
            return
        changes = "\n".join(f"• {c}" for c in update.changes)
        more = update.behind - len(update.changes)
        if more > 0:
            changes += f"\n…and {more} more"
        alert = Adw.AlertDialog(
            heading="Update GameCask?",
            body=f"What's new:\n\n{changes}\n\nGameCask restarts afterwards. Your games and settings are kept.",
        )
        alert.add_response("cancel", "Not Now")
        alert.add_response("update", "Update")
        alert.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
        alert.set_default_response("update")
        alert.connect("response", lambda _a, r: r == "update" and self._install_update())
        alert.present(self)

    def _install_update(self) -> None:
        self.update_banner.set_title("Updating GameCask…")
        self.update_banner.set_button_label("")

        def done(_result: None, error: str) -> None:
            if error:
                self.update_banner.set_revealed(False)
                show_error(self, "GameCask Was Not Updated", error)
                return
            self._updated = True
            self.updater.restart_sync_service()
            self.update_banner.set_title("GameCask was updated. Restart it to use the new version.")
            self.update_banner.set_button_label("Restart")

        run_async(self.updater.update, done)

    def _restart(self) -> None:
        if self._task_running():
            self._toast("GameCask will be ready to restart when the current task finishes.")
            return
        main_py = Path(__file__).resolve().parent.parent / "main.py"
        # Start the new GameCask once this one has gone, so they don't meet
        subprocess.Popen(
            ["sh", "-c", 'sleep 1; exec "$0" "$1"', sys.executable, str(main_py)],
            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.get_application().quit()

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

        self._active_install_dialog = self._open(lambda: self._make_install_dialog(initial_folder))

    def _make_install_dialog(self, initial_folder: Path | None) -> InstallRepackDialog:
        def _after_install(game: InstalledGame) -> None:
            self.install_banner.set_revealed(False)
            self._active_install_dialog = None
            self.refresh_library_view()
            self._suggest_steam_restart()
            self._toast(f"Added '{game.title}' to Library & Steam.")
            self.saves_tab.offer_cloud_saves([game])
            self._start_next_auto_install()

        def _on_bg_progress(title: str, prog: InstallProgress) -> None:
            pct = f"{int(prog.fraction * 100)}%" if prog.fraction >= 0 else "unpacking…"
            self.install_banner.set_title(
                GLib.markup_escape_text(f"Installing '{title}' — {prog.stage_title} ({pct})")
            )

        def _on_state_changed(running: bool, err_msg: str) -> None:
            self.install_banner.set_revealed(running)
            if err_msg:
                show_error(self, "Install Failed", err_msg)
                self._start_next_auto_install()

        return InstallRepackDialog(
            parent=self,
            pipeline=self.pipeline,
            on_completed=_after_install,
            on_background_progress=_on_bg_progress,
            on_state_changed=_on_state_changed,
            on_notice=self._toast,
            initial_folder=initial_folder,
        )

    def _on_refresh_sizes_clicked(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)

        def done(_result: None, error: str) -> None:
            btn.set_sensitive(True)
            self.refresh_library_view()
            self._toast(error or "Updated game sizes.")

        run_async(self.pipeline.refresh_disk_sizes, done)

    def _on_launch_game(self, game: InstalledGame) -> None:
        try:
            SteamManager.launch_via_steam(game.appid_64)
            self._toast(f"Launching '{game.title}' via Steam (steam://rungameid/{game.appid_64})…")
        except Exception as exc:
            self._toast(f"Launch error: {exc}")

    def _on_configure_game(self, game: InstalledGame) -> None:
        def _updated(_g: InstalledGame, msg: str) -> None:
            self.refresh_library_view()
            self._suggest_steam_restart()
            self._toast(msg)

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
        self._toast(f"Uninstalling '{game.title}' and cleaning Bottle & Steam files…")

        def done(_result: None, error: str) -> None:
            self.refresh_library_view()
            if error:
                show_error(self, "Uninstall Problem", error)
                return
            self._suggest_steam_restart()
            self._toast(f"Completely uninstalled '{game.title}'.")

        run_async(lambda: self.pipeline.uninstall_game(game), done)
