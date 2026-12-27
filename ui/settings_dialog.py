"""Preferences page: every setting, as cards in two columns that scroll."""

from __future__ import annotations

import os
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk

from core.bottles import BottlesManager
from core.config import ConfigManager
from core.models import InstallMode, LaunchPolicy
from core.steam import SteamManager
from core.steamgriddb import SteamGridDBClient
from ui.background import run_async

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


def option_index(options: list[tuple[str, str]], key: str) -> int:
    """Position of `key` in a list of `(key, label)`, or the first option if it is not there."""
    return next((i for i, (k, _) in enumerate(options) if k == key), 0)


CARDS = {
    # The groups' own titles → (card title, icon, column)
    "Installing": ("Installing", "media-playback-start-symbolic", 0),
    "Bottles &amp; Installer Engine": ("Bottles", "drive-harddisk-symbolic", 0),
    "SteamGridDB Artwork Automation": ("Artwork", "image-x-generic-symbolic", 0),
    "Updates": ("Updates", "view-refresh-symbolic", 0),
    "Steam Shortcuts &amp; Steam Controller Setup": ("Steam & controller", "input-gaming-symbolic", 1),
    "Downloads": ("Downloads", "folder-download-symbolic", 1),
    "SOCKS5 Proxy": ("Proxy", "network-workgroup-symbolic", 1),
}


class _Cards:
    """Collects the settings groups in the order they are built, to lay them out as cards."""

    def __init__(self) -> None:
        self.groups: list[Adw.PreferencesGroup] = []

    def add(self, group: Adw.PreferencesGroup) -> None:
        self.groups.append(group)


class SettingsView(Gtk.Box):
    """Application preferences, as a page of the main window."""

    def __init__(
        self,
        config: ConfigManager,
        on_saved: Callable[[], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.config = config
        self.on_saved = on_saved
        self.on_toast = on_toast or (lambda _text: None)
        self._steam_accounts = SteamManager(
            configured_steam_dir=config.settings.steam_dir,
            configured_user_id=config.settings.steam_user_id,
        ).list_accounts()

        self._building = True
        self._build_ui()
        self._building = False

    def _build_ui(self) -> None:
        settings = self.config.settings
        page = _Cards()

        # --------------------------------------------------------------
        # Group 0: Installing (the defaults the install window starts with)
        # --------------------------------------------------------------
        install_group = Adw.PreferencesGroup(title="Installing")
        install_group.set_description("What the install window starts with. You can still change them for each game.")
        page.add(install_group)
        self.mode_row = Adw.ComboRow(title="Install Mode", subtitle="Manual shows the installer's own window",
                                     model=Gtk.StringList.new(["Hidden (silent)", "Manual"]))
        self.mode_row.set_selected(1 if settings.default_install_mode == InstallMode.MANUAL_VDESKTOP.value else 0)
        self.mode_row.connect("notify::selected", self._on_any_changed)
        install_group.add(self.mode_row)
        self.limit_row = Adw.SwitchRow(title="Keep PC Responsive", subtitle="Limit installers so you can keep playing",
                                       active=settings.limit_pc_usage)
        self.limit_row.connect("notify::active", self._on_any_changed)
        install_group.add(self.limit_row)
        cores = os.cpu_count() or 4
        self.cores_row = Adw.SpinRow.new_with_range(1, cores, 1)
        self.cores_row.set_title("Processor Cores")
        self.cores_row.set_subtitle("For installers, while limited")
        self.cores_row.set_value(min(settings.max_cores, cores))
        self.cores_row.connect("notify::value", self._on_any_changed)
        install_group.add(self.cores_row)
        memory = max(2, int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3))
        self.memory_row = Adw.SpinRow.new_with_range(2, memory, 1)
        self.memory_row.set_title("Memory (GB)")
        self.memory_row.set_subtitle("For installers, while limited")
        self.memory_row.set_value(min(settings.max_memory_gb, memory))
        self.memory_row.connect("notify::value", self._on_any_changed)
        install_group.add(self.memory_row)
        self.limit_row.bind_property("active", self.cores_row, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        self.limit_row.bind_property("active", self.memory_row, "sensitive", GObject.BindingFlags.SYNC_CREATE)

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
        # Group 2: Bottles & Game Installer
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
        self.backend_row.set_selected(option_index(BACKEND_OPTIONS, settings.bottles_backend))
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
        self.policy_row.set_selected(option_index(LAUNCH_POLICY_OPTIONS, settings.launch_policy))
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

        self.match_display_row = Adw.SwitchRow(
            title="Match Games to the Monitor",
            subtitle="Checks the monitor's resolution, refresh rate, scaling and HDR, at the end of each install "
            "and when GameCask starts, and sets games up to use them",
            active=settings.match_display,
        )
        self.match_display_row.connect("notify::active", self._on_any_changed)
        steam_group.add(self.match_display_row)

        self.auto_restart_steam_row = Adw.SwitchRow()
        self.auto_restart_steam_row.set_title("Auto-Close &amp; Relaunch Steam on Shortcut Edits")
        self.auto_restart_steam_row.set_subtitle(
            "Gracefully closes Steam before editing shortcuts.vdf/localconfig.vdf, then relaunches Steam so changes apply immediately"
        )
        self.auto_restart_steam_row.set_active(settings.auto_restart_steam)
        self.auto_restart_steam_row.connect("notify::active", self._on_any_changed)
        steam_group.add(self.auto_restart_steam_row)

        updates_group = Adw.PreferencesGroup(title="Updates")
        self.updates_row = Adw.SwitchRow(
            title="Check for Updates",
            subtitle="Looks for a new version of GameCask when it starts and every few hours, and offers to install it",
            active=settings.check_for_updates,
        )
        self.updates_row.connect("notify::active", self._on_any_changed)
        updates_group.add(self.updates_row)
        page.add(updates_group)

        # --------------------------------------------------------------
        # Group 4: Downloads & SOCKS5 Proxy
        # --------------------------------------------------------------
        downloads_group = Adw.PreferencesGroup()
        downloads_group.set_title("Downloads")
        downloads_group.set_description(
            "Where torrents you add are saved, and what happens when one finishes."
        )
        page.add(downloads_group)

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
        downloads_group.add(self.downloads_dir_row)

        self.auto_install_row = Adw.SwitchRow(
            title="Install Downloads Automatically",
            subtitle="Starts when a download finishes, hidden and limited to 2 cores and 6 GB of memory",
            active=settings.auto_install_downloads,
        )
        self.auto_install_row.connect("notify::active", self._on_any_changed)
        downloads_group.add(self.auto_install_row)

        self.delete_repack_row = Adw.SwitchRow(
            title="Delete Installers After Installing",
            subtitle="Frees the space an installer uses once its game is installed. It is kept if the install fails.",
            active=settings.delete_repack_after_install,
        )
        self.delete_repack_row.connect("notify::active", self._on_any_changed)
        downloads_group.add(self.delete_repack_row)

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

        self._lay_out(page.groups)

    def _lay_out(self, groups: list[Adw.PreferencesGroup]) -> None:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22, margin_top=8, margin_bottom=36,
                       margin_start=36, margin_end=36)
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, css_classes=["gc-rise"])
        header.append(Gtk.Label(label="Preferences", xalign=0, css_classes=["gc-title-l"]))
        header.append(Gtk.Label(label="Changes are saved as you make them.", xalign=0, css_classes=["gc-muted"]))
        page.append(header)
        columns = Gtk.Box(spacing=20, homogeneous=True, valign=Gtk.Align.START)
        column_boxes = [Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, valign=Gtk.Align.START) for _ in range(2)]
        for box in column_boxes:
            columns.append(box)
        for index, group in enumerate(groups):
            title, icon, column = CARDS.get(group.get_title(), (GLib.markup_escape_text(group.get_title()), "emblem-system-symbolic", 1))
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                           css_classes=["gc-card", "gc-rise", f"gc-d{min(index + 1, 10)}"])
            top = Gtk.Box(spacing=12)
            top.append(Gtk.Image(icon_name=icon, css_classes=["gc-badge"], valign=Gtk.Align.CENTER))
            top.append(Gtk.Label(label=title, xalign=0, css_classes=["heading"]))
            card.append(top)
            group.set_title("")
            card.append(group)
            column_boxes[column].append(card)
        page.append(columns)
        self.append(Gtk.ScrolledWindow(child=page, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True))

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
        if getattr(self, "_building", False):
            return
        s = self.config.settings
        s.default_install_mode = (InstallMode.MANUAL_VDESKTOP if self.mode_row.get_selected() == 1 else InstallMode.HEADLESS).value
        s.limit_pc_usage = self.limit_row.get_active()
        s.max_cores = int(self.cores_row.get_value())
        s.max_memory_gb = int(self.memory_row.get_value())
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
        s.match_display = self.match_display_row.get_active()
        s.auto_restart_steam = self.auto_restart_steam_row.get_active()
        s.check_for_updates = self.updates_row.get_active()

        s.downloads_dir = self.downloads_dir_row.get_text().strip() or s.downloads_dir
        s.auto_install_downloads = self.auto_install_row.get_active()
        s.delete_repack_after_install = self.delete_repack_row.get_active()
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
            self.on_toast("Enter a SteamGridDB API key first.")
            return
        btn.set_sensitive(False)

        def done(valid: bool | None, error: str) -> None:
            btn.set_sensitive(True)
            text = "SteamGridDB API key is valid!" if valid else error or "Unexpected response from SteamGridDB."
            self.on_toast(text)

        run_async(SteamGridDBClient(key).verify_api_key, done)
