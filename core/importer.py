"""Find finished repack installs in Bottles that GameCask does not manage yet."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from core.installer import find_finished_install_dirs, scan_game_executables
from core.models import InstalledGame

# With this many equally likely main programs, the game needs its own way of being started
AMBIGUOUS_EXE_COUNT = 3


@dataclass
class ImportCandidate:
    title: str
    bottle_name: str
    bottle_path: Path
    install_dir: Path
    exe_path: Path
    shortcut: dict[str, Any] | None  # The user's existing Steam shortcut, if any


@dataclass
class SkippedItem:
    name: str
    reason: str


def read_installed_name(install_dir: Path) -> str:
    """The game's name from Inno Setup's uninstall log (a fixed 128-byte field)."""
    for log in sorted(install_dir.glob("[Uu]nins*.dat")):
        with log.open("rb") as fh:
            header = fh.read(320)
        if header.startswith(b"Inno Setup Uninstall Log"):
            name = header[192:320].split(b"\0", 1)[0].decode("utf-8", "replace").strip()
            if name:
                return name
    return install_dir.name


def shortcut_field(shortcut: dict[str, Any], name: str) -> str:
    return str(next((v for k, v in shortcut.items() if k.lower() == name.lower()), "") or "")


def _is_inside(path: str | Path, folder: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(folder.resolve())


def _shortcut_runs(shortcut: dict[str, Any], install_dir: Path) -> bool:
    """Whether a Steam shortcut starts something in `install_dir`, directly or via GameCask."""
    exe = shortcut_field(shortcut, "Exe").strip('"')
    if exe and _is_inside(exe, install_dir):
        return True
    folders = {f"{install_dir}/", f"{install_dir.resolve()}/"}
    text = shortcut_field(shortcut, "LaunchOptions")
    if exe.endswith("-steam-launch.sh") and os.path.isfile(exe):
        text += Path(exe).read_text(encoding="utf-8", errors="replace")
    return any(folder in text for folder in folders)


def find_importable(
    bottles: dict[str, Path],
    shortcuts: list[dict[str, Any]],
    library: list[InstalledGame],
) -> tuple[list[ImportCandidate], list[SkippedItem]]:
    """Return games that can be imported, and what was left out and why."""
    found: list[ImportCandidate] = []
    skipped: list[SkippedItem] = []

    for bottle_name, bottle_path in sorted(bottles.items()):
        if not bottle_path.is_dir():
            skipped.append(SkippedItem(bottle_name, "Its drive is not connected"))
            continue
        install_dirs = find_finished_install_dirs(bottle_path)
        if not install_dirs:
            skipped.append(SkippedItem(bottle_name, "No finished repack install found"))
            continue

        for install_dir in install_dirs:
            if any(g.exe_path and _is_inside(g.exe_path, install_dir) for g in library):
                continue
            title = read_installed_name(install_dir)
            shortcut = next((s for s in shortcuts if _shortcut_runs(s, install_dir)), None)
            if shortcut is None:
                names = {title.lower(), install_dir.name.lower()}
                custom = next((s for s in shortcuts if shortcut_field(s, "AppName").lower() in names), None)
                if custom is not None:
                    target = Path(shortcut_field(custom, "Exe").strip('"')).name
                    skipped.append(SkippedItem(title, f"Steam starts it with a custom setup ({target})"))
                    continue

            _, everything = scan_game_executables(bottle_path, install_dir, title)
            exes = [c for c in everything if _is_inside(c.path, install_dir)]
            if not exes:
                skipped.append(SkippedItem(title, "No game program found"))
                continue
            exe_path = Path(exes[0].path)
            if shortcut is not None:
                own_exe = Path(shortcut_field(shortcut, "Exe").strip('"'))
                if own_exe.suffix.lower() == ".exe" and _is_inside(own_exe, install_dir):
                    exe_path = own_exe
                app_name = shortcut_field(shortcut, "AppName")
                if app_name and not app_name.lower().endswith(".exe"):
                    title = app_name
            elif sum(c.score == exes[0].score for c in exes) >= AMBIGUOUS_EXE_COUNT:
                skipped.append(SkippedItem(title, "Has several main programs, so it needs a custom setup"))
                continue
            found.append(ImportCandidate(title, bottle_name, bottle_path, install_dir, exe_path, shortcut))
    return found, skipped
