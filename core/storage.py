"""Drive discovery and moving Bottles between drives.

A moved Bottle keeps its entry in the Bottles folder as a symlink to the real files, so Bottles,
Steam shortcuts and launch scripts can go on using the same path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Callable

from core.bottles import FLATPAK_BOTTLES_ID, BottlesManager

# Wine prefixes need symlinks, `:` in names and Unix permissions
SUPPORTED_FILESYSTEMS = frozenset({"ext4", "ext3", "btrfs", "xfs", "f2fs", "zfs", "bcachefs"})
SYSTEM_MOUNTS = ("/", "/boot", "/efi", "/usr", "/var", "/etc", "/opt", "/root", "/tmp", "/home")
REMOVABLE_PARENTS = ("/mnt/", "/media/", "/run/media/")
SPARE_BYTES = 1024**3

# Background Wine processes that may outlive a game and are safe to stop before a move
_WINE_SERVICES = frozenset(
    {
        "wineserver", "services.exe", "winedevice.exe", "plugplay.exe", "explorer.exe",
        "rpcss.exe", "svchost.exe", "tabtip.exe", "conhost.exe", "start.exe", "wineboot.exe",
    }
)


class StorageError(RuntimeError):
    """Raised when a Bottle cannot be moved. The original is left in place."""


@dataclass(frozen=True)
class Drive:
    """A place games can be stored. `root` is None for the normal Bottles folder."""

    label: str
    root: Path | None
    free_bytes: int
    total_bytes: int
    device: int

    @property
    def key(self) -> str:
        return str(self.root) if self.root else ""


@dataclass
class MovedBottle:
    """A finished copy that is in use but whose original has not been deleted yet."""

    bottle_path: Path
    old_paths: list[Path]
    _undo: list[Callable[[], object]] = field(default_factory=list)
    _originals: list[Path] = field(default_factory=list)

    def rollback(self) -> None:
        for step in reversed(self._undo):
            step()

    def delete_original(self) -> list[Path]:
        """Delete the original files and return anything that could not be removed."""
        for path in self._originals:
            if path.is_symlink():
                path.unlink(missing_ok=True)
            else:
                shutil.rmtree(path, ignore_errors=True)
        return [p for p in self._originals if os.path.lexists(p)]


def list_drives(bottles_root: Path) -> list[Drive]:
    """The drive holding the Bottles folder, then every other writable Linux-formatted drive."""
    home_root = bottles_root if bottles_root.is_dir() else Path.home()
    usage = shutil.disk_usage(home_root)
    main_device = home_root.stat().st_dev
    drives = [Drive("Main drive", None, usage.free, usage.total, main_device)]

    proc = subprocess.run(
        ["findmnt", "-J", "-l", "--real", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS,LABEL"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    try:
        mounts = json.loads(proc.stdout).get("filesystems", [])
    except ValueError:
        return drives

    def source(mount: dict) -> str:
        return re.sub(r"\[.*\]$", "", mount.get("source") or "")

    # The same partition can be mounted more than once; prefer its plain mount point
    mounts.sort(key=lambda m: ("[" in (m.get("source") or ""), not m["target"].startswith(REMOVABLE_PARENTS)))
    seen = {
        source(m) for m in mounts
        if m["target"] in SYSTEM_MOUNTS or _device(Path(m["target"])) == main_device
    }
    for mount in mounts:
        target = Path(mount["target"])
        if (
            source(mount) in seen
            or mount.get("fstype") not in SUPPORTED_FILESYSTEMS
            or str(target).startswith(("/boot", "/var/"))
            or "ro" in (mount.get("options") or "").split(",")
            or not (os.access(target, os.W_OK) or os.access(target / "Bottles", os.W_OK))
        ):
            continue
        seen.add(source(mount))
        usage = shutil.disk_usage(target)
        label = mount.get("label") or target.name
        drives.append(Drive(label, target, usage.free, usage.total, target.stat().st_dev))
    return drives


def _device(path: Path) -> int | None:
    try:
        return path.stat().st_dev
    except OSError:
        return None


def drive_for(path: Path, drives: list[Drive]) -> Drive | None:
    """The drive that really holds `path` (following links), or None if it is not connected."""
    device = _device(path)
    return next((d for d in drives if d.device == device), None) if device is not None else None


def processes_using(paths: list[Path]) -> list[tuple[int, str]]:
    """`(pid, name)` of processes running from, or with a Wine prefix in, any of `paths`."""
    roots = [str(p) for p in paths]

    def inside(value: str) -> bool:
        return any(value == r or value.startswith(r + "/") for r in roots)

    found: list[tuple[int, str]] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            environ = (entry / "environ").read_bytes().decode("utf-8", "replace").split("\0")
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        prefix = next((e[11:] for e in environ if e.startswith("WINEPREFIX=")), "")
        if inside(prefix) or inside(cwd) or any(inside(a) for a in args):
            name = re.split(r"[\\/]", args[0])[-1] if args[0] else entry.name
            found.append((int(entry.name), name))
    return found


def ensure_sandbox_access(bottles: BottlesManager, folder: Path) -> None:
    """Let Flatpak Bottles use `folder`, granting access to just that folder if needed."""
    backend = bottles.get_backend()
    if not backend.is_flatpak:
        return
    flatpak = backend.base_cmd[0]

    def writable() -> bool:
        return subprocess.run(
            [flatpak, "run", "--command=test", FLATPAK_BOTTLES_ID, "-w", str(folder)],
            capture_output=True, timeout=30, check=False,
        ).returncode == 0

    if writable():
        return
    subprocess.run(
        [flatpak, "override", "--user", f"--filesystem={folder}", FLATPAK_BOTTLES_ID],
        capture_output=True, timeout=15, check=False,
    )
    if not writable():
        raise StorageError(f"Bottles is not allowed to use {folder}. Grant it access in Flatseal and retry.")


def _inventory(root: Path) -> dict[str, object]:
    """Every file's size and link's target, for checking that a copy is complete."""
    result: dict[str, object] = {}
    stack = [root]
    while stack:
        current = stack.pop()
        for entry in os.scandir(current):
            rel = os.path.relpath(entry.path, root)
            if entry.is_symlink():
                result[rel] = os.readlink(entry.path)
            elif entry.is_dir():
                result[rel] = None
                stack.append(Path(entry.path))
            else:
                result[rel] = entry.stat().st_size
    return result


def move_bottle(
    bottles: BottlesManager,
    bottle_name: str,
    bottle_path: Path,
    drive: Drive,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> MovedBottle:
    """Copy a Bottle to `drive`, check the copy, and switch Bottles over to it.

    The original is kept until the caller runs `delete_original()`, so `rollback()` can undo
    the switch. Any failure in here leaves the original in use.
    """
    bottles_root = bottles.get_backend().bottles_root
    if not bottle_path.is_dir():
        raise StorageError(f"{bottle_path} is not available. Is its drive connected?")
    real = bottle_path.resolve()
    entry = bottles.find_bottle_entry(bottle_path)
    if entry is None:
        raise StorageError(f"'{bottle_name}' is not listed in {bottles_root}.")

    dest_parent = drive.root / "Bottles" if drive.root else bottles_root
    dest = dest_parent / entry.name
    if real.stat().st_dev == drive.device:
        raise StorageError(f"'{bottle_name}' is already on {drive.label}.")
    if drive.root and os.path.lexists(dest):
        raise StorageError(f"{dest} already exists.")

    if bottle_name not in bottles.list_bottles(required=True):
        raise StorageError(f"Bottles cannot open '{bottle_name}' at the moment.")
    _stop_leftover_wine(bottles, bottle_name, bottle_path, real)

    total = bottles.compute_directory_size(real)
    if shutil.disk_usage(drive.root or bottles_root).free < total + SPARE_BYTES:
        raise StorageError(f"{drive.label} does not have enough free space for '{bottle_name}'.")
    dest_parent.mkdir(exist_ok=True)
    ensure_sandbox_access(bottles, dest_parent)

    # Bottles treats everything in its folder as a Bottle, even hidden items, so keep
    # temporary items next to that folder instead.
    beside = bottles_root.resolve().parent
    if beside.stat().st_dev != bottles_root.stat().st_dev:
        raise StorageError(f"Moving is not supported when {bottles_root} is its own drive.")
    staging = (dest_parent if drive.root else beside) / f".{entry.name}.gamecask-moving"
    aside = beside / f".{entry.name}.gamecask-old"
    if os.path.lexists(aside):
        raise StorageError(f"An earlier move left files at {aside}. Check and remove them first.")
    if staging.exists():
        shutil.rmtree(staging)

    undo: list[Callable[[], object]] = []
    try:
        before = _inventory(real)
        _copy(real, staging, total, bottles, on_progress, is_cancelled)
        if _inventory(staging) != before or _inventory(real) != before:
            raise StorageError("The copy does not match the original, so the move was stopped.")
        _use_default_path(staging / "bottle.yml", entry.name)
        if is_cancelled():
            raise StorageError("Move cancelled.")

        entry_is_data = not entry.is_symlink() and entry.resolve() == real
        entry.rename(aside)
        undo.append(lambda: aside.rename(entry))
        staging.rename(dest)
        undo.append(lambda: shutil.rmtree(dest))
        if drive.root:
            entry.symlink_to(dest)
            undo.append(entry.unlink)
        if bottle_name not in bottles.list_bottles():
            raise StorageError("Bottles could not open the moved Bottle, so the move was undone.")
    except BaseException:
        for step in reversed(undo):
            step()
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return MovedBottle(
        bottle_path=entry,
        old_paths=[p for p in dict.fromkeys((bottle_path, real)) if p != entry],
        _undo=undo,
        _originals=[aside] if entry_is_data else [real, aside],
    )


def _stop_leftover_wine(bottles: BottlesManager, name: str, path: Path, real: Path) -> None:
    def check() -> list[tuple[int, str]]:
        users = processes_using([path, real])
        programs = sorted({n for _, n in users if n.lower() not in _WINE_SERVICES})
        if programs:
            raise StorageError(f"'{name}' is in use by {', '.join(programs)}. Close it and try again.")
        return users

    if not check():
        return
    bottles.stop_bottle_wineserver(name, path)
    for _ in range(20):
        if not processes_using([path, real]):
            return
        time.sleep(0.5)
    raise StorageError(f"'{name}' still has Wine programs running. Stop it in Bottles and try again.")


def _copy(
    source: Path,
    staging: Path,
    total: int,
    bottles: BottlesManager,
    on_progress: Callable[[int, int], None] | None,
    is_cancelled: Callable[[], bool],
) -> None:
    with subprocess.Popen(
        ["cp", "-a", "--", str(source), str(staging)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
    ) as proc:
        try:
            while True:
                try:
                    _, errors = proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if is_cancelled():
                        raise StorageError("Move cancelled.") from None
                    if on_progress:
                        on_progress(min(bottles.compute_directory_size(staging), total), total)
        except BaseException:
            proc.kill()
            raise
    if proc.returncode != 0:
        raise StorageError(f"Copying failed:\n{errors.strip()[-600:]}")
    # Make sure the copy is really on the disk before anything relies on it
    subprocess.run(["sync", "-f", str(staging)], check=True)


def _use_default_path(config: Path, folder_name: str) -> None:
    """Point `bottle.yml` at the Bottles folder entry instead of a custom location."""
    text = config.read_text(encoding="utf-8")
    if re.search(r"(?m)^Custom_Path: true\s*$", text):
        text = re.sub(r"(?m)^Custom_Path: true\s*$", "Custom_Path: false", text)
        text = re.sub(r"(?m)^Path: .*$", lambda _m: f"Path: {folder_name}", text)
        config.write_text(text, encoding="utf-8")


