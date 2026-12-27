"""SteamGridDB v2 API artwork search & automatic `config/grid/` downloader."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
from pathlib import Path
from threading import Lock, local
from typing import Any, Callable
from urllib.parse import quote
import warnings

from core.models import clean_game_title, slugify_game_name

STEAMGRIDDB_API_BASE = "https://www.steamgriddb.com/api/v2"


# Artwork Steam shows: (ArtworkBundle field, filename suffix, API type, sizes to try in order)
_ASSETS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("vertical_cover", "p", "grids", ("600x900", "")),
    ("horizontal_grid", "", "grids", ("920x430,460x215",)),
    ("hero_banner", "_hero", "heroes", ("",)),
    ("game_logo", "_logo", "logos", ("",)),
)


class SteamGridDBError(RuntimeError):
    """Raised when SteamGridDB authentication or API lookup fails."""


@dataclass
class ArtworkBundle:
    """Paths of downloaded artwork assets in `~/.local/share/Steam/userdata/<id>/config/grid/`."""

    vertical_cover: str = ""    # <appid>p.png
    horizontal_grid: str = ""   # <appid>.png
    hero_banner: str = ""       # <appid>_hero.png
    game_logo: str = ""         # <appid>_logo.png


class SteamGridDBClient:
    """Client for searching games and downloading Steam Grid artwork from SteamGridDB."""

    def __init__(self, api_key: str, timeout: int = 20) -> None:
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._missing_covers: set[str] = set()  # slugs not to look up again this session
        self._cover_locks: dict[str, Lock] = {}
        self._thread = local()

    def _get(self, url: str, **kwargs: Any) -> Any:
        """GET `url`, reusing this thread's connection, which saves a TLS handshake each time."""
        if not hasattr(self._thread, "session"):
            # Imported here because it is slow to load and most sessions never need it
            with warnings.catch_warnings():
                # Benign urllib3/chardet version mismatch on Fedora's Python 3.14
                warnings.simplefilter("ignore")
                import requests
            self._thread.session = requests.Session()
        return self._thread.session.get(url, timeout=self.timeout, **kwargs)

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise SteamGridDBError("No SteamGridDB API key configured in Settings.")
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "GameCask/1.0 (Fedora Linux; GTK4)",
        }

    def _get_json(self, endpoint: str, params: dict[str, str] | None = None) -> dict:
        url = f"{STEAMGRIDDB_API_BASE}{endpoint}"
        resp = self._get(url, headers=self._headers(), params=params)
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
            resp = self._get(url, headers={"User-Agent": "GameCask/1.0"})
            if resp.status_code != 200 or not resp.content:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(resp.content)
            tmp.replace(dest)
            return True
        except Exception:
            return False

    def fetch_title_cover(self, raw_title: str, cache_dir: Path) -> Path | None:
        """The cached cover for a download's title, downloading it if needed. None if there is none.

        Never raises, and can be called from several threads. A title without a cover, or whose
        lookup failed, is not tried again by this client.
        """
        cleaned = clean_game_title(raw_title)
        slug = _cover_slug(cleaned)
        dest = cache_dir / f"{slug}.png"
        # Several releases of one game share a slug: let the first download it for the others
        with self._cover_locks.setdefault(slug, Lock()):
            try:
                if dest.is_file():
                    return dest
                if not self.api_key or slug in self._missing_covers:
                    return None
                if self._download_cover(cleaned, dest):
                    return dest
            except Exception:
                pass  # Covers are decoration: a failure only means there is none to show
            self._missing_covers.add(slug)
            return None

    def _download_cover(self, cleaned_title: str, dest: Path) -> bool:
        match = self.search_game(cleaned_title)
        if not match:
            return False
        endpoint = f"/grids/game/{match[0]}"
        url = self._pick_best_image_url(
            endpoint, params={"types": "static", "dimensions": "600x900"}
        ) or self._pick_best_image_url(endpoint, params={"types": "static"})
        return bool(url) and self._download_file(url, dest)

    def discard_title_cover(self, path: Path) -> None:
        """Delete a cached cover that is not a readable image, and skip it for this session."""
        self._missing_covers.add(path.stem)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def download_all_artwork(
        self,
        *,
        cleaned_title: str,
        appid_32: int,
        grid_dir: Path,
        on_status: Callable[[str], None] | None = None,
    ) -> ArtworkBundle:
        """Find the game and save its cover, grid, hero banner, and logo into `grid_dir`."""
        bundle = ArtworkBundle()
        if not self.api_key:
            return bundle
        if on_status:
            on_status(f"Searching SteamGridDB for '{cleaned_title}'…")
        match = self.search_game(cleaned_title)
        if not match:
            return bundle
        game_id, matched_name = match
        grid_dir.mkdir(parents=True, exist_ok=True)
        if on_status:
            on_status(f"Downloading artwork for '{matched_name}'…")

        def fetch(asset: tuple[str, str, str, tuple[str, ...]]) -> tuple[str, str]:
            attribute, suffix, kind, sizes = asset
            for dimensions in sizes:
                params = {"types": "static"} | ({"dimensions": dimensions} if dimensions else {})
                if url := self._pick_best_image_url(f"/{kind}/game/{game_id}", params=params):
                    dest = grid_dir / f"{appid_32}{suffix}.png"
                    return attribute, str(dest) if self._download_file(url, dest) else ""
            return attribute, ""

        with ThreadPoolExecutor(len(_ASSETS)) as pool:
            for attribute, path in pool.map(fetch, _ASSETS):
                setattr(bundle, attribute, path)
        return bundle


def _cover_slug(cleaned_title: str) -> str:
    slug = slugify_game_name(cleaned_title)
    if slug == "game" and cleaned_title.lower() != "game":
        # Titles with no Latin letters or digits all get the same slug, so tell them apart
        return f"game-{hashlib.sha256(cleaned_title.encode()).hexdigest()[:12]}"
    return slug


def title_cover_path(raw_title: str, cache_dir: Path) -> Path:
    """Where `fetch_title_cover` caches the cover for a title (it may not exist yet)."""
    return cache_dir / f"{_cover_slug(clean_game_title(raw_title))}.png"


def existing_artwork(grid_dir: Path, appid_32: int) -> ArtworkBundle:
    """Artwork already saved for a shortcut, by GameCask or by Steam."""
    bundle = ArtworkBundle()
    for attribute, suffix, _, _ in _ASSETS:
        candidates = (grid_dir / f"{appid_32}{suffix}.{ext}" for ext in ("png", "jpg", "jpeg", "webp"))
        setattr(bundle, attribute, next((str(p) for p in candidates if p.is_file()), ""))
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
