"""Settings dialog (`Adw.PreferencesDialog`) for SteamGridDB, Bottles, Steam, Catalog, and Controller config."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from core.bottles import BottlesManager
from core.config import ConfigManager
from core.models import LaunchPolicy
from core.steam import SteamManager
from core.steamgriddb import SteamGridDBClient
from ui.background import run_async
from ui.messages import plain_toast, show_error

BACKEND_OPTIONS: list[tuple[str, str]] = [
    ("auto", "Auto-Detect (Native or Flatpak)"),
    ("native", "Native (bottles-cli)"),
    ("flatpak", "Flatpak (com.usebottles.bottles)"),
]

LAUNCH_POLICY_OPTIONS: list[tuple[str, str]] = [
    (
        LaunchPolicy.AUTO_WRAPPER.value,
        "Auto Keep-Alive Wrapper (Unreal Shipping & Launchers)",
    ),
    (
        LaunchPolicy.ALWAYS_WRAPPER.value,
        "Always Use Keep-Alive + Fresh Wineserver Wrapper",
    ),
    (
        LaunchPolicy.BOTTLES_CLI.value,
        "Direct bottles-cli run",
    ),
    (
        LaunchPolicy.UMU_PROTON.value,
        "Direct umu-run / Steam Proton on Bottle Prefix",
    ),
]

VDESKTOP_RESOLUTIONS: list[str] = ["1280x720", "1600x900", "1920x1080"]


class SettingsDialog(Adw.PreferencesDialog):
    """Application Preferences dialog."""

    def __init__(
        self,
        config: ConfigManager,
        on_saved: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_title("Preferences")
        self.set_content_width(620)
        self.set_content_height(640)

        self.config = config
        self.on_saved = on_saved
        self._steam_accounts = SteamManager(
            configured_steam_dir=config.settings.steam_dir,
            configured_user_id=config.settings.steam_user_id,
        ).list_accounts()

        self._build_ui()

    def _build_ui(self) -> None:
        settings = self.config.settings
        page = Adw.PreferencesPage()
        page.set_title("General")
        page.set_icon_name("preferences-system-symbolic")
        self.add(page)

        # --------------------------------------------------------------
        # Group 1: SteamGridDB Artwork
        # --------------------------------------------------------------
        sgdb_group = Adw.PreferencesGroup()
        sgdb_group.set_title("SteamGridDB Artwork Automation")
        sgdb_group.set_description(
            "Automatically downloads vertical cover, horizontal grid, hero banner, and logo into Steam's config/grid/ folder."
        )
        page.add(sgdb_group)

        self.api_key_row = Adw.PasswordEntryRow()
        self.api_key_row.set_title("SteamGridDB API Key")
        self.api_key_row.set_text(settings.steamgriddb_api_key)
        self.api_key_row.connect("changed", self._on_any_changed)

        verify_btn = Gtk.Button(label="Verify")
        verify_btn.set_valign(Gtk.Align.CENTER)
        verify_btn.add_css_class("flat")
        verify_btn.connect("clicked", self._on_verify_api_key)
        self.api_key_row.add_suffix(verify_btn)
        sgdb_group.add(self.api_key_row)

        # --------------------------------------------------------------
        # Group 2: Bottles & Repack Installer
        # --------------------------------------------------------------
        bottles_group = Adw.PreferencesGroup()
        bottles_group.set_title("Bottles &amp; Installer Engine")
        bottles_group.set_description("Looking for Bottles…")
        run_async(
            self._describe_detected_bottles,
            lambda text, error: bottles_group.set_description(GLib.markup_escape_text(error or text)),
        )
        page.add(bottles_group)

        backend_model = Gtk.StringList.new([label for _, label in BACKEND_OPTIONS])
        self.backend_row = Adw.ComboRow()
        self.backend_row.set_title("Bottles CLI Backend")
        self.backend_row.set_model(backend_model)
        current_backend_idx = next(
            (i for i, (k, _) in enumerate(BACKEND_OPTIONS) if k == settings.bottles_backend),
            0,
        )
        self.backend_row.set_selected(current_backend_idx)
        self.backend_row.connect("notify::selected", self._on_any_changed)
        bottles_group.add(self.backend_row)

        res_model = Gtk.StringList.new(VDESKTOP_RESOLUTIONS)
        self.res_row = Adw.ComboRow()
        self.res_row.set_title("Mode B Virtual Desktop Resolution")
        self.res_row.set_subtitle("Contained window size used during Manual Install mode")
        self.res_row.set_model(res_model)
        res_idx = (
            VDESKTOP_RESOLUTIONS.index(settings.virtual_desktop_res)
            if settings.virtual_desktop_res in VDESKTOP_RESOLUTIONS
            else 0
        )
        self.res_row.set_selected(res_idx)
        self.res_row.connect("notify::selected", self._on_any_changed)
        bottles_group.add(self.res_row)

        self.quicksfv_row = Adw.SwitchRow()
        self.quicksfv_row.set_title("Suppress QuickSFV Popup in Headless Mode")
        self.quicksfv_row.set_subtitle(
            "Prevents post-unpack MD5 window from blocking unattended silent installs"
        )
        self.quicksfv_row.set_active(settings.block_quicksfv_headless)
        self.quicksfv_row.connect("notify::active", self._on_any_changed)
        bottles_group.add(self.quicksfv_row)

        self.ram_limit_row = Adw.SwitchRow()
        self.ram_limit_row.set_title("2 GB Safe Unpacker Mode (CLS.ini &amp; Sync Guard)")
        self.ram_limit_row.set_subtitle(
            "Automatically patches extracted CLS.ini/arc.ini and disables Wine fsync/SHM during unpacking so srep/xtool never crash or freeze"
        )
        self.ram_limit_row.set_active(settings.limit_installer_ram)
        self.ram_limit_row.connect("notify::active", self._on_any_changed)
        bottles_group.add(self.ram_limit_row)

        self.deps_row = Adw.EntryRow()
        self.deps_row.set_title("Extra Runtimes (only vcredist2022 is supported)")
        self.deps_row.set_text(", ".join(settings.baseline_dependencies))
        self.deps_row.connect("changed", self._on_any_changed)
        bottles_group.add(self.deps_row)

        # --------------------------------------------------------------
        # Group 3: Steam Integration & Controller Back Paddles
        # --------------------------------------------------------------
        steam_group = Adw.PreferencesGroup()
        steam_group.set_title("Steam Shortcuts &amp; Steam Controller Setup")
        steam_group.set_description(
            "Configures shortcuts.vdf, keep-alive process tracking for Steam Input, and L4/L5/R4/R5 back paddles."
        )
        page.add(steam_group)

        self.steam_dir_row = Adw.EntryRow()
        self.steam_dir_row.set_title("Steam Directory (leave blank for auto)")
        self.steam_dir_row.set_text(settings.steam_dir)
        self.steam_dir_row.connect("changed", self._on_any_changed)
        steam_group.add(self.steam_dir_row)

        acc_labels = ["Auto-Detect Most Recent Account"] + [
            acc.display_label for acc in self._steam_accounts
        ]
        self.account_row = Adw.ComboRow()
        self.account_row.set_title("Steam Account")
        self.account_row.set_model(Gtk.StringList.new(acc_labels))
        selected_acc_idx = 0
        if settings.steam_user_id:
            for idx, acc in enumerate(self._steam_accounts, start=1):
                if acc.user_id == settings.steam_user_id:
                    selected_acc_idx = idx
                    break
        self.account_row.set_selected(selected_acc_idx)
        self.account_row.connect("notify::selected", self._on_any_changed)
        steam_group.add(self.account_row)

        policy_model = Gtk.StringList.new([label for _, label in LAUNCH_POLICY_OPTIONS])
        self.policy_row = Adw.ComboRow()
        self.policy_row.set_title("Default Steam Launch and Tracking Method")
        self.policy_row.set_subtitle(
            "Automatically keeps Steam tracking alive and restarts stale wineserver so Steam Controller paddles work"
        )
        self.policy_row.set_model(policy_model)
        pol_idx = next(
            (i for i, (k, _) in enumerate(LAUNCH_POLICY_OPTIONS) if k == settings.launch_policy),
            0,
        )
        self.policy_row.set_selected(pol_idx)
        self.policy_row.connect("notify::selected", self._on_any_changed)
        steam_group.add(self.policy_row)

        self.controller_row = Adw.SwitchRow()
        self.controller_row.set_title("Auto-Assign L4/L5/R4/R5 Back Paddle Layout")
        self.controller_row.set_subtitle(
            "Maps L4→A, L5→X, R4→B, R5→Y in controller_base/templates/ and assigns to shortcut"
        )
        self.controller_row.set_active(settings.apply_controller_layout)
        self.controller_row.connect("notify::active", self._on_any_changed)
        steam_group.add(self.controller_row)

        self.auto_restart_steam_row = Adw.SwitchRow()
        self.auto_restart_steam_row.set_title("Auto-Close &amp; Relaunch Steam on Shortcut Edits")
        self.auto_restart_steam_row.set_subtitle(
            "Gracefully closes Steam before editing shortcuts.vdf/localconfig.vdf, then relaunches Steam so changes apply immediately"
        )
        self.auto_restart_steam_row.set_active(settings.auto_restart_steam)
        self.auto_restart_steam_row.connect("notify::active", self._on_any_changed)
        steam_group.add(self.auto_restart_steam_row)

        # --------------------------------------------------------------
        # Group 4: Catalog Downloads & SOCKS5 Proxy
        # --------------------------------------------------------------
        catalog_group = Adw.PreferencesGroup()
        catalog_group.set_title("Catalog &amp; Downloads")
        catalog_group.set_description(
            "Where Discover finds torrents, and where downloads are saved."
        )
        page.add(catalog_group)

        self.sources_group = Adw.PreferencesGroup()
        self.sources_group.set_title("Catalog Sources")
        self.sources_group.set_description(
            "JSON catalog URLs synced from the Discover tab."
        )
        page.add(self.sources_group)
        self._source_rows: list[Adw.ActionRow] = []
        self._rebuild_source_rows()

        self.add_source_row = Adw.EntryRow()
        self.add_source_row.set_title("Add Catalog Source URL")
        self.add_source_row.set_show_apply_button(True)
        self.add_source_row.connect("apply", self._on_add_source)
        self.add_source_row.connect("entry-activated", self._on_add_source)
        catalog_group.add(self.add_source_row)

        self.downloads_dir_row = Adw.EntryRow()
        self.downloads_dir_row.set_title("Downloads Folder")
        self.downloads_dir_row.set_text(settings.downloads_dir)
        self.downloads_dir_row.connect("changed", self._on_any_changed)
        browse_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.add_css_class("flat")
        browse_btn.set_tooltip_text("Choose a downloads folder")
        browse_btn.connect("clicked", self._on_browse_downloads_dir)
        self.downloads_dir_row.add_suffix(browse_btn)
        catalog_group.add(self.downloads_dir_row)

        proxy_group = Adw.PreferencesGroup()
        proxy_group.set_title("SOCKS5 Proxy")
        proxy_group.set_description(
            "Routes all torrent traffic (peers, trackers, and lookups) through a SOCKS5 proxy, e.g. a local VPN client. "
            "Only applies to downloads started after changing these settings."
        )
        page.add(proxy_group)

        self.proxy_enabled_row = Adw.SwitchRow()
        self.proxy_enabled_row.set_title("Enable SOCKS5 Proxy")
        self.proxy_enabled_row.set_active(settings.proxy_enabled)
        self.proxy_enabled_row.connect("notify::active", self._on_any_changed)
        proxy_group.add(self.proxy_enabled_row)

        self.proxy_host_row = Adw.EntryRow()
        self.proxy_host_row.set_title("Proxy Host")
        self.proxy_host_row.set_text(settings.proxy_host)
        self.proxy_host_row.connect("changed", self._on_any_changed)
        proxy_group.add(self.proxy_host_row)

        self.proxy_port_row = Adw.EntryRow()
        self.proxy_port_row.set_title("Proxy Port")
        self.proxy_port_row.set_input_purpose(Gtk.InputPurpose.NUMBER)
        self.proxy_port_row.set_text(str(settings.proxy_port))
        self.proxy_port_row.connect("changed", self._on_any_changed)
        proxy_group.add(self.proxy_port_row)

        self.proxy_username_row = Adw.EntryRow()
        self.proxy_username_row.set_title("Proxy Username (optional)")
        self.proxy_username_row.set_text(settings.proxy_username)
        self.proxy_username_row.connect("changed", self._on_any_changed)
        proxy_group.add(self.proxy_username_row)

        self.proxy_password_row = Adw.PasswordEntryRow()
        self.proxy_password_row.set_title("Proxy Password (optional)")
        self.proxy_password_row.set_text(settings.proxy_password)
        self.proxy_password_row.connect("changed", self._on_any_changed)
        proxy_group.add(self.proxy_password_row)

    def _rebuild_source_rows(self) -> None:
        for row in self._source_rows:
            self.sources_group.remove(row)
        self._source_rows.clear()
        for url in self.config.settings.catalog_sources:
            row = Adw.ActionRow(title=GLib.markup_escape_text(url))
            remove_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            remove_btn.set_valign(Gtk.Align.CENTER)
            remove_btn.add_css_class("flat")
            remove_btn.set_tooltip_text("Remove this catalog source")
            remove_btn.connect("clicked", self._on_remove_source, url)
            row.add_suffix(remove_btn)
            self.sources_group.add(row)
            self._source_rows.append(row)

    def _on_add_source(self, entry_row: Adw.EntryRow) -> None:
        url = entry_row.get_text().strip()
        if not url:
            return
        if url not in self.config.settings.catalog_sources:
            self.config.settings.catalog_sources.append(url)
            self._rebuild_source_rows()
            self._persist()
        entry_row.set_text("")

    def _on_remove_source(self, _button: Gtk.Button, url: str) -> None:
        sources = self.config.settings.catalog_sources
        if url in sources:
            sources.remove(url)
            self._rebuild_source_rows()
            self._persist()

    def _on_browse_downloads_dir(self, _button: Gtk.Button) -> None:
        dialog = Gtk.FileDialog.new()
        dialog.set_title("Choose Downloads Folder")
        dialog.set_initial_folder(Gio.File.new_for_path(self.downloads_dir_row.get_text()))
        dialog.select_folder(self.get_root(), None, self._on_downloads_dir_chosen)

    def _on_downloads_dir_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return  # dialog cancelled
        if folder is not None:
            self.downloads_dir_row.set_text(folder.get_path())
            self._on_any_changed()

    def _persist(self) -> None:
        self.config.save_settings(self.config.settings)
        if self.on_saved:
            self.on_saved()

    def _describe_detected_bottles(self) -> str:
        mgr = BottlesManager(preferred_backend=self.config.settings.bottles_backend)
        backend = mgr.get_backend()
        return f"Active backend: {backend.display_label} • Prefix root: {backend.bottles_root}"

    def _on_any_changed(self, *_args: object) -> None:
        s = self.config.settings
        s.steamgriddb_api_key = self.api_key_row.get_text().strip()
        s.bottles_backend = BACKEND_OPTIONS[self.backend_row.get_selected()][0]
        s.virtual_desktop_res = VDESKTOP_RESOLUTIONS[self.res_row.get_selected()]
        s.block_quicksfv_headless = self.quicksfv_row.get_active()
        s.limit_installer_ram = self.ram_limit_row.get_active()

        deps_raw = self.deps_row.get_text()
        parsed_deps = [d.strip() for d in deps_raw.split(",") if d.strip()]
        if parsed_deps:
            s.baseline_dependencies = parsed_deps

        s.steam_dir = self.steam_dir_row.get_text().strip()
        acc_idx = self.account_row.get_selected()
        if acc_idx == 0 or acc_idx - 1 >= len(self._steam_accounts):
            s.steam_user_id = ""
        else:
            s.steam_user_id = self._steam_accounts[acc_idx - 1].user_id

        s.launch_policy = LAUNCH_POLICY_OPTIONS[self.policy_row.get_selected()][0]
        s.apply_controller_layout = self.controller_row.get_active()
        s.auto_restart_steam = self.auto_restart_steam_row.get_active()

        s.downloads_dir = self.downloads_dir_row.get_text().strip() or s.downloads_dir
        s.proxy_enabled = self.proxy_enabled_row.get_active()
        s.proxy_host = self.proxy_host_row.get_text().strip()
        port_raw = self.proxy_port_row.get_text().strip()
        try:
            s.proxy_port = int(port_raw)
        except ValueError:
            pass
        s.proxy_username = self.proxy_username_row.get_text().strip()
        s.proxy_password = self.proxy_password_row.get_text()

        self.config.save_settings(s)
        if self.on_saved:
            self.on_saved()

    def _on_verify_api_key(self, btn: Gtk.Button) -> None:
        key = self.api_key_row.get_text().strip()
        if not key:
            self.add_toast(plain_toast("Enter a SteamGridDB API key first."))
            return
        btn.set_sensitive(False)

        def done(valid: bool | None, error: str) -> None:
            btn.set_sensitive(True)
            text = "SteamGridDB API key is valid!" if valid else error or "Unexpected response from SteamGridDB."
            self.add_toast(plain_toast(text))

        run_async(SteamGridDBClient(key).verify_api_key, done)
