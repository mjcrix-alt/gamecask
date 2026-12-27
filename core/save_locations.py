"""Find where a Windows game keeps its saves inside its Bottle.

Locations are patterns relative to `drive_c`, with `{user}` for the Windows user's folder,
so the same pattern works on every PC.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
import urllib.request

MANIFEST_URL = "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/master/data/manifest.yaml"


# Changed files that are never saves: logs, caches, crash reports
_NOT_SAVES = re.compile(
    r"(^|/)(temp|cache|caches|shadercache|gpucache|d3dscache|dxvk|nvidia|crashdumps|crashes|logs?|microsoft|"
    r"webcache|cef|htmlcache|unity)(/|$)|\.(log|tmp|dmp|dxvk-cache|dxvk\.bin|lock)$",
    re.IGNORECASE,
)


# Settings that depend on the PC, like graphics and controls, are not synced with saves
_SETTINGS_FILE = re.compile(
    r"(graphics|video|display|resolution|settings|config|options|prefs?|preferences|keybind|bindings|controls|input|"
    r"gfx|monitor|hardware)[^/]*$",
    re.IGNORECASE,
)


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", title.lower().replace("&", "and"))


def user_folder(drive_c: Path) -> str:
    """The Windows user's folder name in `drive_c/users` (Bottles links `steamuser` to it)."""
    users = drive_c / "users"
    steamuser = users / "steamuser"
    if steamuser.is_dir():
        return steamuser.resolve().name if steamuser.is_symlink() else "steamuser"
    names = [p.name for p in users.iterdir() if p.is_dir() and p.name.lower() != "public"] if users.is_dir() else []
    return names[0] if len(names) == 1 else "steamuser"


def steam_app_ids(install_dir: Path) -> set[str]:
    """Steam app IDs named in a `steam_appid.txt` the game ships with, used to recognise it on other PCs."""
    ids: set[str] = set()
    for file in list(install_dir.glob("steam_appid.txt")) + list(install_dir.glob("*/steam_appid.txt"))[:5]:
        ids.update(re.findall(r"^\s*(\d{3,8})\s*$", file.read_text(errors="replace")[:20000], re.MULTILINE))
    return ids


class Manifest:
    """Save locations known to Ludusavi's community manifest, cached for a week."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache = cache_dir / "save-locations.json"
        self._index: dict[str, list[str]] | None = None

    def locations(self, title: str) -> list[str]:
        if self._index is None:
            self._index = self._load()
        return self._index.get(normalize_title(title), [])

    def _load(self) -> dict[str, list[str]]:
        fresh = self.cache.is_file() and time.time() - self.cache.stat().st_mtime < 7 * 86400
        if not fresh:
            try:
                self._download()
            except Exception:
                pass  # Use the old copy, or none; the other ways of finding saves still work
        try:
            return json.loads(self.cache.read_text())
        except (OSError, ValueError):
            return {}

    def _download(self) -> None:
        import yaml

        request = urllib.request.Request(MANIFEST_URL, headers={"User-Agent": "GameCask"})
        with urllib.request.urlopen(request, timeout=60) as response:
            data = yaml.load(response.read(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        index: dict[str, list[str]] = {}
        for title, game in (data or {}).items():
            patterns = []
            for path, info in ((game or {}).get("files") or {}).items():
                info = info or {}
                if "save" not in (info.get("tags") or []):
                    continue
                if any(w.get("os") not in (None, "windows") for w in info.get("when") or []):
                    continue
                if pattern := _from_manifest(path):
                    patterns.append(pattern)
            if patterns:
                index[normalize_title(str(title))] = patterns
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps(index))


_PLACEHOLDERS = {
    "<winAppData>": "users/{user}/AppData/Roaming",
    "<winLocalAppData>": "users/{user}/AppData/Local",
    "<winLocalAppDataLow>": "users/{user}/AppData/LocalLow",
    "<winDocuments>": "users/{user}/Documents",
    "<winPublic>": "users/Public",
    "<winProgramData>": "ProgramData",
    "<winDir>": "windows",
    "<home>": "users/{user}",
    "<osUserName>": "{user}",
    "<storeUserId>": "*",
    "<base>": "{game}",
}


def _from_manifest(path: str) -> str | None:
    """A manifest path as a `drive_c` pattern, or None for ones that cannot apply (other stores)."""
    for placeholder, value in _PLACEHOLDERS.items():
        path = path.replace(placeholder, value)
    if "<" in path or path.startswith(("/", "~")) or ":" in path:
        return None
    return path


def expand(pattern: str, drive_c: Path, install_dir: Path) -> list[Path]:
    """Files a pattern matches in this Bottle."""
    game = os.path.relpath(install_dir, drive_c) if install_dir.is_relative_to(drive_c) else None
    if "{game}" in pattern and game is None:
        return []
    relative = pattern.replace("{user}", user_folder(drive_c)).replace("{game}", game or "")
    files: list[Path] = []
    for match in drive_c.glob(relative):
        if match.is_file() and not match.is_symlink():
            files.append(match)  # Named exactly, so it is wanted even if it looks like settings
        elif match.is_dir() and not match.is_symlink():
            files += [
                p for p in match.rglob("*")
                if p.is_file() and not p.is_symlink() and not _SETTINGS_FILE.search(p.name)
            ]
    return [f for f in files if not _NOT_SAVES.search(f.relative_to(drive_c).as_posix())]


def snapshot(drive_c: Path) -> dict[str, float]:
    """Modification times of files where saves may be, to see later what a game changed."""
    found: dict[str, float] = {}
    for root in (drive_c / "users", drive_c / "ProgramData"):
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = os.path.relpath(dirpath, drive_c)
            dirnames[:] = [d for d in dirnames if not _NOT_SAVES.search(f"{rel_dir}/{d}/")]
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    found[os.path.relpath(path, drive_c)] = os.lstat(path).st_mtime
                except OSError:
                    pass
    return found


def learn(before: dict[str, float], after: dict[str, float], user: str) -> list[str]:
    """Folders where a game wrote files while it ran, as patterns.

    Only folders at least two levels inside the user's folder count, so a game writing to
    `Documents` itself never makes the whole folder look like its saves.
    """
    changed = [p for p, mtime in after.items() if before.get(p) != mtime and not _NOT_SAVES.search(p)]
    folders: set[str] = set()
    for path in changed:
        parts = Path(path).parts
        if parts[:2] == ("users", user) and len(parts) >= 5:
            folder = ("users", "{user}", *parts[2:4])
            if parts[2] == "AppData":  # AppData/Roaming/<Publisher>/<Game>
                folder = ("users", "{user}", *parts[2:min(len(parts) - 1, 5)])
        elif parts[:2] == ("users", "Public") and len(parts) >= 5:
            folder = parts[:4]
        elif parts[0] == "ProgramData" and len(parts) >= 3:
            folder = parts[:2]
        else:
            continue
        folders.add("/".join(folder))
    # Keep the outermost folders only
    return sorted(f for f in folders if not any(f != o and f.startswith(o + "/") for o in folders))


_SAVE_LIKE = re.compile(
    r"(^|/)(saves?|savegames?|savedata|saved ?games|profiles?)(/|$)|\.(sav|save|savegame|sl2|ess)$", re.IGNORECASE
)


def guess(drive_c: Path, user: str) -> list[str]:
    """Folders holding files that look like saves, for games nothing else knows about."""
    found = {path: 0.0 for path in snapshot(drive_c) if _SAVE_LIKE.search(path)}
    return learn({}, found, user)


def save_patterns(title: str, install_dir: Path, learned: list[str], manifest: Manifest) -> list[str]:
    patterns = list(learned) + manifest.locations(title)
    return list(dict.fromkeys(patterns))
