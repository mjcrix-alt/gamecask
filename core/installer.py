"""Repack Installer Engine (Mode A: Headless/Silent & Mode B: Virtual Desktop)
and post-install game executable scanner.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from typing import Callable

from core.bottles import BottlesManager
from core.models import (
    ExeCandidate,
    InstallMode,
    InstallRequest,
    clean_game_title,
    sanitize_windows_dir_name,
)


class InstallerError(RuntimeError):
    """Raised when repack installation fails or is cancelled."""


@dataclass
class InstallProgress:
    """Snapshot of installation progress pushed to the GTK4 UI."""

    stage_index: int        # 1..4
    total_stages: int       # 4
    stage_title: str        # e.g., "Extracting Repack"
    detail: str             # Sub-status message
    fraction: float         # Overall 0.0..1.0 (or < 0 for pulse mode)
    step_fraction: float = -1.0  # Current stage 0.0..1.0 (or < 0 for pulse mode)
    installed_bytes: int = 0
    estimated_total_bytes: int = 0
    speed_bytes_per_sec: float = 0.0


# Patterns excluded from primary game executable detection
EXCLUDED_EXE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^unins\d*\.exe$", re.IGNORECASE),
    re.compile(r"uninstall", re.IGNORECASE),
    re.compile(r"unitycrashhandler", re.IGNORECASE),
    re.compile(r"crashpad_handler", re.IGNORECASE),
    re.compile(r"crashreport", re.IGNORECASE),
    re.compile(r"bugreport", re.IGNORECASE),
    re.compile(r"ue4prereqsetup", re.IGNORECASE),
    re.compile(r"ueprereqsetup", re.IGNORECASE),
    re.compile(r"^dxsetup\.exe$", re.IGNORECASE),
    re.compile(r"^dxwebsetup\.exe$", re.IGNORECASE),
    re.compile(r"vc_?redist", re.IGNORECASE),
    re.compile(r"vcredist", re.IGNORECASE),
    re.compile(r"dotnet", re.IGNORECASE),
    re.compile(r"^quicksfv\.exe$", re.IGNORECASE),
    re.compile(r"^7za?\.exe$", re.IGNORECASE),
    re.compile(r"^oalinst\.exe$", re.IGNORECASE),
    re.compile(r"^physx.*\.exe$", re.IGNORECASE),
    re.compile(r"^touchup\.exe$", re.IGNORECASE),
    re.compile(r"^cleanup\.exe$", re.IGNORECASE),
    re.compile(r"^activation.*\.exe$", re.IGNORECASE),
    re.compile(r"^benchmark.*\.exe$", re.IGNORECASE),
    re.compile(r"^modmanager.*\.exe$", re.IGNORECASE),
    re.compile(r"^language.*selector.*\.exe$", re.IGNORECASE),
    re.compile(r"^settings\.exe$", re.IGNORECASE),
    re.compile(r"^config(?:uration)?\.exe$", re.IGNORECASE),
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "_redist",
        "redist",
        "redistributables",
        "directx",
        "vcredist",
        "support",
        "__installer",
        "commonredist",
        "_commonredist",
        "md5",
        "extras",
        "bonus",
        "ost",
        "soundtrack",
        "artbook",
        "wallpapers",
        "prereq",
        "prerequisites",
        "crashreporter",
        "windows",
        "users",
        "program files (x86)",
    }
)


def format_byte_size(num_bytes: float | int) -> str:
    """Format byte count into human-readable GiB / MiB / KiB string."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit in ("GiB", "TiB"):
                return f"{val:.2f} {unit}"
            if unit == "MiB":
                return f"{val:.1f} {unit}"
            return f"{int(val)} {unit}"
        val /= 1024.0
    return f"{val:.2f} TiB"


# xtool/srep decompressors need several GB of free RAM for large archives.
LOW_MEMORY_BYTES = 2 * 1024**3
RECOMMENDED_FREE_MEMORY_BYTES = 4 * 1024**3


def read_memory_status() -> tuple[int, int]:
    """Return `(available_ram_bytes, swap_used_bytes)` from /proc/meminfo."""
    info: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    info[key] = int(parts[0]) * 1024
    except (OSError, ValueError):
        return 0, 0
    avail = info.get("MemAvailable", 0)
    swap_used = max(0, info.get("SwapTotal", 0) - info.get("SwapFree", 0))
    return avail, swap_used


def find_setup_exe(repack_dir: Path) -> Path | None:
    """Locate `setup.exe` (case-insensitive) inside `repack_dir`."""
    if not repack_dir.is_dir():
        return None
    for entry in sorted(repack_dir.iterdir()):
        if entry.is_file() and entry.name.lower() == "setup.exe":
            return entry
    return None


def find_finished_install_dirs(bottle_path: Path) -> list[Path]:
    """Folders where Inno Setup completed: it writes `unins*.dat` there as its last step."""
    drive_c = bottle_path / "drive_c"
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(drive_c):
        current = Path(dirpath)
        if any(re.fullmatch(r"unins\d+\.dat", f, re.IGNORECASE) for f in filenames):
            found.append(current)
            dirnames.clear()
        elif len(current.relative_to(drive_c).parts) >= 4:
            dirnames.clear()
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in ("windows", "users"))
    return found


def setup_finished(bottle_path: Path) -> bool:
    return bool(find_finished_install_dirs(bottle_path))


def estimate_unpacked_bytes(repack_dir: Path) -> int:
    """Estimate target unpacked size from `.bin` archives (~2.2x compressed repack size)."""
    compressed = BottlesManager.compute_directory_size(repack_dir)
    if compressed <= 0:
        return 0
    return int(compressed * 2.15)


def scan_game_executables(
    bottle_path: Path,
    preferred_game_dir: Path | None = None,
    game_title: str = "",
) -> tuple[Path | None, list[ExeCandidate]]:
    """Scan `drive_c/Games/<GameName>` (and fallback `drive_c` game folders) to identify
    the primary game `.exe`, filtering out uninstallers, crash handlers, and redists.
    """
    drive_c = bottle_path / "drive_c"
    search_roots: list[Path] = []
    if preferred_game_dir and preferred_game_dir.is_dir():
        search_roots.append(preferred_game_dir)

    games_root = drive_c / "Games"
    if games_root.is_dir():
        for child in sorted(games_root.iterdir()):
            if child.is_dir() and child not in search_roots:
                search_roots.append(child)

    # Fallback: check non-Windows top-level directories inside drive_c (e.g. Manual mode custom dir)
    if not search_roots and drive_c.is_dir():
        system_top = {"windows", "users", "programdata"}
        for child in sorted(drive_c.iterdir()):
            if child.is_dir() and child.name.lower() not in system_top:
                if child.name.lower() in ("program files", "program files (x86)"):
                    for sub in sorted(child.iterdir()):
                        if sub.is_dir() and sub.name.lower() not in {
                            "common files",
                            "internet explorer",
                            "windows media player",
                            "windows nt",
                        }:
                            search_roots.append(sub)
                else:
                    search_roots.append(child)

    cleaned_title = clean_game_title(game_title).lower() if game_title else ""
    title_tokens = [t for t in re.split(r"[^a-z0-9]+", cleaned_title) if len(t) >= 2]
    acronym = "".join(t[0] for t in re.split(r"[^a-z0-9]+", cleaned_title) if t)

    candidates: list[ExeCandidate] = []
    seen_paths: set[Path] = set()

    for root in search_roots:
        for dirpath, dirnames, filenames in os.walk(root):
            # Prune excluded redist / bonus / system subdirectories in-place
            dirnames[:] = [
                d
                for d in dirnames
                if d.lower() not in EXCLUDED_DIR_NAMES
                and not d.lower().startswith("_redist")
                and "prereq" not in d.lower()
            ]
            current_dir = Path(dirpath)
            for fname in filenames:
                if not fname.lower().endswith(".exe"):
                    continue
                if any(pat.search(fname) for pat in EXCLUDED_EXE_PATTERNS):
                    continue

                # Keep the path inside the Bottle: the Bottle may be a link to another drive
                full_path = current_dir / fname
                real_path = full_path.resolve()
                if real_path in seen_paths:
                    continue
                seen_paths.add(real_path)

                try:
                    size_bytes = full_path.stat().st_size
                except OSError:
                    continue

                rel_to_root = full_path.relative_to(root)
                depth = len(rel_to_root.parts) - 1
                stem_lower = full_path.stem.lower()
                notes: list[str] = []
                score = 0

                # 1. Binary size signal (large game binaries score high)
                mb = size_bytes / (1024 * 1024)
                if mb >= 50:
                    score += 55
                    notes.append(f"{mb:.0f} MiB binary")
                elif mb >= 15:
                    score += 40
                    notes.append(f"{mb:.0f} MiB binary")
                elif mb >= 2:
                    score += 22
                elif size_bytes < 150 * 1024:
                    score -= 10

                # 2. Unreal Engine Shipping binary vs Root stub
                rel_lower = str(rel_to_root).replace("\\", "/").lower()
                if "binaries/win64" in rel_lower and stem_lower.endswith("-shipping"):
                    score += 50
                    notes.append("Unreal Win64 Shipping")
                elif depth == 0:
                    score += 35
                    notes.append("Root executable")
                elif depth == 1 and current_dir.name.lower() in ("bin", "binaries", "win64", "x64", "game"):
                    score += 30
                    notes.append(f"{current_dir.name}/ executable")
                else:
                    score -= min(25, depth * 5)

                # 3. Title similarity
                matched_tokens = sum(1 for tok in title_tokens if tok in stem_lower)
                if title_tokens and matched_tokens > 0:
                    score += matched_tokens * 18
                    notes.append("Matches game title")
                elif len(acronym) >= 2 and stem_lower.startswith(acronym):
                    score += 15

                # 4. De-prioritize obvious secondary launchers if main exe exists
                if "launcher" in stem_lower:
                    score -= 12
                    notes.append("Launcher")
                if "server" in stem_lower or "editor" in stem_lower or "console" in stem_lower:
                    score -= 30

                try:
                    display_rel = str(full_path.relative_to(drive_c))
                except ValueError:
                    display_rel = str(rel_to_root)

                candidates.append(
                    ExeCandidate(
                        path=str(full_path),
                        rel_path=display_rel,
                        size_bytes=size_bytes,
                        score=score,
                        notes=", ".join(notes),
                    )
                )

    candidates.sort(key=lambda c: (c.score, c.size_bytes), reverse=True)
    best = Path(candidates[0].path) if candidates else None
    return best, candidates


def patch_cls_and_arc_ini(temp_dir: Path) -> list[Path]:
    """Apply the 2 GB RAM limiter & thread-cap settings to extracted `CLS.ini` / `arc.ini`
    files inside an Inno Setup `is-*.tmp` directory.

    Why this is critical for silent (`/VERYSILENT`) installs under Wine:
      - The "Limit installer to 2 GB of RAM" checkbox is a custom Pascal `TNewCheckBox`
        that `/VERYSILENT` always leaves unchecked.
      - Unchecked `CLS.ini` uses `Memory=60%-2048m` (~6.5 GiB on 14-16 GiB PCs) and
        `MaxMemoryUsage=75%-10m` (~10.5 GiB). Inside 32-bit `setup.tmp`, `unarc.dll` / `CLS-*.dll`
        fails 32-bit contiguous `VirtualAlloc` (`ENOMEM`) and `CLS-srep_x64.exe` crashes mid-stream
        (around ~1.87 GiB / 5%), leaving `cls-magic2_x64.exe` and `xtool.exe` hung on broken pipes.
      - Rewriting `CLS.ini` and `arc.ini` right as `setup.tmp` extracts them into `Temp/is-*.tmp/`
        keeps every subcompressor within safe 32-bit/64-bit memory & thread bounds.
    """
    patched_files: list[Path] = []
    if not temp_dir.is_dir():
        return patched_files

    for entry in temp_dir.iterdir():
        if not entry.is_file():
            continue
        low_name = entry.name.lower()
        if low_name == "cls.ini":
            try:
                raw = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            updated = re.sub(r"(?im)^Memory\s*=\s*\d+%.*$", "Memory=512m", raw)
            updated = re.sub(r"(?im)^MaxMemoryUsage\s*=\s*\d+%.*$", "MaxMemoryUsage=1024m", updated)
            updated = re.sub(r"(?im)^ldmfMaxMemoryUsage\s*=\s*1024m\s*$", "ldmfMaxMemoryUsage=512m", updated)
            updated = re.sub(r"(?im)^MaxThreadsUsage\s*=\s*100%\s*$", "MaxThreadsUsage=50%", updated)
            if updated != raw:
                try:
                    entry.write_text(updated, encoding="utf-8")
                    patched_files.append(entry)
                except OSError:
                    pass
        elif low_name == "arc.ini":
            try:
                raw = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            updated = re.sub(r":t100p\b", ":t50p", raw, flags=re.IGNORECASE)
            updated = re.sub(r"-t100p\b", "-t50p", updated, flags=re.IGNORECASE)
            if updated != raw:
                try:
                    entry.write_text(updated, encoding="utf-8")
                    patched_files.append(entry)
                except OSError:
                    pass

    return patched_files


class _ClsIniPatcher:
    """High-frequency watcher that patches `Temp/is-*.tmp/CLS.ini` & `arc.ini` as soon as
    `setup.tmp` extracts them, before `ISDone.dll` launches `cls-*` / `srep` / `xtool`.
    """

    def __init__(self, bottle_path: Path) -> None:
        self.bottle_path = bottle_path
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._patched: set[Path] = set()

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        users_dir = self.bottle_path / "drive_c" / "users"
        while not self._stop.is_set():
            if users_dir.is_dir():
                for tmp_sub in users_dir.glob("*/Temp/is-*.tmp"):
                    for p in patch_cls_and_arc_ini(tmp_sub):
                        self._patched.add(p)
            # Poll every 50ms during startup, slowing slightly once already patched
            self._stop.wait(0.25 if self._patched else 0.05)


class _PulseAudioMuter:
    """Background watcher that mutes any PipeWire/PulseAudio sink-inputs belonging to Wine
    installer processes (`setup.exe`, `setup.tmp`, `.tmp`) during Mode A installation.

    Acts as defense-in-depth alongside Wine's null audio driver registry setting.
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pactl = shutil.which("pactl")

    def start(self) -> None:
        if not self._pactl:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        assert self._pactl is not None
        while not self._stop.is_set():
            try:
                proc = subprocess.run(
                    [self._pactl, "list", "sink-inputs"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                current_id: str | None = None
                block_lines: list[str] = []
                for line in (proc.stdout or "").splitlines():
                    m = re.match(r"^Sink Input #(\d+)", line.strip())
                    if m:
                        if current_id and self._is_installer_stream("\n".join(block_lines)):
                            subprocess.run(
                                [self._pactl, "set-sink-input-mute", current_id, "1"],
                                capture_output=True,
                                timeout=2,
                                check=False,
                            )
                        current_id = m.group(1)
                        block_lines = []
                    else:
                        block_lines.append(line)
                if current_id and self._is_installer_stream("\n".join(block_lines)):
                    subprocess.run(
                        [self._pactl, "set-sink-input-mute", current_id, "1"],
                        capture_output=True,
                        timeout=2,
                        check=False,
                    )
            except Exception:
                pass
            self._stop.wait(0.6)

    @staticmethod
    def _is_installer_stream(block: str) -> bool:
        low = block.lower()
        return any(
            tok in low
            for tok in ("setup.exe", "setup.tmp", ".tmp", "inno", "cls-")
        )


class RepackInstaller:
    """Coordinates Bottle setup and Mode A (Headless) or Mode B (Virtual Desktop) repack unpacking."""

    def __init__(self, bottles: BottlesManager) -> None:
        self.bottles = bottles
        self._cancel_event = threading.Event()
        self._active_proc: subprocess.Popen[str] | None = None
        self._active_bottle: str | None = None

    def cancel(self) -> None:
        """Signal cancellation and terminate any running `setup.exe` / `wineserver` process."""
        self._cancel_event.set()
        proc = self._active_proc
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
        if self._active_bottle:
            try:
                self.bottles.stop_bottle_wineserver(self._active_bottle)
            except Exception:
                pass

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def build_headless_inno_flags(self, windows_install_dir: str) -> list[str]:
        """Return Inno Setup silent CLI arguments preventing GUI prompts, icons, and redists."""
        return [
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/SP-",
            "/NOICONS",
            f'/DIR={windows_install_dir}',
            "/TASKS=!desktopicon,!quicklaunchicon,!directx,!vcredist,!dotnet,!redist",
            "/MERGETASKS=!desktopicon,!quicklaunchicon,!directx,!vcredist,!dotnet,!redist",
        ]

    def run_repack_setup(
        self,
        request: InstallRequest,
        bottle_name: str,
        bottle_path: Path,
        *,
        virtual_desktop_res: str = "1280x720",
        block_quicksfv: bool = True,
        on_progress: Callable[[InstallProgress], None] | None = None,
    ) -> Path:
        """Execute `setup.exe` inside `bottle_name` in either Mode A (Headless) or Mode B (Virtual Desktop).

        Returns the primary Unix target game directory (`<bottle_path>/drive_c/Games/<Subdir>`).
        """
        self._cancel_event.clear()
        self._active_bottle = bottle_name

        setup_exe = Path(request.setup_exe).resolve()
        if not setup_exe.is_file():
            raise InstallerError(f"setup.exe not found at: {setup_exe}")

        clean_subdir = sanitize_windows_dir_name(request.install_subdir_name or request.game_title)
        target_dir = bottle_path / "drive_c" / "Games" / clean_subdir
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        windows_dir = f"C:\\Games\\{clean_subdir}"

        estimated_bytes = estimate_unpacked_bytes(setup_exe.parent)
        baseline_bottle_bytes = self.bottles.compute_directory_size(bottle_path / "drive_c")

        if request.mode == InstallMode.HEADLESS:
            self._execute_headless_mode(
                setup_exe=setup_exe,
                bottle_name=bottle_name,
                bottle_path=bottle_path,
                target_dir=target_dir,
                windows_dir=windows_dir,
                estimated_bytes=estimated_bytes,
                baseline_bottle_bytes=baseline_bottle_bytes,
                block_quicksfv=block_quicksfv,
                limit_installer_ram=request.limit_installer_ram,
                on_progress=on_progress,
            )
        else:
            self._execute_manual_vdesktop_mode(
                setup_exe=setup_exe,
                bottle_name=bottle_name,
                bottle_path=bottle_path,
                target_dir=target_dir,
                virtual_desktop_res=virtual_desktop_res,
                estimated_bytes=estimated_bytes,
                baseline_bottle_bytes=baseline_bottle_bytes,
                limit_installer_ram=request.limit_installer_ram,
                on_progress=on_progress,
            )

        if self._cancel_event.is_set():
            raise InstallerError("Installation cancelled by user.")

        # Stop any lingering installer wineserver so future Steam launches inherit fresh Steam Input env
        self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
        return target_dir

    # ------------------------------------------------------------------
    # Mode A: Headless / Silent Install
    # ------------------------------------------------------------------

    @staticmethod
    def _build_cpu_topology_env() -> dict[str, str]:
        """Cap visible logical CPUs to at most 8 during Inno Setup / FreeArc unpacking
        so `xtool` and `cls-*` don't hit 16-32 thread pipe contention under Wine.
        """
        cpu_count = os.cpu_count() or 4
        if cpu_count > 8:
            cores = ",".join(str(i) for i in range(8))
            return {"WINE_CPU_TOPOLOGY": f"8:{cores}"}
        return {}

    def _execute_headless_mode(
        self,
        *,
        setup_exe: Path,
        bottle_name: str,
        bottle_path: Path,
        target_dir: Path,
        windows_dir: str,
        estimated_bytes: int,
        baseline_bottle_bytes: int,
        block_quicksfv: bool,
        limit_installer_ram: bool,
        on_progress: Callable[[InstallProgress], None] | None,
    ) -> None:
        xvfb_bin = shutil.which("xvfb-run")
        use_temp_vdesktop_fallback = xvfb_bin is None

        # Ensure any previous wineserver stops before switching sync/audio registry settings
        self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
        self.bottles.set_installer_safe_sync_mode(bottle_name, True)

        rollback_guards = self.bottles.apply_headless_installer_guards(
            bottle_name,
            mute_audio=True,
            block_redists=True,
            block_quicksfv=block_quicksfv,
        )
        if use_temp_vdesktop_fallback:
            self.bottles.set_virtual_desktop(bottle_name, True, "1280x720")

        muter = _PulseAudioMuter()
        muter.start()
        cls_patcher = _ClsIniPatcher(bottle_path) if limit_installer_ram else None
        if cls_patcher:
            cls_patcher.start()

        try:
            inno_flags = self.build_headless_inno_flags(windows_dir)
            # Older bottles-cli releases pass args to a shell unquoted; newer ones quote them.
            if not self.bottles.cli_quotes_run_args():
                inno_flags = [shlex.quote(flag) for flag in inno_flags]
            silent_env = {
                "WINEDEBUG": "-all",
                "WINEFSYNC": "0",
                "WINEESYNC": "0",
                "STAGING_SHARED_MEMORY": "0",
                "PULSE_SINK": "gamecask_null_muted_sink",
                **self._build_cpu_topology_env(),
            }
            cli_cmd = self.bottles.build_cli_command(
                ["run", "-b", bottle_name, "-e", str(setup_exe), "--", *inno_flags],
                extra_ro_paths=[setup_exe.parent],
                disable_wayland=bool(xvfb_bin),
                extra_env=silent_env,
            )

            proc_env = os.environ.copy()
            proc_env.update(silent_env)

            if xvfb_bin:
                # Unset WAYLAND_DISPLAY so Wine renders strictly inside the hidden Xvfb X11 server
                proc_env.pop("WAYLAND_DISPLAY", None)
                full_cmd = [
                    xvfb_bin,
                    "-a",
                    "-s",
                    "-screen 0 1280x720x24 -nolisten tcp",
                    *cli_cmd,
                ]
                mode_note = "Headless Xvfb + 2GB-safe unpacker"
            else:
                full_cmd = cli_cmd
                mode_note = "Silent Inno Setup + 2GB-safe unpacker"

            self._run_and_monitor_unpack(
                cmd=full_cmd,
                env=proc_env,
                cwd=setup_exe.parent,
                bottle_path=bottle_path,
                target_dir=target_dir,
                estimated_bytes=estimated_bytes,
                baseline_bottle_bytes=baseline_bottle_bytes,
                stage_title="Extracting Repack (Headless / Silent)",
                mode_note=mode_note,
                on_progress=on_progress,
            )
        finally:
            if cls_patcher:
                cls_patcher.stop()
            muter.stop()
            self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
            self.bottles.remove_headless_installer_guards(bottle_name, rollback_guards)
            if use_temp_vdesktop_fallback:
                self.bottles.set_virtual_desktop(bottle_name, False)
            self.bottles.set_installer_safe_sync_mode(bottle_name, False)

    # ------------------------------------------------------------------
    # Mode B: Manual Install (1280x720 Virtual Desktop)
    # ------------------------------------------------------------------

    def _execute_manual_vdesktop_mode(
        self,
        *,
        setup_exe: Path,
        bottle_name: str,
        bottle_path: Path,
        target_dir: Path,
        virtual_desktop_res: str,
        estimated_bytes: int,
        baseline_bottle_bytes: int,
        limit_installer_ram: bool,
        on_progress: Callable[[InstallProgress], None] | None,
    ) -> None:
        self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
        self.bottles.set_installer_safe_sync_mode(bottle_name, True)
        self.bottles.set_virtual_desktop(bottle_name, True, virtual_desktop_res)
        # Still block bundled redist installers so they cannot corrupt Bottles' clean dependencies!
        rollback_guards = self.bottles.apply_headless_installer_guards(
            bottle_name,
            mute_audio=False,
            block_redists=True,
            block_quicksfv=False,
        )
        cls_patcher = _ClsIniPatcher(bottle_path) if limit_installer_ram else None
        if cls_patcher:
            cls_patcher.start()
        try:
            manual_env = {
                "WINEFSYNC": "0",
                "WINEESYNC": "0",
                "STAGING_SHARED_MEMORY": "0",
                **self._build_cpu_topology_env(),
            }
            cli_cmd = self.bottles.build_cli_command(
                ["run", "-b", bottle_name, "-e", str(setup_exe)],
                extra_ro_paths=[setup_exe.parent],
                extra_env=manual_env,
            )
            proc_env = os.environ.copy()
            proc_env.update(manual_env)
            self._run_and_monitor_unpack(
                cmd=cli_cmd,
                env=proc_env,
                cwd=setup_exe.parent,
                bottle_path=bottle_path,
                target_dir=target_dir,
                estimated_bytes=estimated_bytes,
                baseline_bottle_bytes=baseline_bottle_bytes,
                stage_title=f"Manual Install (Virtual Desktop {virtual_desktop_res})",
                mode_note=f"Recommended install path inside Wine: C:\\Games\\{target_dir.name}",
                on_progress=on_progress,
            )
        finally:
            if cls_patcher:
                cls_patcher.stop()
            self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
            self.bottles.remove_headless_installer_guards(bottle_name, rollback_guards)
            self.bottles.set_virtual_desktop(bottle_name, False, virtual_desktop_res)
            self.bottles.set_installer_safe_sync_mode(bottle_name, False)

    # ------------------------------------------------------------------
    # Subprocess Runner & Live Disk-Growth Monitor
    # ------------------------------------------------------------------

    @staticmethod
    def _active_unpacker_tools(bottle_path: Path) -> list[str]:
        """Return names of active subcompressor processes (`cls-*`, `srep`, `xtool`, `lolz`)
        running inside `bottle_path` so the UI shows live decompression activity even while
        blocks are buffered in RAM.
        """
        prefix_str = str(bottle_path)
        proc_root = Path("/proc")
        found: list[str] = []
        if not proc_root.is_dir():
            return found
        tokens = ("xtool", "srep", "lolz", "lollypop", "magic2", "oo2reck", "pzlib", "ztool", "setup.tmp")
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
                matched = next((t for t in tokens if t in cmdline), None)
                if not matched:
                    continue
                environ = (entry / "environ").read_bytes().decode("utf-8", errors="ignore")
                if prefix_str in environ and matched not in found:
                    found.append(matched)
            except OSError:
                continue
        return found

    @staticmethod
    def _installer_children_still_running(bottle_path: Path) -> bool:
        """Check if Inno Setup's spawned `setup.tmp` / `_iu*.tmp` unpacker is still running inside this Bottle."""
        prefix_str = str(bottle_path)
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return False
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
                if not any(tok in cmdline for tok in ("setup.exe", "setup.tmp", "cls-", "srep", "lolz", "oo2reck")):
                    continue
                environ = (entry / "environ").read_bytes().decode("utf-8", errors="ignore")
                if prefix_str in environ:
                    return True
            except OSError:
                continue
        return False

    def _run_and_monitor_unpack(
        self,
        *,
        cmd: list[str],
        env: dict[str, str],
        cwd: Path,
        bottle_path: Path,
        target_dir: Path,
        estimated_bytes: int,
        baseline_bottle_bytes: int,
        stage_title: str,
        mode_note: str,
        on_progress: Callable[[InstallProgress], None] | None,
    ) -> None:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self._active_proc = proc

        # Drain stdout asynchronously so pipes never block long extractions
        output_tail: list[str] = []

        def _drain() -> None:
            if not proc.stdout:
                return
            for line in proc.stdout:
                stripped = line.strip()
                if stripped:
                    output_tail.append(stripped)
                    if len(output_tail) > 40:
                        output_tail.pop(0)

        drain_thread = threading.Thread(target=_drain, daemon=True)
        drain_thread.start()

        last_bytes = 0
        last_time = time.monotonic()
        ema_speed = 0.0
        max_bytes_seen = 0
        last_growth_time = time.monotonic()

        while True:
            if self._cancel_event.is_set():
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
                break

            ret = proc.poll()
            still_unpacking = ret is None or self._installer_children_still_running(bottle_path)

            # Measure live disk growth in `target_dir` (or overall `drive_c` growth if user picked a custom folder in Mode B)
            if target_dir.exists():
                installed_bytes = self.bottles.compute_directory_size(target_dir)
            else:
                current_c = self.bottles.compute_directory_size(bottle_path / "drive_c")
                installed_bytes = max(0, current_c - baseline_bottle_bytes)

            now = time.monotonic()
            dt = max(0.001, now - last_time)
            if dt >= 0.8:
                inst_speed = max(0.0, (installed_bytes - last_bytes) / dt)
                ema_speed = inst_speed if ema_speed == 0.0 else (0.35 * inst_speed + 0.65 * ema_speed)
                last_bytes = installed_bytes
                last_time = now

            # Track when the folder last grew so a silent hang is visible in the UI
            if installed_bytes > max_bytes_seen + 1024 * 1024:
                max_bytes_seen = installed_bytes
                last_growth_time = now
            stalled_seconds = now - last_growth_time

            if on_progress:
                if estimated_bytes > 0 and installed_bytes > 0:
                    unpack_ratio = min(0.98, installed_bytes / estimated_bytes)
                    overall_fraction = 0.35 + (0.50 * unpack_ratio)
                    step_fraction = unpack_ratio
                    size_str = f"{format_byte_size(installed_bytes)} unpacked (est. ~{format_byte_size(estimated_bytes)})"
                else:
                    overall_fraction = 0.36
                    step_fraction = -1.0  # Pulse current-step bar until files begin growing on disk
                    size_str = f"{format_byte_size(installed_bytes)} unpacked"

                speed_str = f" • {format_byte_size(ema_speed)}/s" if ema_speed > 1024 else ""
                active_tools = self._active_unpacker_tools(bottle_path)
                tools_str = f" • Active: {', '.join(active_tools)}" if active_tools else ""
                mem_avail, swap_used = read_memory_status()
                mem_str = f"\nFree RAM: {format_byte_size(mem_avail)} • Swap in use: {format_byte_size(swap_used)}"
                stall_str = ""
                if stalled_seconds >= 120:
                    stall_str = (
                        f"\nBuffering large block in RAM ({int(stalled_seconds // 60)} min since last disk flush)."
                    )
                    if mem_avail < LOW_MEMORY_BYTES:
                        stall_str += " Memory is very low: close browsers/apps to speed this up."
                on_progress(
                    InstallProgress(
                        stage_index=3,
                        total_stages=4,
                        stage_title=stage_title,
                        detail=f"{size_str}{speed_str}{tools_str} — {mode_note}{mem_str}{stall_str}",
                        fraction=overall_fraction,
                        step_fraction=step_fraction,
                        installed_bytes=installed_bytes,
                        estimated_total_bytes=estimated_bytes,
                        speed_bytes_per_sec=ema_speed,
                    )
                )

            if not still_unpacking:
                break
            time.sleep(1.0)

        proc.wait(timeout=15)
        drain_thread.join(timeout=2.0)
        self._active_proc = None

        # `bottles-cli run` exits 0 even when setup.exe fails, so check what setup left behind.
        if not self._cancel_event.is_set() and not setup_finished(bottle_path):
            tail_msg = "\n".join(output_tail[-10:])
            raise InstallerError(
                "Setup stopped before it finished, so the game is probably incomplete. "
                f"Any unpacked files are still in {bottle_path}; delete that Bottle before "
                f"retrying with the same name.\n{tail_msg}".strip()
            )
