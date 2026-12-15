"""SteamGridDB v2 API artwork search & automatic `config/grid/` downloader."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote
import warnings

# Suppress benign urllib3/chardet version mismatch warning on bleeding-edge Fedora Python 3.14
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import requests


STEAMGRIDDB_API_BASE = "https://www.steamgriddb.com/api/v2"


class SteamGridDBError(RuntimeError):
    """Raised when SteamGridDB authentication or API lookup fails."""


@dataclass
class ArtworkBundle:
    """Paths of downloaded artwork assets in `~/.local/share/Steam/userdata/<id>/config/grid/`."""

    sgdb_game_id: int = 0
    sgdb_game_name: str = ""
    vertical_cover: str = ""    # <appid>p.png
    horizontal_grid: str = ""   # <appid>.png
    hero_banner: str = ""       # <appid>_hero.png
    game_logo: str = ""         # <appid>_logo.png


class SteamGridDBClient:
    """Client for searching games and downloading Steam Grid artwork from SteamGridDB."""

    def __init__(self, api_key: str, timeout: int = 20) -> None:
        self.api_key = api_key.strip()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise SteamGridDBError("No SteamGridDB API key configured in Settings.")
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "FitGirl-Bottles-Manager/1.0 (Fedora Linux; GTK4)",
        }

    def _get_json(self, endpoint: str, params: dict[str, str] | None = None) -> dict:
        url = f"{STEAMGRIDDB_API_BASE}{endpoint}"
        resp = requests.get(url, headers=self._headers(), params=params, timeout=self.timeout)
        if resp.status_code == 401:
            raise SteamGridDBError("Invalid SteamGridDB API key (HTTP 401 Unauthorized).")
        if resp.status_code >= 400:
            raise SteamGridDBError(f"SteamGridDB HTTP {resp.status_code} on {endpoint}")
        payload = resp.json()
        if not isinstance(payload, dict) or not payload.get("success", False):
            errors = payload.get("errors") if isinstance(payload, dict) else None
            raise SteamGridDBError(f"SteamGridDB API error: {errors or endpoint}")
        return payload

    def verify_api_key(self) -> bool:
        """Test whether the configured SteamGridDB API key is valid."""
        payload = self._get_json("/search/autocomplete/Portal")
        return bool(payload.get("success"))

    def search_game(self, cleaned_title: str) -> tuple[int, str] | None:
        """Search SteamGridDB by cleaned game title and return `(game_id, matched_name)`."""
        encoded = quote(cleaned_title.strip(), safe="")
        if not encoded:
            return None
        payload = self._get_json(f"/search/autocomplete/{encoded}")
        results = payload.get("data") or []
        if not results:
            return None

        target_lower = cleaned_title.strip().lower()
        for item in results:
            if str(item.get("name", "")).strip().lower() == target_lower:
                return int(item["id"]), str(item["name"])

        first = results[0]
        return int(first["id"]), str(first.get("name", cleaned_title))

    def _pick_best_image_url(
        self,
        endpoint: str,
        params: dict[str, str] | None = None,
    ) -> str | None:
        try:
            payload = self._get_json(endpoint, params=params)
        except SteamGridDBError:
            return None
        items = payload.get("data") or []
        if not items:
            return None

        # Prefer static PNG/JPEG assets with high community score and non-NSFW/non-epilepsy flags
        safe_items = [
            it
            for it in items
            if isinstance(it, dict)
            and not it.get("nsfw", False)
            and not it.get("epilepsy", False)
            and it.get("url")
        ]
        pool = safe_items or [it for it in items if isinstance(it, dict) and it.get("url")]
        if not pool:
            return None

        def _rank(item: dict) -> tuple[int, int]:
            mime = str(item.get("mime", "")).lower()
            is_png_or_jpg = 1 if ("png" in mime or "jpeg" in mime or "jpg" in mime) else 0
            score = int(item.get("score", 0)) + int(item.get("upvotes", 0))
            return (is_png_or_jpg, score)

        pool.sort(key=_rank, reverse=True)
        return str(pool[0]["url"])

    def _download_file(self, url: str, dest: Path) -> bool:
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "FitGirl-Bottles-Manager/1.0"},
                timeout=self.timeout,
            )
            if resp.status_code != 200 or not resp.content:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(resp.content)
            tmp.replace(dest)
            return True
        except Exception:
            return False

    def download_all_artwork(
        self,
        *,
        cleaned_title: str,
        appid_32: int,
        grid_dir: Path,
        on_status: Callable[[str], None] | None = None,
    ) -> ArtworkBundle:
        """Search SteamGridDB and save all four Steam Grid artwork files into `grid_dir`:
          - Vertical cover: `<appid_32>p.png`
          - Horizontal grid: `<appid_32>.png`
          - Hero banner: `<appid_32>_hero.png`
          - Game logo: `<appid_32>_logo.png`
        """
        bundle = ArtworkBundle()
        if not self.api_key:
            return bundle

        if on_status:
            on_status(f"Searching SteamGridDB for '{cleaned_title}'…")

        match = self.search_game(cleaned_title)
        if not match:
            return bundle

        game_id, matched_name = match
        bundle.sgdb_game_id = game_id
        bundle.sgdb_game_name = matched_name
        grid_dir.mkdir(parents=True, exist_ok=True)

        # 1. Vertical cover grid (<appid>p.png)
        if on_status:
            on_status(f"Downloading vertical cover art for '{matched_name}'…")
        vert_url = self._pick_best_image_url(
            f"/grids/game/{game_id}",
            params={"dimensions": "600x900", "types": "static"},
        ) or self._pick_best_image_url(f"/grids/game/{game_id}", params={"types": "static"})
        if vert_url:
            vert_dest = grid_dir / f"{appid_32}p.png"
            if self._download_file(vert_url, vert_dest):
                bundle.vertical_cover = str(vert_dest)

        # 2. Horizontal grid (<appid>.png)
        if on_status:
            on_status(f"Downloading horizontal grid for '{matched_name}'…")
        horiz_url = self._pick_best_image_url(
            f"/grids/game/{game_id}",
            params={"dimensions": "920x430,460x215", "types": "static"},
        )
        if horiz_url:
            horiz_dest = grid_dir / f"{appid_32}.png"
            if self._download_file(horiz_url, horiz_dest):
                bundle.horizontal_grid = str(horiz_dest)

        # 3. Hero banner (<appid>_hero.png)
        if on_status:
            on_status(f"Downloading hero banner for '{matched_name}'…")
        hero_url = self._pick_best_image_url(
            f"/heroes/game/{game_id}",
            params={"types": "static"},
        )
        if hero_url:
            hero_dest = grid_dir / f"{appid_32}_hero.png"
            if self._download_file(hero_url, hero_dest):
                bundle.hero_banner = str(hero_dest)

        # 4. Game logo (<appid>_logo.png)
        if on_status:
            on_status(f"Downloading transparent logo for '{matched_name}'…")
        logo_url = self._pick_best_image_url(
            f"/logos/game/{game_id}",
            params={"types": "static"},
        )
        if logo_url:
            logo_dest = grid_dir / f"{appid_32}_logo.png"
            if self._download_file(logo_url, logo_dest):
                bundle.game_logo = str(logo_dest)

        return bundle


def delete_grid_artwork(grid_dir: Path, appid_32: int) -> list[Path]:
    """Delete all matching `<appid_32>*` artwork files in `config/grid/`."""
    removed: list[Path] = []
    if not grid_dir.is_dir() or not appid_32:
        return removed

    patterns = (
        f"{appid_32}p.*",
        f"{appid_32}.*",
        f"{appid_32}_hero.*",
        f"{appid_32}_logo.*",
        f"{appid_32}_icon.*",
    )
    for pat in patterns:
        for file_path in grid_dir.glob(pat):
            if file_path.is_file() or file_path.is_symlink():
                file_path.unlink(missing_ok=True)
                removed.append(file_path)
    return removed
