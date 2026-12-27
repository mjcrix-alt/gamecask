"""Game Installation Wizard (`Adw.Dialog`) supporting Mode A (Headless / Silent)
and Mode B (Manual 1280x720 Virtual Desktop), real-time disk growth progress, and `.exe` override.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from core.installer import (
    RECOMMENDED_FREE_MEMORY_BYTES,
    InstallProgress,
    KIND_LABELS,
    estimate_install_bytes,
    find_installer,
    find_setup_program,
    installer_kind,
    format_byte_size,
    read_memory_status,
)
from core.limits import physical_cores
from core.models import (
    ExeCandidate,
    InstalledGame,
    InstallMode,
    InstallRequest,
    LaunchPolicy,
    clean_game_title,
    sanitize_bottle_name,
)
from core.pipeline import GamePipeline
from core.steam import SteamManager
from ui.background import ProgressDisplay, run_async
from ui.messages import plain_toast
from ui.settings_dialog import LAUNCH_POLICY_OPTIONS, option_index

# Installs that start by themselves must not get in the way of what the user is doing
AUTO_INSTALL_CORES = 2
AUTO_INSTALL_MEMORY_GB = 6

STAGE_TITLES: tuple[str, ...] = (
    "1. Creating Isolated Gaming Bottle",
    "2. Installing Baseline VC++ & DirectX Dependencies",
    "3. Running the Installer",
    "4. Configuring Steam, Keep-Alive Wrapper, Artwork & Paddles",
)


def resolve_repack_folder(folder: Path, depth: int = 3) -> Path:
    """`folder` if it has a setup program, or the only folder inside it (up to `depth` down) that does.

    A game with no installer is installed from the folder chosen, never from a folder inside it.
    """
    if find_setup_program(folder):
        return folder
    level = [folder]
    for _ in range(depth):
        try:
            level = [
                p for parent in level for p in parent.iterdir() if p.is_dir() and not p.name.startswith(".")
            ]
        except OSError:
            break
        matches = [p for p in level if find_setup_program(p)]
        if matches:
            return matches[0] if len(matches) == 1 else folder
    return folder


class InstallRepackDialog(Adw.Dialog):
    """Multi-step libadwaita installation dialog."""

    def __init__(
        self,
        parent: Gtk.Window,
        pipeline: GamePipeline,
        on_completed: Callable[[InstalledGame], None],
        initial_folder: Path | None = None,
        on_background_progress: Callable[[str, InstallProgress], None] | None = None,
        on_state_changed: Callable[[bool, str], None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_title("Install Game")
        self.set_content_width(660)
        self.set_content_height(640)
        self.set_can_close(True)

        self._parent_win = parent
        self.pipeline = pipeline
        self._estimated_bytes = 0
        self.on_completed = on_completed
        self.on_background_progress = on_background_progress
        self.on_state_changed = on_state_changed
        self.on_notice = on_notice

        self._repack_dir: Path | None = None
        self._setup_exe: Path | None = None
        self._running = False
        self._active_title = ""

        # Post-install state for instant `.exe` override
        self._installed_game: InstalledGame | None = None
        self._candidates: list[ExeCandidate] = []
        self._updating_exe_combo = False

        self._build_ui()
        if initial_folder and initial_folder.is_dir():
            self._apply_selected_folder(initial_folder)

    @property
    def is_running(self) -> bool:
        return self._running

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        self.header = Adw.HeaderBar()
        toolbar.add_top_bar(self.header)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.set_child(self.toast_overlay)

        self._build_config_page()
        self._build_progress_page()
        self._build_done_page()
        self.stack.set_visible_child_name("config")

    def _build_config_page(self) -> None:
        settings = self.pipeline.config.settings
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        clamp = Adw.Clamp(maximum_size=600)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(16)
        box.set_margin_bottom(20)
        box.set_margin_start(18)
        box.set_margin_end(18)
        clamp.set_child(box)
        scrolled.set_child(clamp)

        if shutil.which("xvfb-run") is None:
            xvfb_banner = Adw.Banner.new(
                "Tip: Install `xorg-x11-server-Xvfb` (`sudo dnf install xorg-x11-server-Xvfb`) for full virtual X11 display isolation in Mode A."
            )
            xvfb_banner.set_revealed(True)
            box.append(xvfb_banner)

        # 1. Installer Folder Selection
        folder_group = Adw.PreferencesGroup()
        folder_group.set_title("Installer &amp; Isolated Bottle")
        folder_group.set_description(
            "Select the folder containing the game's setup.exe. A dedicated Gaming Bottle will be created so prefixes never conflict."
        )
        box.append(folder_group)

        self.folder_row = Adw.ActionRow()
        self.folder_row.set_title("Installer Folder")
        self.folder_row.set_subtitle("No folder selected")
        pick_btn = Gtk.Button(label="Choose Folder…")
        pick_btn.set_valign(Gtk.Align.CENTER)
        pick_btn.add_css_class("accent")
        pick_btn.connect("clicked", self._on_pick_folder)
        self.folder_row.add_suffix(pick_btn)
        folder_group.add(self.folder_row)

        self.title_row = Adw.EntryRow()
        self.title_row.set_title("Cleaned Game Title")
        self.title_row.connect("changed", self._on_title_edited)
        folder_group.add(self.title_row)

        self.bottle_row = Adw.EntryRow()
        self.bottle_row.set_title("Isolated Gaming Bottle Name")
        folder_group.add(self.bottle_row)

        self._drives = self.pipeline.list_drives()
        self.drive_row = Adw.ComboRow()
        self.drive_row.set_title("Install To")
        self.drive_row.set_model(
            Gtk.StringList.new(
                [f"{d.label} ({format_byte_size(d.free_bytes)} free)" for d in self._drives]
            )
        )
        self.drive_row.connect("notify::selected", self._update_space_hint)
        folder_group.add(self.drive_row)

        # 2. Two Installation Modes (Mode A vs Mode B)
        mode_group = Adw.PreferencesGroup()
        mode_group.set_title("Installation Mode")
        box.append(mode_group)

        self.mode_a_check = Gtk.CheckButton()
        self.mode_b_check = Gtk.CheckButton(group=self.mode_a_check)
        if settings.default_install_mode == InstallMode.MANUAL_VDESKTOP.value:
            self.mode_b_check.set_active(True)
        else:
            self.mode_a_check.set_active(True)

        mode_a_row = Adw.ActionRow()
        mode_a_row.set_title("Mode A: Headless / Silent Install (Recommended)")
        mode_a_row.set_subtitle(
            "Hides installer GUI via xvfb-run, mutes installer music, skips bundled VC++/DirectX redists, and unpacks silently to C:\\Games\\&lt;GameName&gt;"
        )
        mode_a_row.add_prefix(self.mode_a_check)
        mode_a_row.set_activatable_widget(self.mode_a_check)
        mode_group.add(mode_a_row)

        mode_b_row = Adw.ActionRow()
        mode_b_row.set_title(
            f"Mode B: Manual Install (Virtual Desktop {settings.virtual_desktop_res})"
        )
        mode_b_row.set_subtitle(
            "Opens setup.exe inside a contained Wine virtual desktop window to pick optional language/bonus packs, then auto-disables virtual desktop on exit"
        )
        mode_b_row.add_prefix(self.mode_b_check)
        mode_b_row.set_activatable_widget(self.mode_b_check)
        mode_group.add(mode_b_row)

        self.ram_limit_switch = Adw.SwitchRow()
        self.ram_limit_switch.set_title("Enable 2 GB RAM &amp; Thread Limiter")
        self.ram_limit_switch.set_subtitle(
            "Automatically patches CLS.ini/arc.ini &amp; uses safe Wine sync during unpack so srep/xtool never freeze at 5%"
        )
        self.ram_limit_switch.set_active(settings.limit_installer_ram)
        mode_group.add(self.ram_limit_switch)

        cores = len(physical_cores())
        memory_gb = max(4, round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3))
        self.limit_row = Adw.ExpanderRow(
            title="Keep PC Responsive",
            subtitle="Limits what the installer can use, so you can keep doing other things. Installing takes longer.",
            show_enable_switch=True,
            enable_expansion=settings.limit_pc_usage,
            expanded=settings.limit_pc_usage,
        )
        self.cores_row = Adw.SpinRow.new_with_range(1, cores, 1)
        self.cores_row.set_title("Processor Cores")
        self.cores_row.set_subtitle(f"This PC has {cores}")
        self.cores_row.set_value(min(settings.max_cores, cores))
        self.memory_row = Adw.SpinRow.new_with_range(3, memory_gb, 1)
        self.memory_row.set_title("Memory (GB)")
        self.memory_row.set_subtitle(f"This PC has {memory_gb}. Anything above the limit goes to swap, which is slower")
        self.memory_row.set_value(min(settings.max_memory_gb, memory_gb))
        self.limit_row.add_row(self.cores_row)
        self.limit_row.add_row(self.memory_row)
        mode_group.add(self.limit_row)

        self.delete_repack_row = Adw.SwitchRow(
            title="Delete Installer After Installing",
            subtitle="Frees the space the downloaded installer uses. It is kept if the install fails.",
            active=settings.delete_repack_after_install,
        )
        mode_group.add(self.delete_repack_row)

        # 3. Steam, Keep-Alive Wrapper, Artwork & Back Paddles
        steam_group = Adw.PreferencesGroup()
        steam_group.set_title("Steam &amp; Controller Automation")
        box.append(steam_group)

        self.policy_row = Adw.ComboRow()
        self.policy_row.set_title("Steam Process Tracking and Launch Method")
        self.policy_row.set_subtitle(
            "Auto-applies keep-alive + fresh wineserver script for Unreal Shipping / launcher games so Steam Controller stays active"
        )
        self.policy_row.set_model(
            Gtk.StringList.new([lbl for _, lbl in LAUNCH_POLICY_OPTIONS])
        )
        self.policy_row.set_selected(option_index(LAUNCH_POLICY_OPTIONS, settings.launch_policy))
        steam_group.add(self.policy_row)

        self.paddles_row = Adw.SwitchRow()
        self.paddles_row.set_title("Configure L4/L5/R4/R5 Back Paddle Layout")
        self.paddles_row.set_subtitle("Pre-maps L4→A, L5→X, R4→B, R5→Y and links to Non-Steam AppID")
        self.paddles_row.set_active(settings.apply_controller_layout)
        steam_group.add(self.paddles_row)

        has_key = bool(settings.steamgriddb_api_key.strip())
        self.artwork_row = Adw.SwitchRow()
        self.artwork_row.set_title("Download SteamGridDB Artwork")
        self.artwork_row.set_subtitle(
            "Downloads cover, horizontal grid, hero, and logo"
            if has_key
            else "Configure a SteamGridDB API key in Preferences to enable automatic artwork"
        )
        self.artwork_row.set_active(has_key)
        steam_group.add(self.artwork_row)

        # Start Installation button
        self.start_btn = Gtk.Button(label="Start Installation")
        self.start_btn.add_css_class("gc-primary")
        self.start_btn.set_halign(Gtk.Align.CENTER)
        self.start_btn.set_margin_top(6)
        self.start_btn.set_sensitive(False)
        self.start_btn.connect("clicked", self._on_start_install)
        box.append(self.start_btn)

        self.stack.add_named(scrolled, "config")

    def _build_progress_page(self) -> None:
        clamp = Adw.Clamp(maximum_size=560)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_valign(Gtk.Align.CENTER)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)
        clamp.set_child(box)

        eyebrow = Gtk.Label(label="INSTALLING IN THE BACKGROUND", xalign=0, css_classes=["gc-eyebrow", "gc-rise"])
        box.append(eyebrow)
        self.progress_heading = Gtk.Label(label="Preparing Installation…", xalign=0)
        self.progress_heading.add_css_class("gc-title-l")
        self.progress_heading.add_css_class("gc-rise")
        self.progress_heading.set_wrap(True)
        box.append(self.progress_heading)

        overall_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        overall_lbl = Gtk.Label(label="Overall Progress")
        overall_lbl.set_halign(Gtk.Align.START)
        overall_lbl.add_css_class("caption")
        overall_lbl.add_css_class("dim-label")
        overall_box.append(overall_lbl)

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(True)
        overall_box.append(self.progress_bar)
        box.append(overall_box)

        step_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.step_progress_label = Gtk.Label(label="Current Step")
        self.step_progress_label.set_halign(Gtk.Align.START)
        self.step_progress_label.add_css_class("caption")
        self.step_progress_label.add_css_class("dim-label")
        step_box.append(self.step_progress_label)

        self.step_progress_bar = Gtk.ProgressBar()
        self.step_progress_bar.set_show_text(True)
        step_box.append(self.step_progress_bar)
        self._overall_progress = ProgressDisplay(self.progress_bar)
        self._step_progress = ProgressDisplay(self.step_progress_bar)
        box.append(step_box)

        self.disk_growth_label = Gtk.Label(label="0 B unpacked")
        self.disk_growth_label.add_css_class("disk-metric-label")
        self.disk_growth_label.set_wrap(True)
        box.append(self.disk_growth_label)

        # 4-stage checklist card
        stages_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        stages_card.add_css_class("gc-stage-card")
        stages_card.add_css_class("gc-rise")
        stages_card.add_css_class("gc-d3")
        stages_card.set_margin_top(6)
        self._stage_rows: list[tuple[Gtk.Image, Gtk.Label]] = []
        for idx, st_title in enumerate(STAGE_TITLES):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.set_margin_top(8 if idx == 0 else 2)
            row.set_margin_bottom(8 if idx == len(STAGE_TITLES) - 1 else 2)
            row.set_margin_start(14)
            row.set_margin_end(14)
            ic = Gtk.Image.new_from_icon_name("radio-symbolic")
            lbl = Gtk.Label(label=st_title)
            lbl.set_halign(Gtk.Align.START)
            row.append(ic)
            row.append(lbl)
            stages_card.append(row)
            self._stage_rows.append((ic, lbl))
        box.append(stages_card)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_box.set_halign(Gtk.Align.CENTER)

        hide_btn = Gtk.Button(label="Run in Background")
        hide_btn.add_css_class("gc-ghost")
        hide_btn.set_tooltip_text("Close this dialog and continue installing in the background")
        hide_btn.connect("clicked", lambda *_: self.close())
        btn_box.append(hide_btn)

        self.speed_btn = Gtk.Button(label="Speed Up", visible=False)
        self.speed_btn.add_css_class("gc-ghost")
        self.speed_btn.set_tooltip_text("Let this install use all processor cores and memory")
        self.speed_btn.connect("clicked", self._on_speed_up)
        btn_box.append(self.speed_btn)

        self.cancel_btn = Gtk.Button(label="Cancel Installation")
        self.cancel_btn.add_css_class("gc-danger")
        self.cancel_btn.connect("clicked", self._on_cancel_clicked)
        btn_box.append(self.cancel_btn)

        box.append(btn_box)

        self.stack.add_named(clamp, "progress")

    def _build_done_page(self) -> None:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        clamp = Adw.Clamp(maximum_size=580)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(20)
        box.set_margin_bottom(24)
        box.set_margin_start(20)
        box.set_margin_end(20)
        clamp.set_child(box)
        scrolled.set_child(clamp)

        icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
        icon.set_pixel_size(56)
        icon.add_css_class("success")
        box.append(icon)

        self.done_title = Gtk.Label(label="Game Installed & Added to Steam!")
        self.done_title.add_css_class("title-2")
        self.done_title.set_wrap(True)
        box.append(self.done_title)

        self.done_summary = Gtk.Label(label="")
        self.done_summary.set_wrap(True)
        self.done_summary.set_justify(Gtk.Justification.CENTER)
        self.done_summary.add_css_class("dim-label")
        box.append(self.done_summary)

        # Inline Executable Override Group
        override_group = Adw.PreferencesGroup()
        override_group.set_title("Detected Primary Executable (Override if Needed)")
        override_group.set_description(
            "Changing the executable automatically updates the Steam shortcut, keep-alive wrapper, and AppID artwork mapping."
        )
        box.append(override_group)

        self.done_exe_combo = Adw.ComboRow()
        self.done_exe_combo.set_title("Game Executable")
        self.done_exe_combo.connect("notify::selected", self._on_done_exe_override_changed)
        override_group.add(self.done_exe_combo)

        browse_exe_row = Adw.ActionRow()
        browse_exe_row.set_title("Pick Another .exe Inside Prefix")
        browse_btn = Gtk.Button(label="Browse .exe…")
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.connect("clicked", self._on_done_browse_exe)
        browse_exe_row.add_suffix(browse_btn)
        override_group.add(browse_exe_row)
        self._done_browse_row = browse_exe_row

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_row.set_halign(Gtk.Align.CENTER)
        btn_row.set_margin_top(8)

        launch_btn = Gtk.Button(label="Launch via Steam")
        launch_btn.add_css_class("gc-primary")
        launch_btn.connect("clicked", self._on_launch_now)
        btn_row.append(launch_btn)

        close_btn = Gtk.Button(label="Done")
        close_btn.add_css_class("gc-ghost")
        close_btn.connect("clicked", lambda *_: self.close())
        btn_row.append(close_btn)

        box.append(btn_row)
        self.stack.add_named(scrolled, "done")

    # ------------------------------------------------------------------
    # Event Handlers
    # ------------------------------------------------------------------

    def _on_pick_folder(self, *_args: object) -> None:
        dlg = Gtk.FileDialog()
        dlg.set_title("Select the Game's Installer or Game Folder")

        def _chosen(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.select_folder_finish(res)
                if gfile and gfile.get_path():
                    self._apply_selected_folder(Path(gfile.get_path()))
            except GLib.Error:
                pass

        dlg.select_folder(self._parent_win, None, _chosen)

    def _apply_selected_folder(self, folder: Path) -> None:
        folder = resolve_repack_folder(folder)
        setup = find_installer(folder)
        if not setup:
            self.toast_overlay.add_toast(
                plain_toast(
                    f"Nothing to install in '{folder.name}'. Pick the folder with the game's setup.exe, "
                    ".msi or .zip, or the game's own files."
                )
            )
            self._repack_dir = None
            self._setup_exe = None
            self.start_btn.set_sensitive(False)
            return

        self._repack_dir = folder
        self._setup_exe = setup
        kind = installer_kind(setup)
        self.folder_row.set_subtitle(GLib.markup_escape_text(f"{folder}\n{KIND_LABELS.get(kind, KIND_LABELS[''])}"))

        cleaned = clean_game_title(folder.name)
        self.title_row.set_text(cleaned)
        self.bottle_row.set_text(sanitize_bottle_name(cleaned))
        self._estimated_bytes = estimate_install_bytes(setup)
        self._update_space_hint()
        self.start_btn.set_sensitive(True)

    def _update_space_hint(self, *_args: object) -> None:
        if not self._estimated_bytes:
            return
        drive = self._drives[self.drive_row.get_selected()]
        hint = f"Needs very roughly {format_byte_size(self._estimated_bytes)}"
        if drive.free_bytes < self._estimated_bytes:
            hint += ", so this drive may not have enough space"
        self.drive_row.set_subtitle(hint)

    def _on_title_edited(self, entry: Adw.EntryRow) -> None:
        txt = entry.get_text().strip()
        if txt:
            self.bottle_row.set_text(sanitize_bottle_name(txt))

    def _stop_progress(self) -> None:
        self._overall_progress.stop()
        self._step_progress.stop()

    def _update_stage_indicators(self, active_stage: int) -> None:
        # active_stage is 1..4
        for idx, (ic, lbl) in enumerate(self._stage_rows, start=1):
            lbl.remove_css_class("stage-active")
            lbl.remove_css_class("stage-done")
            lbl.remove_css_class("stage-pending")
            if idx < active_stage:
                ic.set_from_icon_name("object-select-symbolic")
                lbl.add_css_class("stage-done")
            elif idx == active_stage:
                ic.set_from_icon_name("media-playback-start-symbolic")
                lbl.add_css_class("stage-active")
            else:
                ic.set_from_icon_name("radio-symbolic")
                lbl.add_css_class("stage-pending")

    def _on_progress_from_worker(self, prog: InstallProgress) -> None:
        def _apply() -> bool:
            self.progress_heading.set_label(prog.stage_title)
            self.step_progress_label.set_label(
                f"Current Step ({prog.stage_index}/{prog.total_stages}): {prog.stage_title}"
            )
            self.disk_growth_label.set_label(prog.detail)
            self._update_stage_indicators(prog.stage_index)
            self._overall_progress.show(prog.fraction)
            self._step_progress.show(prog.step_fraction)
            if self.on_background_progress:
                self.on_background_progress(self._active_title, prog)
            return False

        GLib.idle_add(_apply)

    def _on_start_install(self, *_args: object) -> None:
        if not self._repack_dir or not self._setup_exe or self._running:
            return

        # When the 2 GB Safe Unpacker Mode is enabled, CLS.ini is capped to <=1 GiB buffers,
        # so only warn when available RAM is critically low (< 2 GiB); otherwise warn below 4 GiB.
        warn_threshold = (
            2 * 1024**3
            if self.ram_limit_switch.get_active()
            else RECOMMENDED_FREE_MEMORY_BYTES
        )
        mem_avail, swap_used = read_memory_status()
        if 0 < mem_avail < warn_threshold:
            alert = Adw.AlertDialog.new(
                "Low Free Memory",
                f"Only {format_byte_size(mem_avail)} of RAM is free "
                f"({format_byte_size(swap_used)} of swap already in use).\n\n"
                "Compressed installers unpack large archives in RAM. With this little free memory "
                "the extraction can slow to a crawl or appear frozen.\n\n"
                "Close browsers and other heavy apps before installing for best results.",
            )
            alert.add_response("cancel", "Go Back")
            alert.add_response("continue", "Install Anyway")
            alert.set_response_appearance("continue", Adw.ResponseAppearance.DESTRUCTIVE)
            alert.set_default_response("cancel")
            alert.set_close_response("cancel")

            def _on_resp(_dlg: Adw.AlertDialog, response: str) -> None:
                if response == "continue":
                    self._begin_install()

            alert.connect("response", _on_resp)
            alert.present(self)
            return

        self._begin_install()

    def start_automatically(self) -> bool:
        """Install the chosen game hidden and with limits, without asking anything."""
        self.mode_a_check.set_active(True)
        self.limit_row.set_enable_expansion(True)
        self.cores_row.set_value(AUTO_INSTALL_CORES)
        self.memory_row.set_value(AUTO_INSTALL_MEMORY_GB)
        self._begin_install(remember_limits=False)
        return self._running

    def _on_speed_up(self, button: Gtk.Button) -> None:
        button.set_sensitive(False)
        button.set_label("Running at Full Speed")
        run_async(self.pipeline.speed_up_active_install, lambda _result, _error: None)

    def _begin_install(self, *, remember_limits: bool = True) -> None:
        if not self._repack_dir or not self._setup_exe or self._running:
            return
        if self.pipeline.is_installing:
            self.toast_overlay.add_toast(plain_toast("Wait for the other install to finish first."))
            return

        title = self.title_row.get_text().strip() or clean_game_title(self._repack_dir.name)
        bottle_name = sanitize_bottle_name(self.bottle_row.get_text().strip() or title)
        mode = InstallMode.HEADLESS if self.mode_a_check.get_active() else InstallMode.MANUAL_VDESKTOP
        policy = LaunchPolicy(LAUNCH_POLICY_OPTIONS[self.policy_row.get_selected()][0])

        limited = self.limit_row.get_enable_expansion()
        max_cores = int(self.cores_row.get_value())
        max_memory_gb = int(self.memory_row.get_value())
        if remember_limits:
            settings = self.pipeline.config.settings
            settings.limit_pc_usage = limited
            settings.max_cores = max_cores
            settings.max_memory_gb = max_memory_gb
            self.pipeline.config.save_settings()

        req = InstallRequest(
            repack_dir=str(self._repack_dir),
            setup_exe=str(self._setup_exe),
            game_title=title,
            bottle_name=bottle_name,
            mode=mode,
            launch_policy=policy,
            download_artwork=self.artwork_row.get_active(),
            configure_controller=self.paddles_row.get_active(),
            limit_installer_ram=self.ram_limit_switch.get_active(),
            max_cores=max_cores if limited else 0,
            max_memory_gb=max_memory_gb if limited else 0,
            delete_repack=self.delete_repack_row.get_active(),
            drive_root=self._drives[self.drive_row.get_selected()].key,
        )

        self._running = True
        self._active_title = title
        self.speed_btn.set_visible(limited)
        self.speed_btn.set_sensitive(True)
        self.speed_btn.set_label("Speed Up")
        # Keep `can_close=True` so pressing `×` lets the user keep using the main app
        # while the game continues installing in the background.
        self.set_can_close(True)
        self.stack.set_visible_child_name("progress")
        self._update_stage_indicators(1)
        if self.on_state_changed:
            self.on_state_changed(True, "")

        def install() -> tuple[InstalledGame, list[ExeCandidate]]:
            bottle, bottle_path, install_dir, best_exe, candidates = self.pipeline.run_unpack_phase(
                req, on_progress=self._on_progress_from_worker
            )
            if best_exe is None:
                raise RuntimeError(
                    f"Installed into '{bottle_path / 'drive_c'}', but no game .exe was found automatically. "
                    "Check the install directory inside the Bottle."
                )
            game = self.pipeline.finalize_steam_integration(
                request=req,
                bottle_name=bottle,
                bottle_path=bottle_path,
                install_dir=install_dir,
                selected_exe=best_exe,
                candidates=candidates,
                on_progress=self._on_progress_from_worker,
            )
            if req.delete_repack:
                try:
                    self.pipeline.delete_repack(Path(req.repack_dir))
                except (OSError, RuntimeError) as exc:
                    if self.on_notice:
                        GLib.idle_add(self.on_notice, str(exc))
            return game, candidates

        run_async(
            install,
            lambda result, error: (
                self._on_install_succeeded(*result) if result else self._on_install_failed(error)
            ),
        )

    def _on_cancel_clicked(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)
        self.disk_growth_label.set_label("Cancelling installation and stopping wineserver…")
        self.pipeline.cancel_active_install()

    def _on_install_failed(self, error_msg: str) -> None:
        self._stop_progress()
        self._running = False
        self.set_can_close(True)
        self.cancel_btn.set_sensitive(True)
        self.stack.set_visible_child_name("config")
        self.toast_overlay.add_toast(plain_toast(error_msg))
        if self.on_state_changed:
            self.on_state_changed(False, error_msg)

    def _on_install_succeeded(
        self,
        installed: InstalledGame,
        candidates: list[ExeCandidate],
    ) -> None:
        self._stop_progress()
        self._running = False
        self.set_can_close(True)
        if self.on_state_changed:
            self.on_state_changed(False, "")
        self._installed_game = installed
        self._candidates = candidates

        self.done_title.set_label(f"'{installed.title}' Ready in Steam!")
        wrapper_line = (
            f"Steam Keep-Alive Wrapper: Enabled ({installed.wrapper_reason})"
            if installed.wrapper_applied
            else "Steam Launch: Direct target (no bootstrapper wrapper needed)"
        )
        paddles_line = (
            "Controller Layout: Gamepad + Back Paddles (L4→A, L5→X, R4→B, R5→Y) assigned"
            if installed.controller_template_path
            else "Controller Layout: Unchanged"
        )
        self.done_summary.set_label(
            f"Bottle: {installed.bottle_name} ({format_byte_size(installed.disk_usage_bytes)})\n"
            f"Steam AppID: {installed.appid_32} • GameID: {installed.appid_64}\n"
            f"{wrapper_line}\n{paddles_line}"
        )

        self._updating_exe_combo = True
        labels = [
            f"{c.rel_path} ({format_byte_size(c.size_bytes)})" for c in candidates
        ] or [installed.exe_path]
        self.done_exe_combo.set_model(Gtk.StringList.new(labels))
        sel_idx = next(
            (i for i, c in enumerate(candidates) if c.path == installed.exe_path),
            0,
        )
        self.done_exe_combo.set_selected(sel_idx)
        self._done_browse_row.set_subtitle(GLib.markup_escape_text(installed.exe_path))
        self._updating_exe_combo = False

        self.stack.set_visible_child_name("done")
        self.on_completed(installed)

    def _on_done_exe_override_changed(self, *_args: object) -> None:
        if self._updating_exe_combo or not self._installed_game:
            return
        idx = self.done_exe_combo.get_selected()
        if 0 <= idx < len(self._candidates):
            chosen = Path(self._candidates[idx].path)
            self._apply_exe_override(chosen)

    def _on_done_browse_exe(self, *_args: object) -> None:
        if not self._installed_game:
            return
        dlg = Gtk.FileDialog()
        dlg.set_title("Override Primary Game Executable (.exe)")
        start_dir = Path(self._installed_game.install_dir or self._installed_game.bottle_path)
        if start_dir.is_dir():
            dlg.set_initial_folder(Gio.File.new_for_path(str(start_dir)))

        def _picked(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.open_finish(res)
                if gfile and gfile.get_path():
                    self._apply_exe_override(Path(gfile.get_path()))
            except GLib.Error:
                pass

        dlg.open(self._parent_win, None, _picked)

    def _apply_exe_override(self, new_exe: Path) -> None:
        game = self._installed_game
        if not game or str(new_exe) == game.exe_path:
            return

        def done(updated: InstalledGame | None, error: str) -> None:
            if updated is None:
                self.toast_overlay.add_toast(plain_toast(f"Override failed: {error}"))
                return
            self._installed_game = updated
            self._done_browse_row.set_subtitle(GLib.markup_escape_text(updated.exe_path))
            self.toast_overlay.add_toast(plain_toast(f"Updated executable to '{new_exe.name}'."))
            self.on_completed(updated)

        run_async(lambda: self.pipeline.reconfigure_game(game, new_exe_path=new_exe), done)

    def _on_launch_now(self, *_args: object) -> None:
        if not self._installed_game:
            return
        try:
            SteamManager.launch_via_steam(self._installed_game.appid_64)
            self.close()
        except Exception as exc:
            self.toast_overlay.add_toast(plain_toast(str(exc)))
