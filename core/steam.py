"""Steam userdata discovery, deterministic Non-Steam AppID math, and `shortcuts.vdf` integration."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from typing import Any
import zlib

from core.bottles import BottlesBackendInfo
from core.models import LaunchPolicy
from core.vdf_compat import (
    atomic_write_bytes,
    binary_dumps,
    binary_loads,
    create_bak_backup,
    text_loads,
    to_signed_int32,
    to_unsigned_uint32,
)


class SteamError(RuntimeError):
    """Raised when Steam userdata or `shortcuts.vdf` cannot be resolved or updated."""


@dataclass(frozen=True)
class SteamAccount:
    """Represents a local Steam user directory under `userdata/<steam_id>`."""

    user_id: str
    persona_name: str
    userdata_dir: Path

    @property
    def config_dir(self) -> Path:
        return self.userdata_dir / "config"

    @property
    def shortcuts_vdf_path(self) -> Path:
        return self.config_dir / "shortcuts.vdf"

    @property
    def localconfig_vdf_path(self) -> Path:
        return self.config_dir / "localconfig.vdf"

    @property
    def grid_dir(self) -> Path:
        return self.config_dir / "grid"

    @property
    def display_label(self) -> str:
        if self.persona_name:
            return f"{self.persona_name} ({self.user_id})"
        return self.user_id


@dataclass(frozen=True)
class ShortcutLaunchSpec:
    """Resolved `Exe`, `StartDir`, and `LaunchOptions` written into `shortcuts.vdf`."""

    exe: str
    start_dir: str
    launch_options: str
    appid_32: int
    appid_64: int


def compute_non_steam_appids(shortcut_exe: str, app_name: str) -> tuple[int, int]:
    """Compute Steam's deterministic 32-bit unsigned shortcut AppID and 64-bit GameID.

    Formula verified against Valve's `CGameID` (`k_EGameIDTypeShortcut = 2`):
      - `appid_32 = (CRC32(Exe + AppName) & 0xFFFFFFFF) | 0x80000000`
        Used in `shortcuts.vdf` (`appid`), `config/grid/<appid>*` artwork filenames,
        and `localconfig.vdf` app keys.
      - `appid_64 = (appid_32 << 32) | 0x02000000`
        Used in `steam://rungameid/<appid_64>` so Steam Overlay and Steam Input hook.
    """
    seed = f"{shortcut_exe}{app_name}".encode("utf-8")
    crc = zlib.crc32(seed) & 0xFFFFFFFF
    appid_32 = crc | 0x80000000
    appid_64 = (appid_32 << 32) | 0x02000000
    return appid_32, appid_64


def replace_path_prefixes(text: str, paths: dict[str, str]) -> str:
    """Replace whole folder paths in `text`, leaving names that merely start the same alone."""
    for old, new in paths.items():
        text = re.sub(re.escape(old) + r"""(?=$|[/"'\n])""", lambda _m: new, text)
    return text


class SteamManager:
    """Manages Steam path detection, Non-Steam shortcuts, and `steam://rungameid` launching."""

    CANDIDATE_STEAM_ROOTS: tuple[Path, ...] = (
        Path.home() / ".local" / "share" / "Steam",
        Path.home() / ".steam" / "steam",
        Path.home() / ".steam" / "root",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
    )

    def __init__(self, configured_steam_dir: str = "", configured_user_id: str = "") -> None:
        self.configured_steam_dir = configured_steam_dir.strip()
        self.configured_user_id = configured_user_id.strip()

    def detect_steam_dir(self) -> Path:
        """Locate the active Steam root directory on Fedora Linux."""
        if self.configured_steam_dir:
            custom = Path(os.path.expanduser(self.configured_steam_dir)).resolve()
            if (custom / "userdata").is_dir():
                return custom

        for cand in self.CANDIDATE_STEAM_ROOTS:
            if (cand / "userdata").is_dir():
                return cand.resolve()

        # Default canonical path so directories can still be initialized cleanly
        return (Path.home() / ".local" / "share" / "Steam").resolve()

    def list_accounts(self, steam_dir: Path | None = None) -> list[SteamAccount]:
        """Discover all valid user accounts under `<steam_dir>/userdata/<steam_id>`."""
        root = steam_dir or self.detect_steam_dir()
        userdata = root / "userdata"
        if not userdata.is_dir():
            return []

        accounts: list[tuple[float, SteamAccount]] = []
        for entry in userdata.iterdir():
            if not entry.is_dir() or not entry.name.isdigit() or entry.name == "0":
                continue
            persona = self._read_persona_name(entry / "config" / "localconfig.vdf")
            mtime = 0.0
            for probe in (entry / "config" / "localconfig.vdf", entry / "config" / "shortcuts.vdf"):
                if probe.is_file():
                    mtime = max(mtime, probe.stat().st_mtime)
            accounts.append(
                (
                    mtime,
                    SteamAccount(
                        user_id=entry.name,
                        persona_name=persona,
                        userdata_dir=entry,
                    ),
                )
            )

        # Most recently active Steam account first
        accounts.sort(key=lambda pair: pair[0], reverse=True)
        return [acc for _, acc in accounts]

    @staticmethod
    def _read_persona_name(localconfig_path: Path) -> str:
        if not localconfig_path.is_file():
            return ""
        try:
            parsed = text_loads(localconfig_path.read_text(encoding="utf-8", errors="replace"))
            store = parsed.get("UserLocalConfigStore") or parsed.get("userlocalconfigstore") or {}
            friends = store.get("friends") or store.get("Friends") or {}
            name = friends.get("PersonaName") or friends.get("personaname") or ""
            return str(name).strip()
        except Exception:
            return ""

    def resolve_account(self, steam_dir: Path | None = None) -> SteamAccount:
        """Return the configured SteamAccount or the primary detected account."""
        root = steam_dir or self.detect_steam_dir()
        accounts = self.list_accounts(root)
        if self.configured_user_id:
            for acc in accounts:
                if acc.user_id == self.configured_user_id:
                    return acc
            custom_ud = root / "userdata" / self.configured_user_id
            return SteamAccount(
                user_id=self.configured_user_id,
                persona_name="",
                userdata_dir=custom_ud,
            )
        if accounts:
            return accounts[0]
        raise SteamError(
            f"No Steam user profile found under {root / 'userdata'}. "
            "Log into Steam once or choose your Steam directory in Settings."
        )

    # ------------------------------------------------------------------
    # Launch Command Construction
    # ------------------------------------------------------------------

    def _find_steam_proton(self, steam_dir: Path) -> Path | None:
        common = steam_dir / "steamapps" / "common"
        if not common.is_dir():
            return None
        preferred = [
            common / "Proton - Experimental" / "proton",
            *sorted(common.glob("Proton */proton"), reverse=True),
        ]
        for cand in preferred:
            if cand.is_file():
                return cand
        return None

    def build_shortcut_launch_spec(
        self,
        *,
        app_name: str,
        bottle_name: str,
        bottle_path: Path,
        game_exe: Path,
        backend: BottlesBackendInfo,
        launch_policy: LaunchPolicy,
        wrapper_script_path: Path | None = None,
        steam_dir: Path | None = None,
    ) -> ShortcutLaunchSpec:
        """Build clean `Exe`, `StartDir`, and `LaunchOptions` for `shortcuts.vdf`."""
        exe_parent = str(game_exe.parent) + "/"
        quoted_start_dir = f'"{exe_parent}"'

        if wrapper_script_path is not None:
            shortcut_exe = f'"{wrapper_script_path}"'
            launch_options = ""
        elif launch_policy == LaunchPolicy.UMU_PROTON:
            umu_bin = shutil.which("umu-run")
            root = steam_dir or self.detect_steam_dir()
            proton_bin = self._find_steam_proton(root)
            if umu_bin:
                shortcut_exe = f'"{umu_bin}"'
                launch_options = (
                    f'WINEPREFIX={shlex.quote(str(bottle_path))} GAMEID=umu-default '
                    f'%command% {shlex.quote(str(game_exe))}'
                )
            elif proton_bin:
                shortcut_exe = f'"{proton_bin}"'
                launch_options = (
                    f'STEAM_COMPAT_CLIENT_INSTALL_PATH={shlex.quote(str(root))} '
                    f'STEAM_COMPAT_DATA_PATH={shlex.quote(str(bottle_path))} '
                    f'WINEPREFIX={shlex.quote(str(bottle_path))} '
                    f'%command% run {shlex.quote(str(game_exe))}'
                )
            else:
                # Fallback to bottles-cli if neither umu-run nor Proton is installed
                shortcut_exe, launch_options = self._bottles_cli_target(
                    bottle_name, game_exe, backend
                )
        else:
            shortcut_exe, launch_options = self._bottles_cli_target(
                bottle_name, game_exe, backend
            )

        appid_32, appid_64 = compute_non_steam_appids(shortcut_exe, app_name)
        return ShortcutLaunchSpec(
            exe=shortcut_exe,
            start_dir=quoted_start_dir,
            launch_options=launch_options,
            appid_32=appid_32,
            appid_64=appid_64,
        )

    @staticmethod
    def _bottles_cli_target(
        bottle_name: str,
        game_exe: Path,
        backend: BottlesBackendInfo,
    ) -> tuple[str, str]:
        if backend.is_flatpak:
            flatpak_bin = backend.base_cmd[0]
            return (
                f'"{flatpak_bin}"',
                (
                    f'run --filesystem={shlex.quote(str(game_exe.parent))}:rw '
                    f'--command=bottles-cli com.usebottles.bottles '
                    f'run -b "{bottle_name}" -e "{game_exe}"'
                ),
            )
        cli_bin = backend.base_cmd[0]
        return (
            f'"{cli_bin}"',
            f'run -b "{bottle_name}" -e "{game_exe}"',
        )

    # ------------------------------------------------------------------
    # Binary `shortcuts.vdf` Read / Backup / Upsert / Remove
    # ------------------------------------------------------------------

    def load_shortcuts(self, shortcuts_path: Path) -> dict[str, dict[str, Any]]:
        """Read `shortcuts.vdf` and return the inner `shortcuts` mapping (`{"0": {...}, ...}`)."""
        if not shortcuts_path.is_file():
            return {}
        raw = shortcuts_path.read_bytes()
        if not raw:
            return {}
        parsed = binary_loads(raw)
        shortcuts = parsed.get("shortcuts")
        if shortcuts is None:
            # Handle case variation
            for k, v in parsed.items():
                if k.lower() == "shortcuts" and isinstance(v, dict):
                    shortcuts = v
                    break
        return dict(shortcuts) if isinstance(shortcuts, dict) else {}

    def upsert_non_steam_shortcut(
        self,
        *,
        account: SteamAccount,
        app_name: str,
        launch_spec: ShortcutLaunchSpec,
        icon_path: str = "",
        tags: list[str] | None = None,
        backup: bool = True,
        replaces_appid: int = 0,
    ) -> tuple[int, int, Path]:
        """Add or update a Non-Steam shortcut in `shortcuts.vdf` (creating `.bak` backup first).

        Returns `(appid_32, appid_64, shortcuts_vdf_path)`.
        """
        shortcuts_path = account.shortcuts_vdf_path
        shortcuts_path.parent.mkdir(parents=True, exist_ok=True)

        # `backup=False` is for a follow-up write, so the .bak keeps the original contents
        if backup:
            create_bak_backup(shortcuts_path)

        existing = self.load_shortcuts(shortcuts_path)
        entries: list[dict[str, Any]] = [
            v for _, v in sorted(existing.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999999)
            if isinstance(v, dict)
        ]

        tag_list = tags if tags is not None else ["GameCask", "Bottles"]
        tags_dict = {str(i): t for i, t in enumerate(tag_list)}

        new_entry: dict[str, Any] = {
            "appid": to_signed_int32(launch_spec.appid_32),
            "AppName": app_name,
            "Exe": launch_spec.exe,
            "StartDir": launch_spec.start_dir,
            "icon": icon_path,
            "ShortcutPath": "",
            "LaunchOptions": launch_spec.launch_options,
            "IsHidden": 0,
            "AllowDesktopConfig": 1,
            "AllowOverlay": 1,
            "OpenVR": 0,
            "Devkit": 0,
            "DevkitGameID": "",
            "DevkitOverrideAppID": 0,
            "LastPlayTime": 0,
            "FlatpakAppID": "",
            "sortas": "",
            "tags": tags_dict,
        }

        # Replace existing entry matching AppName or unsigned appid_32
        replaced = False
        for idx, item in enumerate(entries):
            existing_appid = to_unsigned_uint32(int(item.get("appid", 0)))
            existing_name = str(item.get("AppName") or item.get("appname") or "")
            if existing_appid in (launch_spec.appid_32, replaces_appid or launch_spec.appid_32) or existing_name.lower() == app_name.lower():
                # Preserve LastPlayTime and existing custom tags
                new_entry["LastPlayTime"] = int(item.get("LastPlayTime", 0))
                entries[idx] = new_entry
                replaced = True
                break

        if not replaced:
            entries.append(new_entry)

        reindexed = {"shortcuts": {str(i): entry for i, entry in enumerate(entries)}}
        atomic_write_bytes(shortcuts_path, binary_dumps(reindexed))
        return launch_spec.appid_32, launch_spec.appid_64, shortcuts_path

    def replace_paths(self, account: SteamAccount, paths: dict[str, str], *, dry_run: bool = False) -> bool:
        """Point shortcuts at moved folders. They keep their AppID, so artwork and settings stay.

        Returns whether any shortcut uses one of the old paths.
        """
        shortcuts = self.load_shortcuts(account.shortcuts_vdf_path)
        changed = False
        for item in shortcuts.values():
            for key, value in item.items():
                if isinstance(value, str):
                    updated = replace_path_prefixes(value, paths)
                    if updated != value:
                        item[key] = updated
                        changed = True
        if changed and not dry_run:
            create_bak_backup(account.shortcuts_vdf_path)
            atomic_write_bytes(account.shortcuts_vdf_path, binary_dumps({"shortcuts": shortcuts}))
        return changed

    def remove_non_steam_shortcut(
        self,
        *,
        account: SteamAccount,
        appid_32: int,
        app_name: str = "",
    ) -> bool:
        """Remove a Non-Steam shortcut from `shortcuts.vdf` (creating `.bak` backup first)."""
        shortcuts_path = account.shortcuts_vdf_path
        if not shortcuts_path.is_file():
            return False

        create_bak_backup(shortcuts_path)
        existing = self.load_shortcuts(shortcuts_path)
        kept: list[dict[str, Any]] = []
        removed = False

        for _, item in sorted(
            existing.items(),
            key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999999,
        ):
            if not isinstance(item, dict):
                continue
            item_appid = to_unsigned_uint32(int(item.get("appid", 0)))
            item_name = str(item.get("AppName") or item.get("appname") or "")
            if item_appid == to_unsigned_uint32(appid_32) or (
                app_name and item_name.lower() == app_name.lower()
            ):
                removed = True
                continue
            kept.append(item)

        if removed:
            reindexed = {"shortcuts": {str(i): entry for i, entry in enumerate(kept)}}
            atomic_write_bytes(shortcuts_path, binary_dumps(reindexed))
        return removed

    @staticmethod
    def is_steam_running() -> bool:
        proc = subprocess.run(["pgrep", "-x", "steam"], capture_output=True, check=False)
        return proc.returncode == 0

    @classmethod
    def close_steam_gracefully(cls, timeout_seconds: float = 15.0) -> bool:
        """Gracefully shut down Steam before editing `shortcuts.vdf` / `localconfig.vdf`.

        Returns True if Steam was running (and was closed), False if Steam was not running.
        """
        if not cls.is_steam_running():
            return False

        steam_bin = shutil.which("steam")
        if steam_bin:
            subprocess.Popen(
                [steam_bin, "-shutdown"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if not cls.is_steam_running():
                # Brief pause so Steam finishes flushing any closing file handles
                time.sleep(0.5)
                return True
            time.sleep(0.4)

        # Fallback SIGTERM if `steam -shutdown` hung
        subprocess.run(["pkill", "-TERM", "-x", "steam"], capture_output=True, check=False)
        term_deadline = time.monotonic() + 5.0
        while time.monotonic() < term_deadline:
            if not cls.is_steam_running():
                time.sleep(0.4)
                return True
            time.sleep(0.3)

        return True

    @staticmethod
    def relaunch_steam(minimized: bool = False) -> None:
        """Start Steam in the background after `shortcuts.vdf` and controller edits complete."""
        steam_bin = shutil.which("steam")
        if not steam_bin:
            return
        args = [steam_bin, "-silent"] if minimized else [steam_bin]
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    @staticmethod
    def launch_via_steam(appid_64: int) -> None:
        """Launch the Non-Steam game through Steam (`steam://rungameid/<64bit_appid>`)
        so Steam Input (L4/L5/R4/R5 paddles) and Steam Overlay are active.
        """
        uri = f"steam://rungameid/{appid_64}"
        xdg = shutil.which("xdg-open")
        steam_bin = shutil.which("steam")
        if xdg:
            subprocess.Popen(
                [xdg, uri],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif steam_bin:
            subprocess.Popen(
                [steam_bin, uri],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            raise SteamError("Could not find `xdg-open` or `steam` to open " + uri)
