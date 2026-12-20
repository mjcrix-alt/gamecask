"""Standalone torrent download manager wrapping `libtorrent`.

Kept decoupled from `ui/` and `core/pipeline.py` so it can be tested and wired in
independently. `libtorrent` is imported lazily (inside `start()`), so the module
can be imported — and unit-tested with mocks — even when `libtorrent` is not
installed. Only the Python standard library is otherwise required.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:  # pragma: no cover - availability varies by environment
    import libtorrent as lt
except ImportError:  # pragma: no cover
    lt = None


class DownloaderError(Exception):
    """Raised for downloader misuse or missing dependencies (e.g. no libtorrent)."""


@dataclass
class ProxyConfig:
    """Application-only SOCKS5 proxy settings for routing torrent traffic through a VPN."""

    enabled: bool = False
    host: str = ""
    port: int = 1080
    username: str = ""
    password: str = ""


_PROXY_TYPE_SOCKS5 = 2
_PROXY_TYPE_SOCKS5_PW = 3


def build_proxy_settings(proxy: "ProxyConfig | None", lt_module=None) -> dict:
    """Translate a ProxyConfig into libtorrent session settings.

    Returns an empty dict when the proxy is disabled or not configured. Raises
    DownloaderError for invalid host or port values. The ``lt_module`` argument
    allows tests (and alternate bindings) to supply their own proxy_type enum.
    """
    if proxy is None or not proxy.enabled:
        return {}
    host = (proxy.host or "").strip()
    if not host:
        raise DownloaderError("Proxy host must not be empty when a proxy is enabled.")
    try:
        port = int(proxy.port)
    except (TypeError, ValueError):
        raise DownloaderError(f"Proxy port must be an integer, got: {proxy.port!r}")
    if not (1 <= port <= 65535):
        raise DownloaderError(f"Proxy port out of range (1-65535): {port}")

    proxy_type_t = getattr(lt_module, "proxy_type_t", None) if lt_module is not None else None
    username = proxy.username or ""
    password = proxy.password or ""
    if username or password:
        proxy_type = getattr(proxy_type_t, "socks5_pw", _PROXY_TYPE_SOCKS5_PW)
    else:
        proxy_type = getattr(proxy_type_t, "socks5", _PROXY_TYPE_SOCKS5)

    settings: dict = {
        "proxy_type": proxy_type,
        "proxy_hostname": host,
        "proxy_port": port,
        # Leak prevention: route all peer/tracker traffic and lookups through
        # the proxy, and disable the direct-discovery mechanisms libtorrent
        # would otherwise use (UPnP, NAT-PMP, local peer discovery).
        "proxy_peer_connections": True,
        "proxy_tracker_connections": True,
        "proxy_hostnames": True,
        "anonymous_mode": True,
        "enable_upnp": False,
        "enable_natpmp": False,
        "enable_lsd": False,
    }
    if username or password:
        settings["proxy_username"] = username
        settings["proxy_password"] = password
    return settings


@dataclass
class DownloadItem:
    """Public snapshot of a single download's state."""

    id: str
    uri: str
    save_path: Path
    name: str
    state: str  # queued | metadata | downloading | checking | completed | paused | error | cancelled
    progress: float = 0.0  # 0.0 to 1.0
    download_rate: int = 0  # bytes/sec
    total_bytes: int = 0
    downloaded_bytes: int = 0
    num_peers: int = 0
    error: Optional[str] = None


_TERMINAL_STATES = frozenset({"completed", "cancelled"})
_PROGRESS_CALLBACK_INTERVAL = 1.0  # seconds between on_progress callbacks


class DownloadManager:
    """Thread-safe torrent download manager with a background polling thread.

    The libtorrent session module is injectable via ``lt_module`` so tests can
    supply a fake without real network traffic.
    """

    def __init__(
        self,
        on_progress: Optional[Callable[[DownloadItem], None]] = None,
        on_complete: Optional[Callable[[DownloadItem], None]] = None,
        lt_module=None,
        session_settings: Optional[dict] = None,
        poll_interval: float = 0.5,
        proxy: Optional[ProxyConfig] = None,
    ) -> None:
        self._on_progress = on_progress
        self._on_complete = on_complete
        self._lt_module = lt_module
        self._lt = None
        self._session_settings = dict(session_settings or {})
        self._poll_interval = poll_interval
        self._proxy = proxy

        self._lock = threading.RLock()
        self._items: dict[str, DownloadItem] = {}
        self._handles: dict[str, object] = {}
        self._finished = set()
        self._session = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Start the background polling thread. Raises DownloaderError if libtorrent is missing."""
        with self._lock:
            if self._thread is not None:
                return
            lt = self._lt_module
            if lt is None:
                if globals().get("lt") is None:
                    raise DownloaderError(
                        "libtorrent is not installed; install it (e.g. `pip install libtorrent` "
                        "or your distro's python3-libtorrent package) before starting downloads."
                    )
                lt = globals()["lt"]
            self._lt = lt
            settings = dict(self._session_settings)
            settings.update(build_proxy_settings(self._proxy, lt))
            self._session = lt.session(settings)
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._poll_loop, name="downloader-poll", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the background polling thread and wait for it to exit cleanly."""
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None:
            self._stop_event.set()
            thread.join(timeout=timeout)
        with self._lock:
            self._session = None

    # ------------------------------------------------------------------ public API

    def apply_proxy(self, proxy: Optional[ProxyConfig]) -> None:
        """Validate and store a new proxy config, applying it to a running session if active.

        Raises DownloaderError for an invalid enabled proxy config.
        """
        settings = build_proxy_settings(proxy, self._lt if self._lt is not None else self._lt_module)
        with self._lock:
            self._proxy = proxy
            if self._session is not None:
                if settings:
                    self._session.apply_settings(settings)
                else:
                    proxy_type_t = getattr(
                        self._lt if self._lt is not None else self._lt_module, "proxy_type_t", None
                    )
                    self._session.apply_settings(
                        {
                            "proxy_type": getattr(proxy_type_t, "none", 0),
                            "anonymous_mode": False,
                        }
                    )

    def add_magnet(self, uri: str, save_path: Path | str, name: str = "") -> str:
        """Add a magnet URI to the session and return the new download ID.

        Raises DownloaderError for invalid URIs, missing session, or session errors.
        """
        if not isinstance(uri, str) or not uri.startswith("magnet:"):
            raise DownloaderError(f"Invalid magnet URI: {uri!r}")
        save_path = Path(save_path)
        download_id = uuid.uuid4().hex
        item = DownloadItem(
            id=download_id,
            uri=uri,
            save_path=save_path,
            name=name,
            state="queued",
        )
        with self._lock:
            if self._session is None:
                raise DownloaderError("DownloadManager session is not running; call start() first.")
            parse_magnet_uri = getattr(self._lt, "parse_magnet_uri", None)
            if parse_magnet_uri is not None:
                params = parse_magnet_uri(uri)
                params.save_path = str(save_path)
                if name:
                    try:
                        params.name = name
                    except Exception:
                        pass  # some bindings make add_torrent_params fields read-only
            else:
                params = {
                    "save_path": str(save_path),
                    "url": uri,
                    "name": name,
                }
            try:
                handle = self._session.add_torrent(params)
            except Exception as exc:  # libtorrent raises its own error types
                raise DownloaderError(f"Failed to add magnet: {exc}") from exc
            self._items[download_id] = item
            self._handles[download_id] = handle
        return download_id

    def pause(self, download_id: str) -> None:
        """Pause a download; keeps files on disk and metadata."""
        with self._lock:
            item = self._require_item(download_id)
            if item.state in _TERMINAL_STATES or item.state == "paused":
                return
            handle = self._handles.get(download_id)
            if handle is not None:
                try:
                    handle.pause()
                except Exception as exc:
                    raise DownloaderError(f"Failed to pause {download_id}: {exc}") from exc
            item.state = "paused"

    def resume(self, download_id: str) -> None:
        """Resume a paused download."""
        with self._lock:
            item = self._require_item(download_id)
            if item.state not in {"paused"}:
                return
            handle = self._handles.get(download_id)
            if handle is not None:
                try:
                    handle.resume()
                except Exception as exc:
                    raise DownloaderError(f"Failed to resume {download_id}: {exc}") from exc
            item.state = "downloading"

    def cancel(self, download_id: str, delete_files: bool = False) -> None:
        """Cancel a download, optionally removing its files from disk."""
        with self._lock:
            item = self._require_item(download_id)
            if item.state in _TERMINAL_STATES:
                return
            handle = self._handles.pop(download_id, None)
            if handle is not None:
                flag = None
                if delete_files:
                    options_t = getattr(self._lt, "options_t", None)
                    flag = getattr(options_t, "delete_files", None)
                    if flag is None:
                        flag = getattr(getattr(self._lt, "session", None), "delete_files", 1)
                try:
                    if flag is None:
                        self._session.remove_torrent(handle)
                    else:
                        self._session.remove_torrent(handle, flag)
                except Exception as exc:
                    raise DownloaderError(f"Failed to cancel {download_id}: {exc}") from exc
            item.state = "cancelled"
            self._finished.add(download_id)

    def get_status(self, download_id: str) -> Optional[DownloadItem]:
        """Return a snapshot copy of a download, or None if unknown."""
        with self._lock:
            item = self._items.get(download_id)
            if item is None:
                return None
            return _copy_item(item)

    def list_downloads(self) -> list[DownloadItem]:
        """Return snapshot copies of all known downloads."""
        with self._lock:
            return [_copy_item(item) for item in self._items.values()]

    # ------------------------------------------------------------------ polling

    def _poll_loop(self) -> None:
        last_progress = 0.0
        while not self._stop_event.is_set():
            active: list[tuple[str, DownloadItem]] = []
            with self._lock:
                for download_id, item in self._items.items():
                    if item.state in _TERMINAL_STATES or item.state == "paused":
                        continue
                    active.append((download_id, item))
            for download_id, item in active:
                self._refresh(item, download_id)
            now = time.monotonic()
            if self._on_progress is not None and active and now - last_progress >= _PROGRESS_CALLBACK_INTERVAL:
                last_progress = now
                with self._lock:
                    snapshot = [
                        _copy_item(item)
                        for item in self._items.values()
                        if item.state not in _TERMINAL_STATES and item.state != "paused"
                    ]
                for snapshot_item in snapshot:
                    self._safe_callback(self._on_progress, snapshot_item)
            self._stop_event.wait(self._poll_interval)
        with self._lock:
            self._session = None

    def _refresh(self, item: DownloadItem, download_id: str) -> None:
        handle = self._handles.get(download_id)
        if handle is None:
            return
        try:
            status = handle.status()
        except Exception as exc:
            with self._lock:
                item.state = "error"
                item.error = str(exc)
            return

        with self._lock:
            item.progress = float(getattr(status, "progress", 0.0))
            item.download_rate = int(getattr(status, "download_rate", 0) or 0)
            item.total_bytes = int(getattr(status, "total_wanted", 0) or 0)
            item.downloaded_bytes = int(getattr(status, "total_downloaded", 0) or 0)
            item.num_peers = int(getattr(status, "num_peers", 0) or 0)
            handle_name = getattr(status, "name", "") or ""
            if handle_name:
                item.name = handle_name
            progress = item.progress

        error = getattr(status, "error", None)
        if error:
            with self._lock:
                item.state = "error"
                item.error = str(error)
            return

        if progress >= 1.0 and getattr(status, "is_seeding", False):
            # Finished and fully verified: fire on_complete exactly once, then stop
            # seeding by removing the handle so it does not stay alive indefinitely.
            with self._lock:
                if download_id not in self._finished:
                    item.state = "completed"
                    item.progress = 1.0
                    self._finished.add(download_id)
                    handle = self._handles.pop(download_id, None)
            if handle is not None:
                try:
                    handle.pause()
                    self._session.remove_torrent(handle)
                except Exception:
                    pass  # best effort teardown after completion
            if self._on_complete is not None:
                with self._lock:
                    completed = _copy_item(item)
                self._safe_callback(self._on_complete, completed)
            return

        is_checking = bool(getattr(status, "needs_checking", False) or getattr(status, "checking_files", False))
        has_metadata = getattr(status, "has_metadata", False)
        if is_checking:
            new_state = "checking"
        elif has_metadata or progress > 0.0:
            new_state = "downloading"
        else:
            new_state = "metadata"
        with self._lock:
            if item.state != new_state:
                item.state = new_state

    def _require_item(self, download_id: str) -> DownloadItem:
        item = self._items.get(download_id)
        if item is None:
            raise DownloaderError(f"Unknown download ID: {download_id}")
        return item

    @staticmethod
    def _safe_callback(callback: Callable, arg) -> None:
        try:
            callback(arg)
        except Exception:
            pass  # a broken callback must not kill the polling thread


def _copy_item(item: DownloadItem) -> DownloadItem:
    return DownloadItem(
        id=item.id,
        uri=item.uri,
        save_path=item.save_path,
        name=item.name,
        state=item.state,
        progress=item.progress,
        download_rate=item.download_rate,
        total_bytes=item.total_bytes,
        downloaded_bytes=item.downloaded_bytes,
        num_peers=item.num_peers,
        error=item.error,
    )