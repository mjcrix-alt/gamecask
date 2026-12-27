"""Sync GameCask games' saves between PCs through cloud storage.

Cloud layout, under the `GameCask` folder:
  saves/<key>/index.json            what the game is, and its last few save versions
  saves/<key>/<time>-<pc>.tar.gz    one packed version of the game's saves

Each PC remembers which version it last synced, so it can tell its own changes from another
PC's. If both changed, the more recently played saves win and the other set is kept: as an
earlier version in the cloud, or as a backup on this PC.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import tarfile
import time
from typing import Iterator

from core.config import ConfigManager
from core.installer import find_finished_install_dirs
from core.models import InstalledGame
from core.save_locations import Manifest, expand, guess, normalize_title, save_patterns, steam_app_ids, user_folder
from core.steam import SteamManager
from core.storage import WINE_SERVICES, processes_using

KEEP_VERSIONS = 5


class SyncError(RuntimeError):
    pass


class SaveConflict(SyncError):
    """Both this PC and the cloud have different saves, and no earlier sync says which is newer."""


@dataclass
class CloudGame:
    key: str
    index: dict

    @property
    def title(self) -> str:
        return self.index.get("title", self.key)

    @property
    def latest(self) -> dict | None:
        versions = self.index.get("versions") or []
        return versions[0] if versions else None


@dataclass
class SaveStatus:
    """How a game's saves on this PC compare with the cloud."""

    game: InstalledGame | None
    cloud: CloudGame | None
    state: str  # "synced", "upload", "download", "conflict", "choose", "no-saves", "running", "not-installed"


def pc_name(config: ConfigManager) -> str:
    return config.settings.pc_name.strip() or socket.gethostname().split(".")[0]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "game"


def installer_app_id(install_dir: Path) -> str:
    """The AppId in Inno Setup's uninstall log: the same on every PC with the same installer."""
    for log in sorted(install_dir.glob("[Uu]nins*.dat")):
        with log.open("rb") as fh:
            header = fh.read(192)
        if header.startswith(b"Inno Setup Uninstall Log"):
            return header[64:192].split(b"\0", 1)[0].decode("utf-8", "replace").strip()
    return ""


class SaveSync:
    def __init__(self, config: ConfigManager, store, manifest: Manifest | None = None) -> None:
        self.config = config
        self.store = store
        self.manifest = manifest or Manifest(config.data_dir)
        self.state_file = config.data_dir / "save-sync.json"
        self.learned_file = config.data_dir / "save-locations-learned.json"
        self.backup_dir = config.data_dir / "save-backups"

    # ------------------------------------------------------------------
    # Local records (kept out of library.json, which the app writes too)
    # ------------------------------------------------------------------

    def _read(self, file: Path) -> dict:
        try:
            return json.loads(file.read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, file: Path, data: dict) -> None:
        partial = file.with_name(file.name + ".part")
        partial.write_text(json.dumps(data, indent=2))
        partial.replace(file)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """One sync at a time, between the app and the background service."""
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.config.data_dir / "save-sync.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def key_for(self, game: InstalledGame) -> str | None:
        return self._read(self.state_file).get("keys", {}).get(game.id)

    def link(self, game: InstalledGame, key: str) -> None:
        state = self._read(self.state_file)
        state.setdefault("keys", {})[game.id] = key
        self._write(self.state_file, state)

    def _last_synced(self, key: str) -> dict:
        return self._read(self.state_file).get("synced", {}).get(key, {})

    def _remember_sync(self, key: str, version: dict, local_hash: str) -> None:
        state = self._read(self.state_file)
        state.setdefault("synced", {})[key] = {"file": version["file"], "hash": local_hash}
        self._write(self.state_file, state)

    def learned_locations(self, game: InstalledGame) -> list[str]:
        return self._read(self.learned_file).get(game.id, [])

    def add_learned(self, game: InstalledGame, patterns: list[str]) -> None:
        data = self._read(self.learned_file)
        data[game.id] = sorted(set(data.get(game.id, [])) | set(patterns))
        self._write(self.learned_file, data)

    # ------------------------------------------------------------------
    # Finding a game's saves
    # ------------------------------------------------------------------

    @staticmethod
    def _install_folder(game: InstalledGame) -> Path:
        exe = Path(game.exe_path)
        folders = find_finished_install_dirs(Path(game.bottle_path)) if game.bottle_path else []
        return next((f for f in folders if exe.resolve().is_relative_to(f.resolve())), exe.parent)

    def drive_c(self, game: InstalledGame) -> Path:
        """Where the game's Windows user folders are.

        A game started by the user's own Steam shortcut runs in the Windows folder Steam made
        for that shortcut, so its saves are there and not in its Bottle.
        """
        if game.uses_own_shortcut and game.appid_32:
            steam = SteamManager(self.config.settings.steam_dir)
            prefix = steam.detect_steam_dir() / "steamapps" / "compatdata" / str(game.appid_32) / "pfx" / "drive_c"
            if prefix.is_dir():
                return prefix
        return Path(game.bottle_path) / "drive_c"

    def save_files(self, game: InstalledGame) -> dict[str, Path]:
        """This game's save files, by their name in the archive."""
        drive_c = self.drive_c(game)
        if not drive_c.is_dir():
            return {}
        install = self._install_folder(game)
        user = user_folder(drive_c)
        found: dict[str, Path] = {}
        for pattern in save_patterns(game.title, install, self.learned_locations(game), self.manifest):
            for file in expand(pattern, drive_c, install):
                if file.is_relative_to(install):
                    name = "{game}/" + file.relative_to(install).as_posix()
                else:
                    parts = list(file.relative_to(drive_c).parts)
                    if parts[:2] == ["users", user]:
                        parts[1] = "{user}"
                    name = "/".join(parts)
                found[name] = file
        if not found and not self.learned_locations(game):
            # Nothing known: look for save-like files, and remember where they are
            if patterns := guess(drive_c, user):
                self.add_learned(game, patterns)
                return self.save_files(game)
        return found

    @staticmethod
    def _hash(files: dict[str, Path]) -> str:
        digest = hashlib.sha256()
        for name in sorted(files):
            digest.update(name.encode() + b"\0" + hashlib.sha256(files[name].read_bytes()).digest())
        return digest.hexdigest() if files else ""

    def is_running(self, game: InstalledGame) -> bool:
        folders = {Path(game.bottle_path), self.drive_c(game).parent}
        folders |= {f.resolve() for f in folders}
        return any(name.lower() not in WINE_SERVICES for _, name in processes_using(list(folders)))

    # ------------------------------------------------------------------
    # Cloud
    # ------------------------------------------------------------------

    def cloud_games(self) -> dict[str, CloudGame]:
        indexes = [p for p in self.store.list("saves") if p.endswith("/index.json")]

        def load(path: str) -> CloudGame | None:
            data = self.store.read(path)
            try:
                return CloudGame(path.split("/")[1], json.loads(data)) if data else None
            except ValueError:
                return None

        with ThreadPoolExecutor(8) as pool:
            return {g.key: g for g in pool.map(load, indexes) if g}

    def fingerprint(self, game: InstalledGame) -> dict:
        install = self._install_folder(game)
        return {
            "title": game.title,
            "installer_id": installer_app_id(install),
            "steam_appids": sorted(steam_app_ids(install)),
            "exe": Path(game.exe_path).name.lower(),
        }

    def match(self, game: InstalledGame, cloud: dict[str, CloudGame]) -> tuple[CloudGame | None, bool]:
        """The cloud entry for a game, and whether the match is certain.

        The installer's ID, or a Steam app ID, is certain. A title alone is only a guess.
        """
        if (key := self.key_for(game)) and key in cloud:
            return cloud[key], True
        mine = self.fingerprint(game)
        for entry in cloud.values():
            theirs = entry.index.get("fingerprint", {})
            if mine["installer_id"] and mine["installer_id"] == theirs.get("installer_id"):
                return entry, True
            if set(mine["steam_appids"]) & set(theirs.get("steam_appids", [])):
                return entry, True
        title = normalize_title(game.title)
        refused = self._read(self.state_file).get("not_same", {}).get(game.id, [])
        guess = next(
            (e for e in cloud.values() if normalize_title(e.title) == title and e.key not in refused), None
        )
        return guess, False

    def _new_key(self, game: InstalledGame, cloud: dict[str, CloudGame]) -> str:
        base = _slug(game.title)
        key, n = base, 2
        while key in cloud:
            key, n = f"{base}-{n}", n + 1
        return key

    # ------------------------------------------------------------------
    # Status and syncing
    # ------------------------------------------------------------------

    def status(self, game: InstalledGame, cloud: dict[str, CloudGame]) -> SaveStatus:
        entry, certain = self.match(game, cloud)
        if entry is not None and not certain:
            return SaveStatus(game, entry, "confirm")  # Same title only: the user must say
        if self.is_running(game):
            return SaveStatus(game, entry, "running")
        local_hash = self._hash(self.save_files(game))
        if entry is None or entry.latest is None:
            return SaveStatus(game, entry, "upload" if local_hash else "no-saves")
        last = self._last_synced(entry.key)
        latest = entry.latest
        if not last:
            if not local_hash or local_hash == latest.get("hash"):
                return SaveStatus(game, entry, "download" if not local_hash else "synced")
            return SaveStatus(game, entry, "choose")
        local_changed = local_hash != last.get("hash")
        cloud_changed = latest["file"] != last.get("file")
        if local_changed and cloud_changed:
            return SaveStatus(game, entry, "conflict")
        if cloud_changed:
            return SaveStatus(game, entry, "download")
        return SaveStatus(game, entry, "upload" if local_changed else "synced")

    def sync(self, game: InstalledGame, *, prefer: str = "") -> str:
        """Bring this game's saves and the cloud up to date. Returns what was done.

        `prefer` is "local" or "cloud" when the user has chosen which saves to keep.
        """
        with self.locked():
            cloud = self.cloud_games()
            status = self.status(game, cloud)
            entry = status.cloud
            if status.state == "running":
                raise SyncError(f"Close '{game.title}' first.")
            if status.state == "confirm":
                raise SaveConflict(f"Is '{game.title}' the same game as '{entry.title}' in the cloud?")
            if status.state == "choose" and not prefer:
                raise SaveConflict(f"'{game.title}' has different saves on this PC and in the cloud.")
            if status.state == "conflict" and not prefer:
                prefer = self._newer_side(game, entry)
            if status.state in ("upload",) or prefer == "local":
                return self._upload(game, entry, cloud)
            if status.state == "download" or prefer == "cloud":
                self._restore(game, entry, entry.latest)
                return "downloaded"
            if entry is not None and entry.key != self.key_for(game):
                self.link(game, entry.key)
            return "up to date"

    def confirm_match(self, game: InstalledGame, key: str | None) -> None:
        """Record the user's answer to "is this the same game?". None means it is a different game."""
        state = self._read(self.state_file)
        if key is None:
            state.setdefault("not_same", {}).setdefault(game.id, [])
            cloud_key = self.match(game, self.cloud_games())[0]
            if cloud_key:
                state["not_same"][game.id].append(cloud_key.key)
        else:
            state.setdefault("keys", {})[game.id] = key
        self._write(self.state_file, state)

    def _newer_side(self, game: InstalledGame, entry: CloudGame) -> str:
        files = self.save_files(game)
        local_played = max((f.stat().st_mtime for f in files.values()), default=0)
        return "local" if local_played > entry.latest.get("played_at", 0) else "cloud"

    def _upload(self, game: InstalledGame, entry: CloudGame | None, cloud: dict[str, CloudGame]) -> str:
        files = self.save_files(game)
        if not files:
            return "no saves found"
        key = entry.key if entry else self._new_key(game, cloud)
        index = entry.index if entry else {"key": key}
        index.update(title=game.title, fingerprint=self.fingerprint(game))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        pc = pc_name(self.config)
        # The random part keeps two uploads in the same second from replacing each other
        name = f"{stamp}-{_slug(pc)}-{secrets.token_hex(3)}.tar.gz"
        data = self._pack(files)
        local_hash = self._hash(files)
        version = {
            "file": name,
            "pc": pc,
            "synced_at": time.time(),
            "played_at": max(f.stat().st_mtime for f in files.values()),
            "size": len(data),
            "files": len(files),
            "hash": local_hash,
        }
        self.store.write(f"saves/{key}/{name}", data)
        versions = [version, *(index.get("versions") or [])]
        for old in versions[KEEP_VERSIONS:]:
            self.store.delete(f"saves/{key}/{old['file']}")
        index["versions"] = versions[:KEEP_VERSIONS]
        self.store.write(f"saves/{key}/index.json", json.dumps(index, indent=2).encode())
        self.link(game, key)
        self._remember_sync(key, version, local_hash)
        return "uploaded"

    @staticmethod
    def _pack(files: dict[str, Path]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in sorted(files):
                tar.add(files[name], arcname=name, recursive=False)
        return buffer.getvalue()

    def restore_version(self, game: InstalledGame, key: str, version_file: str) -> None:
        """Put an earlier cloud version of a game's saves back on this PC."""
        with self.locked():
            entry = self.cloud_games().get(key)
            version = next((v for v in (entry.index.get("versions") or []) if v["file"] == version_file), None) if entry else None
            if version is None:
                raise SyncError("That save version is no longer in the cloud.")
            if self.is_running(game):
                raise SyncError(f"Close '{game.title}' first.")
            self._restore(game, entry, version)

    def _restore(self, game: InstalledGame, entry: CloudGame, version: dict) -> None:
        data = self.store.read(f"saves/{entry.key}/{version['file']}")
        if data is None:
            raise SyncError("The saves could not be downloaded.")
        drive_c = self.drive_c(game)
        install = self._install_folder(game)
        user = user_folder(drive_c)
        current = self.save_files(game)
        if current:
            backup = self.backup_dir / entry.key / f"{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_bytes(self._pack(current))
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                target = self._target(member.name, drive_c, install, user)
                if target is None or not member.isfile():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                partial = target.with_name(f".{target.name}.gamecask-part")
                with tar.extractfile(member) as source:
                    partial.write_bytes(source.read())
                os.utime(partial, (member.mtime, member.mtime))
                partial.replace(target)
        self.link(game, entry.key)
        self._remember_sync(entry.key, version, self._hash(self.save_files(game)))

    @staticmethod
    def _target(name: str, drive_c: Path, install: Path, user: str) -> Path | None:
        """Where a file from the archive goes on this PC, or None if it would leave the Bottle."""
        parts = Path(name).parts
        if not parts or ".." in parts or Path(name).is_absolute():
            return None
        if parts[0] == "{game}":
            base, rest = install, parts[1:]
        elif parts[:2] == ("users", "{user}"):
            base, rest = drive_c / "users" / user, parts[2:]
        elif parts[0] in ("users", "ProgramData"):
            base, rest = drive_c, parts
        else:
            return None
        target = base.joinpath(*rest)
        inside = target.resolve().is_relative_to(drive_c.resolve()) or target.resolve().is_relative_to(install.resolve())
        return target if inside and rest else None

    def delete_from_cloud(self, key: str) -> None:
        with self.locked():
            for path in self.store.list(f"saves/{key}"):
                self.store.delete(path)
            state = self._read(self.state_file)
            state.get("synced", {}).pop(key, None)
            state["keys"] = {g: k for g, k in state.get("keys", {}).items() if k != key}
            self._write(self.state_file, state)

    def download_copy(self, key: str, version_file: str, folder: Path) -> Path:
        data = self.store.read(f"saves/{key}/{version_file}")
        if data is None:
            raise SyncError("The saves could not be downloaded.")
        target = folder / f"{key}-{version_file}"
        target.write_bytes(data)
        return target
