"""Persistent configuration and game library state management."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Callable

from core.models import AppSettings, InstalledGame

APP_SLUG = "gamecask"


def _xdg_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / APP_SLUG


def _xdg_data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / APP_SLUG


def _xdg_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / APP_SLUG


class ConfigManager:
    """Thread-safe manager for AppSettings and the InstalledGame library."""

    def __init__(
        self,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.config_dir = Path(config_dir) if config_dir else _xdg_config_dir()
        self.data_dir = Path(data_dir) if data_dir else _xdg_data_dir()
        self.state_dir = Path(state_dir) if state_dir else _xdg_state_dir()

        self.settings_path = self.config_dir / "settings.json"
        self.library_path = self.data_dir / "library.json"
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self.load_warnings: list[str] = []

        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self.settings: AppSettings = self._load_settings()
        self.games: list[InstalledGame] = self._load_library()

    def add_listener(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:
                pass

    def _atomic_write_json(self, path: Path, payload: object, mode: int = 0o644) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def _set_aside_unreadable(self, path: Path) -> None:
        """Keep a copy of a file that could not be read, so the next save cannot destroy it."""
        copy = path.with_name(f"{path.name}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, copy)
        self.load_warnings.append(f"{path.name} could not be read. A copy was kept at {copy}")

    def _load_settings(self) -> AppSettings:
        if not self.settings_path.is_file():
            return AppSettings()
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return AppSettings.from_dict(data)
        except (ValueError, TypeError):
            pass
        self._set_aside_unreadable(self.settings_path)
        return AppSettings()

    def save_settings(self, settings: AppSettings | None = None) -> None:
        with self._lock:
            if settings is not None:
                self.settings = settings
            # Restrict permissions to user-only since settings contain SteamGridDB API key
            self._atomic_write_json(self.settings_path, self.settings.to_dict(), mode=0o600)
        self._notify()

    def _load_library(self) -> list[InstalledGame]:
        if not self.library_path.is_file():
            return []
        try:
            raw = json.loads(self.library_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [InstalledGame.from_dict(item) for item in raw if isinstance(item, dict)]
        except (ValueError, TypeError):
            pass
        self._set_aside_unreadable(self.library_path)
        return []

    def save_library(self) -> None:
        with self._lock:
            payload = [g.to_dict() for g in self.games]
            self._atomic_write_json(self.library_path, payload, mode=0o644)
        self._notify()

    def upsert_game(self, game: InstalledGame) -> None:
        with self._lock:
            for idx, existing in enumerate(self.games):
                # One Bottle can hold several imported games, so its name alone is not enough
                if existing.id == game.id or (
                    existing.bottle_name
                    and (existing.bottle_name, existing.exe_path) == (game.bottle_name, game.exe_path)
                ):
                    self.games[idx] = game
                    break
            else:
                self.games.insert(0, game)
            self.save_library()

    def remove_game(self, game_id: str) -> InstalledGame | None:
        with self._lock:
            for idx, existing in enumerate(self.games):
                if existing.id == game_id:
                    removed = self.games.pop(idx)
                    self.save_library()
                    return removed
        return None

    def get_game(self, game_id: str) -> InstalledGame | None:
        with self._lock:
            for g in self.games:
                if g.id == game_id:
                    return g
        return None
