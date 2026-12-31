"""Game Installer Engine (Mode A: Headless/Silent & Mode B: Virtual Desktop)
and post-install game executable scanner.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import threading
import time
import zipfile
from typing import Callable

from core.bottles import BottlesManager
from core.limits import cpu_prefix, lift_cpu_limit, limit_memory, scope_prefix
from core.models import (
    ExeCandidate,
    InstallMode,
    InstallRequest,
    clean_game_title,
    sanitize_windows_dir_name,
)
from core.storage import processes_using


class InstallerError(RuntimeError):
    """Raised when a game install fails or is cancelled."""


class SetupFailedError(InstallerError):
    """Raised when setup froze, crashed or gave up. What it unpacked is not usable."""


@dataclass
class InstallProgress:
    """Snapshot of installation progress pushed to the GTK4 UI."""

    stage_index: int        # 1..4
    total_stages: int       # 4
    stage_title: str        # e.g., "Running the Installer"
    detail: str             # Sub-status message
    fraction: float         # Overall 0.0..1.0 (or < 0 for pulse mode)
    step_fraction: float = -1.0  # Current stage 0.0..1.0 (or < 0 for pulse mode)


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
    raise AssertionError("unreachable")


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
    """Locate `setup.exe` in `repack_dir`, or the one like `setup_game_1.0.exe` or `Install.exe`.

    If there are several (a game and its add-ons), the one with the most data is the game.
    """
    if not repack_dir.is_dir():
        return None
    files = [f for f in sorted(repack_dir.iterdir()) if f.is_file()]
    exact = next((f for f in files if f.name.lower() == "setup.exe"), None)
    if exact:
        return exact
    named = [f for f in files if re.fullmatch(r"(setup|install(er)?)([ _.-].*)?\.exe", f.name, re.IGNORECASE)]

    def data_size(setup: Path) -> int:
        # GOG names the parts of `setup_x.exe` `setup_x-1.bin`, `setup_x-2.bin`…
        return sum(f.stat().st_size for f in files if f == setup or f.name.startswith(f"{setup.stem}-"))

    return max(named, key=data_size, default=None)


# What identifies each kind of installer, in the order to check them
_INSTALLER_MARKS: tuple[tuple[str, tuple[bytes, ...]], ...] = (
    ("inno", (b"Inno Setup", "Inno Setup".encode("utf-16-le"), b"rDlPtS")),
    ("nsis", (b"NullsoftInst",)),
    ("InstallShield", (b"InstallShield", "InstallShield".encode("utf-16-le"))),
    ("WiX", (b".wixburn",)),
)


def find_msi(folder: Path) -> Path | None:
    """The Windows Installer package in `folder`; with several, the biggest is the game."""
    try:
        msis = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".msi"]
    except OSError:
        return None
    return max(msis, key=lambda f: f.stat().st_size, default=None)


def find_setup_program(folder: Path) -> Path | None:
    """A setup program or Windows Installer package in `folder` itself."""
    return find_setup_exe(folder) or find_msi(folder)


def is_game_program(name: str) -> bool:
    return name.lower().endswith(".exe") and not any(p.search(name) for p in EXCLUDED_EXE_PATTERNS)


def has_game_program(folder: Path, depth: int = 3) -> bool:
    """Whether a game's own program is in `folder`, or a few folders down (such as `bin/x64`)."""
    for dirpath, dirnames, filenames in os.walk(folder):
        if any(is_game_program(f) for f in filenames):
            return True
        if len(Path(dirpath).relative_to(folder).parts) >= depth:
            dirnames.clear()
        dirnames[:] = [d for d in dirnames if d.lower() not in EXCLUDED_DIR_NAMES]
    return False


def find_installer(folder: Path) -> Path | None:
    """What to install a game from: its setup program, a `.msi` package, a `.zip` archive, or
    `folder` itself for a game that needs no installing. None if `folder` holds none of them.
    """
    if not folder.is_dir():
        return None
    if setup := find_setup_program(folder):
        return setup
    if has_game_program(folder):
        return folder
    zips = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".zip"]
    return max(zips, key=lambda f: f.stat().st_size, default=None)


def installer_kind(setup_exe: Path) -> str:
    """What `setup_exe` is: "folder" (no installer), "zip", "msi", "inno", "nsis", another
    program's name, or "" if unknown.
    """
    if setup_exe.is_dir():
        return "folder"
    if setup_exe.suffix.lower() in (".zip", ".msi"):
        return setup_exe.suffix.lower()[1:]
    with setup_exe.open("rb") as fh:
        head = fh.read(32 * 1024**2)  # The marks are in the program itself, before any game data
    return next((kind for kind, marks in _INSTALLER_MARKS if any(m in head for m in marks)), "")


def can_install_silently(kind: str) -> bool:
    """Unknown ones are tried like Inno Setup, which most game installers use."""
    return kind in ("inno", "nsis", "", "msi", "folder", "zip")


KIND_LABELS = {
    "inno": "Inno Setup installer",
    "nsis": "NSIS installer",
    "msi": "Windows Installer package (.msi)",
    "zip": "Zip archive, unpacked into the Bottle",
    "folder": "Game files, copied into the Bottle",
    "InstallShield": "InstallShield installer (needs Manual Install)",
    "WiX": "WiX installer (needs Manual Install)",
    "": "Installer",
}


def estimate_install_bytes(installer: Path) -> int:
    """Roughly how much space the installed game takes."""
    try:
        if installer.is_dir():
            return BottlesManager.compute_directory_size(installer)
        if installer.suffix.lower() == ".zip":
            with zipfile.ZipFile(installer) as archive:
                return sum(info.file_size for info in archive.infolist())
        if installer.suffix.lower() == ".msi":
            return int(installer.stat().st_size * 2.15)
    except (OSError, zipfile.BadZipFile):
        return 0
    return estimate_unpacked_bytes(installer.parent)


def list_programs(drive_c: Path) -> set[Path]:
    """Game-like programs installed in a Bottle, outside Windows' own folders."""
    found: set[Path] = set()
    skip = {"windows", "users", "programdata"}
    for dirpath, dirnames, filenames in os.walk(drive_c):
        current = Path(dirpath)
        depth = len(current.relative_to(drive_c).parts)
        if depth == 0:
            dirnames[:] = [d for d in dirnames if d.lower() not in skip]
        elif depth >= 6:
            dirnames.clear()
        found.update(current / f for f in filenames if is_game_program(f))
    return found


def common_install_dir(programs: set[Path], drive_c: Path) -> Path | None:
    """The folder new programs were installed into, below `Program Files` or `drive_c` itself."""
    if not programs:
        return None
    common = Path(os.path.commonpath([str(p.parent) for p in programs]))
    shallow = {drive_c, drive_c / "Program Files", drive_c / "Program Files (x86)", drive_c / "Games"}
    if common in shallow or not common.is_relative_to(drive_c):
        biggest = max(programs, key=lambda p: p.stat().st_size if p.exists() else 0)
        common = biggest.parent
    return common


_UNINSTALL_LOG = re.compile(r"unins\d+\.dat", re.IGNORECASE)


def find_finished_install_dirs(bottle_path: Path) -> list[Path]:
    """Folders where Inno Setup completed: it writes `unins*.dat` there as its last step."""
    drive_c = bottle_path / "drive_c"
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(drive_c):
        current = Path(dirpath)
        if any(_UNINSTALL_LOG.fullmatch(f) for f in filenames):
            found.append(current)
            dirnames.clear()
        elif len(current.relative_to(drive_c).parts) >= 4:
            dirnames.clear()
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in ("windows", "users"))
    return found


def setup_finished(bottle_path: Path) -> bool:
    return bool(find_finished_install_dirs(bottle_path))


def required_archive_bytes(repack_dir: Path) -> int:
    """Size of the archives every install of this game unpacks, so without optional extras."""
    return sum(
        f.stat().st_size
        for f in repack_dir.glob("*.[bB][iI][nN]")
        if not re.search(r"optional|selective|bonus", f.name, re.IGNORECASE)
    )


def estimate_unpacked_bytes(repack_dir: Path) -> int:
    """Estimate target unpacked size from `.bin` archives (~2.2x compressed installer size)."""
    compressed = BottlesManager.compute_directory_size(repack_dir)
    if compressed <= 0:
        return 0
    return int(compressed * 2.15)


def _read_null_terminated_bytes(data: bytes, offset: int, limit: int) -> str:
    if offset < 0 or offset >= limit:
        return ""
    end = data.find(b"\x00", offset, limit)
    if end == -1:
        end = limit
    return data[offset:end].decode("cp1252", errors="replace")


def _read_null_terminated_utf16le(data: bytes, offset: int, limit: int) -> str:
    if offset < 0 or offset >= limit:
        return ""
    end = offset
    while end + 1 < limit and data[end : end + 2] != b"\x00\x00":
        end += 2
    return data[offset:end].decode("utf-16-le", errors="replace")


def parse_windows_lnk(path: Path) -> tuple[str, str] | None:
    """Parse a Windows Shell Link (`.lnk`) file and return `(windows_target_path, arguments)`.

    Returns `None` if the file is not a valid `.lnk` shortcut.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 0x4C:
        return None
    hdr_size = struct.unpack_from("<I", data, 0)[0]
    if hdr_size != 0x4C:
        return None

    flags = struct.unpack_from("<I", data, 0x14)[0]
    pos = 0x4C

    # Optional LinkTargetIDList
    if flags & 0x01:
        if pos + 2 > len(data):
            return None
        id_size = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + id_size

    # Optional LinkInfo (contains LocalBasePath + CommonPathSuffix)
    target_path = ""
    if flags & 0x02:
        if pos + 12 > len(data):
            return None
        info_size, info_hdr, info_flags = struct.unpack_from("<III", data, pos)
        info_end = min(len(data), pos + info_size)
        if info_size < 12 or pos + info_size > len(data):
            return None
        if (info_flags & 0x01) and info_hdr >= 0x1C and pos + 0x1C <= info_end:
            lbp_off = struct.unpack_from("<I", data, pos + 16)[0]
            cps_off = struct.unpack_from("<I", data, pos + 24)[0]
            if info_hdr >= 0x24 and pos + 0x24 <= info_end:
                lbp_u, cps_u = struct.unpack_from("<II", data, pos + 28)
                target_path = _read_null_terminated_utf16le(
                    data, pos + lbp_u, info_end
                ) + _read_null_terminated_utf16le(data, pos + cps_u, info_end)
            else:
                target_path = _read_null_terminated_bytes(
                    data, pos + lbp_off, info_end
                ) + _read_null_terminated_bytes(data, pos + cps_off, info_end)
        pos += info_size

    # Optional StringData in fixed MS-SHLLINK flag order
    is_unicode = bool(flags & 0x80)
    arguments = ""
    for bit, field_name in (
        (0x04, "name"),
        (0x08, "rel_path"),
        (0x10, "working_dir"),
        (0x20, "arguments"),
        (0x40, "icon"),
    ):
        if not (flags & bit):
            continue
        if pos + 2 > len(data):
            break
        nchars = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        nbytes = nchars * 2 if is_unicode else nchars
        if pos + nbytes > len(data):
            break
        raw = data[pos : pos + nbytes]
        pos += nbytes
        if field_name == "arguments":
            arguments = raw.decode("utf-16-le" if is_unicode else "cp1252", errors="replace")

    return target_path.rstrip("\x00").strip(), arguments.rstrip("\x00").strip()


def _resolve_windows_path(drive_c: Path, win_path: str) -> Path | None:
    """Resolve a `C:\\...` Windows path inside `drive_c`, matching case-insensitively if needed."""
    cleaned = win_path.strip().strip('"')
    if len(cleaned) < 3 or cleaned[1:3] not in (":\\", ":/"):
        return None
    if cleaned[0].lower() != "c":
        return None
    parts = [p for p in re.split(r"[\\/]+", cleaned[3:]) if p and p != "."]
    if not parts:
        return None

    direct = drive_c.joinpath(*parts)
    if direct.exists():
        return direct.resolve()

    cur = drive_c
    for part in parts:
        if not cur.is_dir():
            return None
        exact = cur / part
        if exact.exists():
            cur = exact
            continue
        lower = part.lower()
        match = next((child for child in cur.iterdir() if child.name.lower() == lower), None)
        if match is None:
            return None
        cur = match
    return cur.resolve() if cur.exists() else None


def discover_shortcut_launch_args(bottle_path: Path) -> dict[Path, str]:
    """Read Windows `.lnk` shortcuts in Desktop / Start Menu and map resolved exe paths to their arguments."""
    drive_c = bottle_path / "drive_c"
    if not drive_c.is_dir():
        return {}

    lnk_roots: list[Path] = []
    users_dir = drive_c / "users"
    if users_dir.is_dir():
        for user_dir in sorted(users_dir.iterdir()):
            if not user_dir.is_dir():
                continue
            for rel in (
                Path("Desktop"),
                Path("AppData") / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            ):
                cand = user_dir / rel
                if cand.is_dir():
                    lnk_roots.append(cand)
    prog_menu = drive_c / "ProgramData" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if prog_menu.is_dir():
        lnk_roots.append(prog_menu)

    found: dict[Path, str] = {}
    for root in lnk_roots:
        for lnk_file in sorted(root.rglob("*")):
            if not lnk_file.is_file() or lnk_file.suffix.lower() != ".lnk":
                continue
            parsed = parse_windows_lnk(lnk_file)
            if not parsed:
                continue
            target_win, args = parsed
            if not target_win or not args:
                continue
            resolved = _resolve_windows_path(drive_c, target_win)
            if resolved is not None and resolved.is_file() and resolved not in found:
                found[resolved] = args
    return found


def find_launch_args_for_exe(bottle_path: Path, exe_path: Path) -> str:
    """Return command-line arguments from any Windows `.lnk` shortcut pointing to `exe_path`."""
    try:
        target = exe_path.resolve()
    except OSError:
        return ""
    return discover_shortcut_launch_args(bottle_path).get(target, "")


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
    shortcut_args = discover_shortcut_launch_args(bottle_path)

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

                exe_launch_args = shortcut_args.get(real_path, "")
                if exe_launch_args:
                    notes.append("Shortcut args")

                candidates.append(
                    ExeCandidate(
                        path=str(full_path),
                        rel_path=display_rel,
                        size_bytes=size_bytes,
                        score=score,
                        notes=", ".join(notes),
                        launch_args=exe_launch_args,
                    )
                )

    candidates.sort(key=lambda c: (c.score, c.size_bytes), reverse=True)
    best = Path(candidates[0].path) if candidates else None
    return best, candidates


def scan_install_dir(bottle_path: Path, install_dir: Path, game_title: str) -> list[ExeCandidate]:
    """Programs in a game's own folder. In a shared Bottle a full scan also finds other games'."""
    _, found = scan_game_executables(bottle_path, install_dir if install_dir.is_dir() else None, game_title)
    return [c for c in found if Path(c.path).is_relative_to(install_dir)]


# Safe values for the unpackers' settings files, as `{file: [(setting, replacement)]}`
_INI_LIMITS: dict[str, list[tuple[re.Pattern[str], str]]] = {
    "cls.ini": [
        (re.compile(r"(?im)^Memory\s*=\s*\d+%.*$"), "Memory=512m"),
        (re.compile(r"(?im)^MaxMemoryUsage\s*=\s*\d+%.*$"), "MaxMemoryUsage=1024m"),
        (re.compile(r"(?im)^ldmfMaxMemoryUsage\s*=\s*1024m\s*$"), "ldmfMaxMemoryUsage=512m"),
        (re.compile(r"(?im)^MaxThreadsUsage\s*=\s*100%\s*$"), "MaxThreadsUsage=50%"),
    ],
    "arc.ini": [
        (re.compile(r":t100p\b", re.IGNORECASE), ":t50p"),
        (re.compile(r"-t100p\b", re.IGNORECASE), "-t50p"),
    ],
}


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
        rules = _INI_LIMITS.get(entry.name.lower())
        if not rules:
            continue
        try:
            raw = entry.read_text(encoding="utf-8", errors="replace")
            updated = raw
            for pattern, replacement in rules:
                updated = pattern.sub(replacement, updated)
            if updated != raw:
                entry.write_text(updated, encoding="utf-8")
                patched_files.append(entry)
        except OSError:
            continue
    return patched_files


# Where setup.exe extracts its tools, under `drive_c/users`. The first is used by older Wine.
INNO_TEMP_DIRS = ("*/Temp/is-*.tmp", "*/AppData/Local/Temp/is-*.tmp")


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
                for pattern in INNO_TEMP_DIRS:
                    for tmp_sub in users_dir.glob(pattern):
                        self._patched.update(patch_cls_and_arc_ini(tmp_sub))
            # Poll every 50ms during startup, slowing slightly once already patched
            self._stop.wait(0.25 if self._patched else 0.05)


class _PulseAudioMuter:
    """Mutes sound from the game's installer, in case Wine's null audio driver is not used."""

    INSTALLER_NAMES = ("setup.exe", "setup.tmp")

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pactl = shutil.which("pactl")

    def start(self) -> None:
        if self._pactl:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _pactl_run(self, *args: str) -> str:
        return subprocess.run(
            [self._pactl, *args],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout

    def _loop(self) -> None:
        while not self._stop.wait(0.6):
            try:
                for stream_id in self.installer_streams(self._pactl_run("list", "sink-inputs")):
                    self._pactl_run("set-sink-input-mute", stream_id, "1")
            except (OSError, subprocess.SubprocessError):
                pass

    @classmethod
    def installer_streams(cls, listing: str) -> list[str]:
        """IDs of streams whose program is the installer. Other programs are never matched."""
        found = []
        for block in re.split(r"(?m)^Sink Input #", listing)[1:]:
            names = re.findall(r'application\.(?:name|process\.binary) = "([^"]*)"', block)
            if any(name.lower() in cls.INSTALLER_NAMES for name in names):
                found.append(block.split(None, 1)[0])
        return found


# Old unpackers start by measuring free memory, which crashes or freezes about 3 times in 10 under
# Wine 11. Starting over then is quick and usually works. Later failures are rarer and cost more.
EARLY_SECONDS = 300
EARLY_TRIES = 10
LATE_TRIES = 2
# A working unpacker never goes this long without using the processor or a drive
EARLY_FREEZE_SECONDS = 45
LATE_FREEZE_SECONDS = 180


class _ActivityMonitor:
    """Notices when an installer's programs have all stopped doing anything."""

    MIN_CPU_TICKS = 50  # Half a second; idle programs still wake up now and then
    MIN_IO_BYTES = 1024**2

    def __init__(self) -> None:
        self._last: tuple[frozenset[int], int, int, int] | None = None
        self._since = time.monotonic()

    @staticmethod
    def _usage(pid: int) -> tuple[int, int]:
        """Processor ticks used and bytes read and written by a process so far."""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
            io = Path(f"/proc/{pid}/io").read_text().split()
            return int(stat[11]) + int(stat[12]), int(io[1]) + int(io[3])
        except (OSError, ValueError, IndexError):
            return 0, 0

    def idle_seconds(self, pids: Iterable[int], installed_bytes: int) -> float:
        usage = [self._usage(pid) for pid in pids]
        current = (frozenset(pids), sum(u[0] for u in usage), sum(u[1] for u in usage), installed_bytes)
        last = self._last
        if (
            last is None
            or current[0] != last[0]
            or current[1] - last[1] >= self.MIN_CPU_TICKS
            or current[2] - last[2] >= self.MIN_IO_BYTES
            or current[3] != last[3]
        ):
            self._last = current
            self._since = time.monotonic()
        return time.monotonic() - self._since


class RepackInstaller:
    """Coordinates Bottle setup and Mode A (Headless) or Mode B (Virtual Desktop) game installs."""

    def __init__(self, bottles: BottlesManager) -> None:
        self.bottles = bottles
        self._cancel_event = threading.Event()
        self._active_proc: subprocess.Popen[str] | None = None
        self._active_bottle: str | None = None
        self._bottle_path: Path | None = None
        self._limits_lifted = threading.Event()
        self._output_tail: deque[str] = deque(maxlen=10)

    def cancel(self) -> None:
        """Signal cancellation and terminate any running `setup.exe` / `wineserver` process."""
        self._cancel_event.set()
        proc = self._active_proc
        if proc and proc.poll() is None:
            self._terminate(proc)
        if self._active_bottle:
            try:
                self.bottles.stop_bottle_wineserver(self._active_bottle)
            except Exception:
                pass

    @staticmethod
    def _terminate(proc: subprocess.Popen[str]) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            proc.terminate()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def lift_limits(self) -> None:
        """Let a running install use the whole PC from now on."""
        self._limits_lifted.set()
        if self._bottle_path:
            self._apply_lifted_limits(self._bottle_path)

    @staticmethod
    def _apply_lifted_limits(bottle_path: Path) -> None:
        pids = [pid for pid, _ in processes_using([bottle_path, bottle_path.resolve()])]
        for pid in pids:
            lift_cpu_limit(pid)
        any(limit_memory(pid, "infinity") for pid in pids)  # They share one limit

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

    @staticmethod
    def build_headless_msi_flags(windows_install_dir: str) -> list[str]:
        """Silent Windows Installer options. Packages name their folder setting differently, so set
        the common ones; Bottles adds `msiexec /i <package>` in front.
        """
        folder = [f"{prop}={windows_install_dir}" for prop in ("INSTALLDIR", "INSTALLLOCATION", "APPDIR", "TARGETDIR")]
        return ["/qn", "/norestart", *folder]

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
        self._bottle_path = bottle_path

        setup_exe = Path(request.setup_exe).resolve()
        if not setup_exe.exists():
            raise InstallerError(f"The installer was not found at: {setup_exe}")

        kind = installer_kind(setup_exe)
        clean_subdir = sanitize_windows_dir_name(request.install_subdir_name or request.game_title)
        if kind in ("nsis", "msi"):
            # Their folder options cannot be quoted, which spaces would need
            clean_subdir = clean_subdir.replace(" ", "-")
        target_dir = bottle_path / "drive_c" / "Games" / clean_subdir
        target_dir.parent.mkdir(parents=True, exist_ok=True)

        if kind in ("folder", "zip"):
            # Nothing to run: the game's files go straight into the Bottle
            self._copy_game(setup_exe, kind, target_dir, on_progress)
            if self._cancel_event.is_set():
                shutil.rmtree(target_dir, ignore_errors=True)
                raise InstallerError("Installation cancelled by user.")
            return target_dir

        self._programs_before = list_programs(bottle_path / "drive_c")

        self._run_setup(
            request=request,
            setup_exe=setup_exe,
            kind=kind,
            bottle_name=bottle_name,
            bottle_path=bottle_path,
            target_dir=target_dir,
            virtual_desktop_res=virtual_desktop_res,
            block_quicksfv=block_quicksfv,
            on_progress=on_progress,
        )

        if self._cancel_event.is_set():
            raise InstallerError("Installation cancelled by user.")

        # Stop any lingering installer wineserver so future Steam launches inherit fresh Steam Input env
        self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
        if kind == "msi" and not target_dir.is_dir():
            # Packages that ignore the folder they are given install where they choose
            drive_c = bottle_path / "drive_c"
            target_dir = common_install_dir(list_programs(drive_c) - self._programs_before, drive_c) or target_dir
        return target_dir

    def _copy_game(
        self, source: Path, kind: str, target_dir: Path, on_progress: Callable[[InstallProgress], None] | None
    ) -> None:
        """Copy a game that has no installer into the Bottle, or unpack its zip archive there."""
        total = max(1, estimate_install_bytes(source))
        done = 0
        last_report = 0.0
        title = "Unpacking the Archive" if kind == "zip" else "Copying the Game"

        def report(force: bool = False) -> None:
            nonlocal last_report
            now = time.monotonic()
            if on_progress is None or (not force and now - last_report < 0.5):
                return
            last_report = now
            ratio = min(1.0, done / total)
            on_progress(InstallProgress(
                3, 4, title, f"{format_byte_size(done)} of {format_byte_size(total)}", 0.35 + 0.5 * ratio, ratio,
            ))

        target_dir.mkdir(parents=True, exist_ok=True)
        root = target_dir.resolve()
        if kind == "folder":
            for dirpath, dirnames, filenames in os.walk(source):
                if self._cancel_event.is_set():
                    return
                folder = target_dir / Path(dirpath).relative_to(source)
                folder.mkdir(parents=True, exist_ok=True)
                for name in filenames:
                    file = Path(dirpath) / name
                    if not file.is_file():
                        continue  # Broken links and the like
                    shutil.copy2(file, folder / name)
                    done += file.stat().st_size
                    report()
        else:
            try:
                archive = zipfile.ZipFile(source)
            except zipfile.BadZipFile:
                raise InstallerError(f"'{source.name}' is not a zip archive GameCask can open.") from None
            with archive:
                members = [m for m in archive.infolist() if not m.is_dir()]
                # An archive holding one folder: put what is in it straight into the game's folder
                tops = {Path(m.filename).parts[0] for m in members if Path(m.filename).parts}
                strip = 1 if len(tops) == 1 and all(len(Path(m.filename).parts) > 1 for m in members) else 0
                for member in members:
                    if self._cancel_event.is_set():
                        return
                    parts = Path(member.filename).parts[strip:]
                    target = target_dir.joinpath(*parts) if parts else None
                    if target is None or not target.resolve().is_relative_to(root):
                        continue  # Never write outside the game's folder
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
                    done += member.file_size
                    report()
        report(force=True)

    @staticmethod
    def _cpu_topology_env() -> dict[str, str]:
        """Processors Wine should report. Unpackers start a thread for each, and more than 8 of
        them fight over pipes under Wine.

        This cannot change later, so it ignores the core limit, which `lift_limits` can remove.
        """
        count = min(os.cpu_count() or 4, 8)
        return {"WINE_CPU_TOPOLOGY": f"{count}:{','.join(map(str, range(count)))}"}

    def _run_setup(
        self,
        *,
        request: InstallRequest,
        setup_exe: Path,
        kind: str,
        bottle_name: str,
        bottle_path: Path,
        target_dir: Path,
        virtual_desktop_res: str,
        block_quicksfv: bool,
        on_progress: Callable[[InstallProgress], None] | None,
    ) -> None:
        """Run `setup.exe` silently on a hidden display, or in a contained window for manual installs."""
        headless = request.mode == InstallMode.HEADLESS
        xvfb_run = shutil.which("xvfb-run") if headless else None
        setup_options = {
            "mute_audio": headless,
            "block_quicksfv": headless and block_quicksfv,
            "desktop_res": None if xvfb_run else "1280x720" if headless else virtual_desktop_res,
        }
        env = {
            "WINEFSYNC": "0",
            "WINEESYNC": "0",
            "STAGING_SHARED_MEMORY": "0",
            # With "sync:wine", newer Bottles turns on ntsync unless told not to
            "WINENTSYNC": "0",
            "PROTON_NO_NTSYNC": "1",
        }
        env |= self._cpu_topology_env()
        flags: list[str] = []
        if headless:
            env |= {"WINEDEBUG": "-all", "PULSE_SINK": "gamecask_null_muted_sink"}
            windows_dir = f"C:\\Games\\{target_dir.name}"
            if kind == "nsis":
                flags = ["/S", f"/D={windows_dir}"]
            elif kind == "msi":
                flags = self.build_headless_msi_flags(windows_dir)
            else:
                flags = self.build_headless_inno_flags(windows_dir)
            # Older bottles-cli releases pass args to a shell unquoted; newer ones quote them
            if not self.bottles.cli_quotes_run_args():
                flags = [shlex.quote(flag) for flag in flags]
            stage_title = "Running the Installer (Headless / Silent)"
            note = "Hidden install" if xvfb_run else "Silent install"
        else:
            stage_title = f"Manual Install (Virtual Desktop {virtual_desktop_res})"
            note = f"Recommended install path inside Wine: C:\\Games\\{target_dir.name}"

        command = self.bottles.build_cli_command(
            ["run", "-b", bottle_name, "-e", str(setup_exe), *(["--", *flags] if flags else [])],
            extra_ro_paths=[setup_exe.parent],
            disable_wayland=bool(xvfb_run),
            extra_env=env,
        )
        process_env = {**os.environ, **env}
        if xvfb_run:
            # Without this, Wine could use the real Wayland desktop instead of the hidden display
            process_env.pop("WAYLAND_DISPLAY", None)
            command = [xvfb_run, "-a", "-s", "-screen 0 1280x720x24 -nolisten tcp", *command]

        def limited_command() -> list[str]:
            limited = command
            if self._limits_lifted.is_set():
                return limited
            if request.max_memory_gb and not self.bottles.get_backend().is_flatpak:
                limited = scope_prefix(request.max_memory_gb) + limited
            if request.max_cores:
                limited = cpu_prefix(request.max_cores) + limited
            return limited

        watchers: list[_PulseAudioMuter | _ClsIniPatcher] = []
        if headless:
            watchers.append(_PulseAudioMuter())
        if request.limit_installer_ram:
            watchers.append(_ClsIniPatcher(bottle_path))
        try:
            self.bottles.prepare_for_setup(bottle_name, bottle_path, **setup_options, env=env)
            for watcher in watchers:
                watcher.start()
            baseline_bytes = self.bottles.compute_directory_size(bottle_path / "drive_c")
            monitor_options = {
                "env": process_env,
                "cwd": setup_exe.parent,
                "bottle_path": bottle_path,
                "target_dir": target_dir,
                "estimated_bytes": estimate_install_bytes(setup_exe),
                "baseline_bottle_bytes": baseline_bytes,
                "stage_title": stage_title,
                "max_memory_gb": request.max_memory_gb,
                "detect_freezes": headless,
                "on_progress": on_progress,
            }
            attempt = 1
            while True:
                started = time.monotonic()
                try:
                    self._run_and_monitor_unpack(
                        cmd=limited_command(),
                        mode_note=note if attempt == 1 else f"{note}, try {attempt} because setup stopped",
                        **monitor_options,
                    )
                    self._check_finished(kind, setup_exe.parent, bottle_path, target_dir, baseline_bytes)
                    break
                except SetupFailedError:
                    early = time.monotonic() - started < EARLY_SECONDS
                    if not headless or attempt >= (EARLY_TRIES if early else LATE_TRIES):
                        raise
                attempt += 1
                self._stop_programs(bottle_name, bottle_path)
                if target_dir.exists():
                    shutil.rmtree(target_dir)
                for pattern in INNO_TEMP_DIRS:
                    for leftover in (bottle_path / "drive_c" / "users").glob(pattern):
                        shutil.rmtree(leftover, ignore_errors=True)
        finally:
            for watcher in watchers:
                watcher.stop()
            self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
            self.bottles.restore_after_setup(bottle_name, bottle_path, **setup_options)

    def _stop_programs(self, bottle_name: str, bottle_path: Path) -> None:
        """Stop everything running in a Bottle, even if it no longer responds."""
        self.bottles.stop_bottle_wineserver(bottle_name, bottle_path)
        for pid, _ in processes_using([bottle_path, bottle_path.resolve()]):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _check_finished(
        self, kind: str, repack_dir: Path, bottle_path: Path, target_dir: Path, baseline_bytes: int
    ) -> None:
        """Check what setup left behind, as `bottles-cli run` exits 0 even when setup fails."""
        if self._cancel_event.is_set():
            return
        if kind in ("inno", ""):
            finished = setup_finished(bottle_path)
        elif kind == "msi":
            finished = bool(list_programs(bottle_path / "drive_c") - getattr(self, "_programs_before", set()))
        else:
            finished = scan_game_executables(bottle_path, target_dir)[0] is not None
        # Compressed installers write their uninstall log before they unpack the game, so also look at how much
        # there is. A game is always bigger than the archives it came from.
        added = self.bottles.compute_directory_size(bottle_path / "drive_c") - baseline_bytes
        if not finished or added < required_archive_bytes(repack_dir) / 2:
            raise SetupFailedError(
                "Setup stopped before it finished, so the game is incomplete. The installer is still there. "
                "If this keeps happening, try Manual Install, which shows setup's own window.\n"
                + "\n".join(self._output_tail)
            )

    # ------------------------------------------------------------------
    # Subprocess Runner & Live Disk-Growth Monitor
    # ------------------------------------------------------------------

    @staticmethod
    def _setup_processes(bottle_path: Path) -> dict[int, str]:
        """Running installer and unpacker processes in this Bottle, as `{pid: tool}`."""
        wine_prefix = f"WINEPREFIX={bottle_path}".encode()
        tools = ("xtool", "srep", "lolz", "lollypop", "magic2", "oo2reck", "pzlib", "ztool", "cls-", "setup.tmp", "setup.exe", "msiexec")
        found: dict[int, str] = {}
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
                tool = next((t for t in tools if t in cmdline), None)
                if tool and wine_prefix in (entry / "environ").read_bytes().split(b"\0"):
                    found[int(entry.name)] = tool
            except OSError:
                continue
        return found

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
        max_memory_gb: int = 0,
        detect_freezes: bool = False,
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
        output_tail = self._output_tail = deque(maxlen=10)

        def _drain() -> None:
            if not proc.stdout:
                return
            for line in proc.stdout:
                stripped = line.strip()
                if stripped:
                    output_tail.append(stripped)

        drain_thread = threading.Thread(target=_drain, daemon=True)
        drain_thread.start()

        last_bytes = 0
        started = last_time = time.monotonic()
        ema_speed = 0.0
        max_bytes_seen = 0
        last_growth_time = time.monotonic()
        memory_limited = not max_memory_gb or not self.bottles.get_backend().is_flatpak
        activity = _ActivityMonitor()
        bottle_paths = [bottle_path, bottle_path.resolve()]
        unlimited: set[int] = set()

        while True:
            if self._cancel_event.is_set():
                self._terminate(proc)
                break

            ret = proc.poll()
            processes = self._setup_processes(bottle_path)
            still_unpacking = ret is None or bool(processes)
            if self._limits_lifted.is_set():
                # Again for new programs, which may have been started by one that was still limited
                if processes.keys() - unlimited:
                    self._apply_lifted_limits(bottle_path)
                unlimited = set(processes)
            elif not memory_limited:
                memory_limited = any(limit_memory(pid, f"{max_memory_gb}G") for pid in processes)

            scan_started = time.monotonic()
            # Measure live disk growth in `target_dir` (or overall `drive_c` growth if user picked a custom folder in Mode B)
            if target_dir.exists():
                installed_bytes = self.bottles.compute_directory_size(target_dir)
            else:
                current_c = self.bottles.compute_directory_size(bottle_path / "drive_c")
                installed_bytes = max(0, current_c - baseline_bottle_bytes)

            now = time.monotonic()
            scan_seconds = now - scan_started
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
            # Installers bring helpers of their own, so look at everything in the Bottle, not just known tools
            working = [pid for pid, _ in processes_using(bottle_paths)] if detect_freezes else []
            patience = EARLY_FREEZE_SECONDS if now - started < EARLY_SECONDS else LATE_FREEZE_SECONDS
            if detect_freezes and still_unpacking and activity.idle_seconds(working, installed_bytes) > patience:
                self._terminate(proc)
                self._active_proc = None
                raise SetupFailedError(
                    "Setup froze, so it was stopped. The installer is still there. "
                    "If this keeps happening, try Manual Install, which shows setup's own window."
                )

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
                active_tools = sorted(set(processes.values()) - {"setup.exe", "cls-"})
                tools_str = f" • Active: {', '.join(active_tools)}" if active_tools else ""
                mem_avail, swap_used = read_memory_status()
                mem_str = f"\nFree RAM: {format_byte_size(mem_avail)} • Swap in use: {format_byte_size(swap_used)}"
                stall_str = ""
                if stalled_seconds >= 120:
                    stall_str = (
                        f"\nStill working, but the game has not grown for {int(stalled_seconds // 60)} min. This can be normal."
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
                    )
                )

            if not still_unpacking:
                break
            # Measuring a big game on a slow drive takes time; do not let it compete with unpacking
            self._cancel_event.wait(max(1.0, scan_seconds * 5))

        proc.wait(timeout=15)
        drain_thread.join(timeout=2.0)
        self._active_proc = None
