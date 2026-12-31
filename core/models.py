"""Data models and title sanitization utilities."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
import os
import re
from typing import Any, Self
import uuid


class _Record:
    """A dataclass that is saved as JSON. Keys from other versions of GameCask are ignored."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)  # type: ignore[call-overload]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})  # type: ignore[arg-type]


class InstallMode(str, Enum):
    HEADLESS = "headless"
    MANUAL_VDESKTOP = "manual"


class LaunchPolicy(str, Enum):
    AUTO_WRAPPER = "auto_wrapper"      # Auto-apply keep-alive wrapper when needed (UE Shipping, launchers, Bottles)
    ALWAYS_WRAPPER = "always_wrapper"  # Always generate Steam process-tracking + fresh wineserver wrapper
    BOTTLES_CLI = "bottles_cli"        # Direct bottles-cli run -b <Bottle> -e <Exe>
    UMU_PROTON = "umu_proton"          # Direct umu-run / Proton against Bottle prefix


# vcredist2022 is Microsoft's unified 2015-2022 runtime (supersedes 2015 & 2019).
DEFAULT_BASELINE_DEPS: list[str] = [
    "vcredist2022",
]


def clean_game_title(raw_name: str) -> str:
    """Clean an installer folder name into a canonical game title.

    Examples:
        "Cyberpunk 2077 [GOG]" -> "Cyberpunk 2077"
        "Silent.Hill.2.v1.04.MULTi14" -> "Silent Hill 2"
        "ELDEN RING (v1.12 + DLCs, MULTi14)" -> "ELDEN RING"
    """
    name = raw_name.strip()
    if not name:
        return "Unknown Game"

    # Remove bracketed tags like [Repack, Selective Download - from 32 GB]
    name = re.sub(r"\[[^\]]*\]", " ", name)

    # Remove parenthesized blocks containing repack/version/multi/dlc metadata
    name = re.sub(
        r"\((?:[^)]*\b(?:repack|multi\d*|v?\d+\.\d+|build\s*\d+|dlc|bonus|selective|ost|update|hotfix|edition\s*v\d)[^)]*)\)",
        " ",
        name,
        flags=re.IGNORECASE,
    )

    # Strip scene version suffixes before converting dot separators (e.g. `.v1.04.MULTi14-Repack`)
    name = re.sub(
        r"(?:[\s._-]+)\bv\d+(?:\.\d+){1,4}[a-z]?\b.*$",
        "",
        name,
        flags=re.IGNORECASE,
    )

    # Replace dots or underscores with spaces when the folder name uses scene style
    if " " not in name and ("." in name or "_" in name):
        name = re.sub(r"[._]+", " ", name)
    else:
        name = name.replace("_", " ")

    # Strip trailing "- <name> Repack" / Repack / MULTi / version suffixes
    name = re.sub(
        r"(?:\s+[-–—]\s+\w+\s+repack\b|[-–—:\s]*\b(?:repack|selective\s*download.*|multi\d+.*)\b).*$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    name = re.sub(
        r"\s+\bv\d+(?:[.\s]\d+){1,4}[a-z]?\b.*$",
        "",
        name,
        flags=re.IGNORECASE,
    )

    # Collapse whitespace and trim trailing punctuation
    name = re.sub(r"\s+", " ", name).strip(" -–—._:")
    return name or "Unknown Game"


def sanitize_bottle_name(title: str) -> str:
    """Convert a cleaned game title into an isolated, filesystem-safe Bottle name.

    Matches Bottles' own path sanitization rules (alphanumeric, spaces/hyphens)
    so Bottle Name and Bottle directory align predictably.
    """
    cleaned = clean_game_title(title)
    # Remove characters invalid in Windows/Wine/Bottles filenames
    safe = re.sub(r'[<>:"/\\|?*\'`!@#$%^&+=~]', "", cleaned)
    safe = re.sub(r"\s+", " ", safe).strip(" .-")
    return safe or "Game"


def sanitize_windows_dir_name(title: str) -> str:
    """Return a clean folder name suitable for C:\\Games\\<GameName>."""
    safe = re.sub(r'[<>:"/\\|?*]', "", title)
    safe = re.sub(r"\s+", " ", safe).strip(" .")
    return safe or "Game"


def slugify_game_name(title: str) -> str:
    """Return a lowercase hyphenated slug for launcher scripts and log files."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug or "game"


@dataclass
class ExeCandidate:
    """Represents a candidate game executable discovered inside the Bottle prefix."""

    path: str
    rel_path: str
    size_bytes: int
    score: int
    notes: str = ""
    launch_args: str = ""


@dataclass
class WrapperAnalysis:
    """Analysis result determining whether the Steam process-tracking wrapper is needed."""

    needs_wrapper: bool
    reason: str
    primary_exe: str
    launch_exe: str
    game_pattern: str = ""
    has_unreal_shipping: bool = False
    has_launcher_stub: bool = False
    launcher_pattern: str = ""


@dataclass
class InstallRequest:
    """Parameters selected by the user for installing a game."""

    repack_dir: str
    setup_exe: str
    game_title: str
    bottle_name: str
    mode: InstallMode = InstallMode.HEADLESS
    launch_policy: LaunchPolicy = LaunchPolicy.AUTO_WRAPPER
    install_subdir_name: str = ""
    download_artwork: bool = True
    configure_controller: bool = True
    strip_overlay_preload: bool = False
    limit_installer_ram: bool = True
    max_cores: int = 0  # 0 means no limit
    max_memory_gb: int = 0  # 0 means no limit
    delete_repack: bool = False  # After a successful install
    drive_root: str = ""  # Mount point to install to; empty means the normal Bottles folder

    def __post_init__(self) -> None:
        if not self.install_subdir_name:
            self.install_subdir_name = sanitize_windows_dir_name(self.game_title)


@dataclass
class InstalledGame(_Record):
    """Persistent record of a game installed and managed by the application."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    title: str = ""
    bottle_name: str = ""
    bottle_path: str = ""
    install_dir: str = ""
    exe_path: str = ""
    launch_args: str = ""
    shortcut_exe: str = ""
    wrapper_script_path: str = ""
    wrapper_applied: bool = False
    wrapper_reason: str = ""
    strip_overlay_preload: bool = False
    launch_policy: str = LaunchPolicy.AUTO_WRAPPER.value
    appid_32: int = 0
    appid_64: int = 0
    steam_user_id: str = ""
    cover_vertical_path: str = ""
    cover_horizontal_path: str = ""
    hero_path: str = ""
    logo_path: str = ""
    controller_template_path: str = ""
    disk_usage_bytes: int = 0
    uses_own_shortcut: bool = False  # Imported with a Steam shortcut the user made
    display_mode: str = "auto"  # "auto", "wayland" or "x11": how the game is shown (core/display.py)
    installed_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


@dataclass
class AppSettings(_Record):
    """Application-wide user settings."""

    steamgriddb_api_key: str = ""
    bottles_backend: str = "auto"  # "auto" | "native" | "flatpak"
    steam_dir: str = ""            # Auto-detected if empty
    steam_user_id: str = ""        # Auto-detected if empty
    default_install_mode: str = InstallMode.HEADLESS.value
    launch_policy: str = LaunchPolicy.AUTO_WRAPPER.value
    apply_controller_layout: bool = True
    auto_restart_steam: bool = True
    block_quicksfv_headless: bool = True
    limit_installer_ram: bool = True
    limit_pc_usage: bool = True
    max_cores: int = 2
    max_memory_gb: int = 6
    virtual_desktop_res: str = "1280x720"
    baseline_dependencies: list[str] = field(
        default_factory=lambda: list(DEFAULT_BASELINE_DEPS)
    )
    auto_install_downloads: bool = True
    delete_repack_after_install: bool = False
    match_display: bool = True  # Set games up for the connected monitor (resolution, refresh, HDR)
    downloads_dir: str = os.path.expanduser("~/Downloads/GameCask")
    proxy_enabled: bool = False
    proxy_host: str = ""
    proxy_port: int = 1080
    proxy_username: str = ""
    proxy_password: str = ""
    pc_name: str = ""  # How this PC is named next to synced saves; the hostname if empty
    background_save_sync: bool = True
    check_for_updates: bool = True
    google_client_id: str = ""  # The user's own Google app for signing in to Drive
    google_client_secret: str = ""
