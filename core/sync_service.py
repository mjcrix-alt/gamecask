"""Background save syncing: runs as a systemd user service while the user is logged in.

It watches GameCask's games. When one closes, it learns which files the game wrote, then
uploads its saves. Every few minutes, and at start-up, it brings down newer saves from other PCs.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

from core.cloud import DriveStore
from core.config import ConfigManager
from core.save_locations import learn, snapshot, user_folder
from core.savesync import SaveConflict, SaveSync

SERVICE_NAME = "gamecask-sync.service"
CHECK_SECONDS = 15
FULL_SYNC_SECONDS = 600


def _notify(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "GameCask", "-i", "io.github.mjcrix.GameCask", title, body], check=False)


def run() -> None:
    running: dict[str, dict[str, float]] = {}
    next_full_sync = 0.0
    warned: set[str] = set()
    while True:
        config = ConfigManager()
        store = DriveStore(config.config_dir, config.data_dir)
        if config.settings.background_save_sync and store.signed_in:
            sync = SaveSync(config, store)
            for game in config.games:
                try:
                    drive_c = sync.drive_c(game)
                    if not drive_c.is_dir():
                        continue
                    if sync.is_running(game):
                        running.setdefault(game.id, snapshot(drive_c))
                    elif game.id in running:
                        before = running.pop(game.id)
                        time.sleep(10)  # Let the game finish writing
                        learned = learn(before, snapshot(drive_c), user_folder(drive_c))
                        if learned:
                            sync.add_learned(game, learned)
                        sync.sync(game)
                except SaveConflict as exc:
                    if game.id not in warned:
                        warned.add(game.id)
                        _notify("Choose which saves to keep", f"{exc} Open GameCask's Saves tab to choose.")
                except Exception as exc:
                    print(f"{game.title}: {exc}", file=sys.stderr, flush=True)
            if time.time() >= next_full_sync:
                next_full_sync = time.time() + FULL_SYNC_SECONDS
                for game in config.games:
                    if game.id in running:
                        continue
                    try:
                        sync.sync(game)
                    except SaveConflict as exc:
                        if game.id not in warned:
                            warned.add(game.id)
                            _notify("Choose which saves to keep", f"{exc} Open GameCask's Saves tab to choose.")
                    except Exception as exc:
                        print(f"{game.title}: {exc}", file=sys.stderr, flush=True)
        time.sleep(CHECK_SECONDS)


def _unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / SERVICE_NAME


def install(main_py: Path) -> None:
    """Start the service now and at every login."""
    unit = _unit_path()
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(
        "[Unit]\nDescription=GameCask save sync\nAfter=network-online.target\n\n"
        f"[Service]\nExecStart={sys.executable} {main_py} --sync-service\nRestart=on-failure\n"
        "RestartSec=30\nNice=10\n\n[Install]\nWantedBy=default.target\n"
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", SERVICE_NAME], check=True)


def uninstall() -> None:
    subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE_NAME], check=False)
    _unit_path().unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)


def is_installed() -> bool:
    return _unit_path().is_file()
