"""Settings dialog (`Adw.PreferencesDialog`) for SteamGridDB, Bottles, Steam, and Controller config."""

from __future__ import annotations

import threading
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from core.bottles import BottlesError, BottlesManager
from core.config import ConfigManager
from core.models import LaunchPolicy
from core.steam import SteamManager
from core.steamgriddb import SteamGridDBClient, SteamGridDBError
from ui.messages import plain_toast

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
        detected_desc = self._describe_detected_bottles()
        bottles_group.set_description(detected_desc)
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
        self.policy_row.set_title("Default Steam Launch &amp; Tracking Method")
        self.policy_row.set_subtitle(
            "Automatically keeps Steam tracking alive &amp; restarts stale wineserver so Steam Controller paddles work"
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

    def _describe_detected_bottles(self) -> str:
        mgr = BottlesManager(preferred_backend=self.config.settings.bottles_backend)
        try:
            backend = mgr.get_backend()
            return f"Active backend: {backend.display_label} • Prefix root: {backend.bottles_root}"
        except BottlesError as exc:
            return str(exc)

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

        self.config.save_settings(s)
        if self.on_saved:
            self.on_saved()

    def _on_verify_api_key(self, btn: Gtk.Button) -> None:
        key = self.api_key_row.get_text().strip()
        if not key:
            self.add_toast(plain_toast("Enter a SteamGridDB API key first."))
            return
        btn.set_sensitive(False)

        def _worker() -> None:
            try:
                ok = SteamGridDBClient(key).verify_api_key()
                msg = "SteamGridDB API key is valid!" if ok else "Unexpected response from SteamGridDB."
            except SteamGridDBError as exc:
                msg = str(exc)
            except Exception as exc:
                msg = f"Connection failed: {exc}"

            def _done() -> bool:
                btn.set_sensitive(True)
                self.add_toast(plain_toast(msg))
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()
