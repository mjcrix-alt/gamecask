"""Copy save games from the Windows folder Steam keeps for a shortcut into a game's Bottle."""

from __future__ import annotations

import filecmp
import os
from pathlib import Path
import shutil

# Where Windows games keep saves and settings, inside `drive_c/users`
_USER_FOLDERS = ("Documents", "Saved Games", "AppData/Roaming", "AppData/Local", "AppData/LocalLow")
_PUBLIC_FOLDERS = ("Public/Documents",)
_SKIPPED_FOLDERS = frozenset(
    {"microsoft", "temp", "dxvk", "d3dscache", "cache", "gpucache", "shadercache", "crashdumps", "crashes"}
)


class SaveConflictError(RuntimeError):
    """Raised when copying could overwrite another game's saves. Nothing was copied."""


def _user_folder(users: Path) -> Path:
    """The Windows user's folder: `steamuser` (often a link in Bottles), or the only other one."""
    named = users / "steamuser"
    if named.is_dir():
        return named.resolve()
    others = [p for p in users.iterdir() if p.is_dir() and p.name.lower() != "public"]
    if len(others) != 1:
        raise RuntimeError(f"Could not tell which user folder to use in {users}")
    return others[0].resolve()


def _save_files(users: Path) -> list[tuple[Path, Path]]:
    """`(folder inside its user, file)` for each save-related file, without following links."""
    user = _user_folder(users)
    roots = [(user, user / f) for f in _USER_FOLDERS] + [(users, users / f) for f in _PUBLIC_FOLDERS]
    found: list[tuple[Path, Path]] = []
    for base, root in roots:
        if root.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in _SKIPPED_FOLDERS]
            found += [
                (base, Path(dirpath, name)) for name in filenames if not Path(dirpath, name).is_symlink()
            ]
    return found


def copy_saves(prefix: Path, bottle: Path, backup_dir: Path, *, shared_bottle: bool) -> int:
    """Copy saves from `prefix` into `bottle` and return how many files were copied.

    If both have different versions of the same files, the more recently played set wins and
    replaced files are backed up. In a Bottle shared with other games those files may belong
    to another game, so that raises `SaveConflictError` instead.
    """
    source_users = prefix / "drive_c" / "users"
    target_users = bottle / "drive_c" / "users"
    if not source_users.is_dir():
        return 0
    source_user, target_user = _user_folder(source_users), _user_folder(target_users)
    bottle_root = bottle.resolve()

    plan: list[tuple[Path, Path]] = []
    conflicts: list[tuple[Path, Path]] = []
    for base, source in _save_files(source_users):
        target = (target_user if base == source_user else target_users) / source.relative_to(base)
        if not target.resolve().is_relative_to(bottle_root):
            raise RuntimeError(f"{target} is outside the Bottle, so saves were not copied")
        if not os.path.lexists(target):
            plan.append((source, target))
        elif not filecmp.cmp(source, target, shallow=False):
            conflicts.append((source, target))

    if conflicts and shared_bottle:
        raise SaveConflictError(
            "This Bottle also holds another game that has saves with the same names, for example "
            f"'{conflicts[0][1].relative_to(target_users)}'. Copying could overwrite them, so nothing was changed."
        )
    if conflicts and max(s.stat().st_mtime for s, _ in conflicts) > max(t.stat().st_mtime for _, t in conflicts):
        for _, target in conflicts:
            backup = backup_dir / target.relative_to(target_users)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
        plan += conflicts

    for source, target in plan:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.gamecask-part")
        shutil.copy2(source, partial)
        partial.replace(target)
    return len(plan)
