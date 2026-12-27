"""Tests for the standalone torrent downloader module using a mocked libtorrent."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from core.downloader import (
    DownloadItem,
    DownloadManager,
    DownloaderError,
    ProxyConfig,
    build_proxy_settings,
)


class FakeStatus:
    def __init__(self, **kwargs):
        self.progress = kwargs.get("progress", 0.0)
        self.download_rate = kwargs.get("download_rate", 0)
        self.total_wanted = kwargs.get("total_wanted", 0)
        self.total_wanted_done = kwargs.get("total_wanted_done", 0)
        self.num_peers = kwargs.get("num_peers", 0)
        self.is_seeding = kwargs.get("is_seeding", False)
        self.state = kwargs.get("state", "downloading")
        self.has_metadata = kwargs.get("has_metadata", False)
        self.name = kwargs.get("name", "")
        self.error = kwargs.get("error", None)


class FakeHandle:
    def __init__(self, manager: FakeSession):
        self.manager = manager
        self.paused = False
        self.status_obj = FakeStatus()

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def status(self):
        if self.manager.fail_with:
            raise RuntimeError(self.manager.fail_with)
        return self.status_obj


class FakeAddParams:
    def __init__(self, uri):
        self.uri = uri
        self.save_path = None
        self.name = ""


class FakeSession:
    def __init__(self, settings=None):
        self.settings = settings
        self.handles: list[FakeHandle] = []
        self.fail_with: str | None = None
        self.add_errors: list[Exception] = []
        self.removed: list[tuple[FakeHandle, int | None]] = []
        self.remove_errors: list[Exception] = []
        self.applied_settings: list[dict] = []

    def apply_settings(self, settings):
        self.applied_settings.append(settings)
        if isinstance(self.settings, dict):
            self.settings.update(settings)

    def add_torrent(self, params):
        if self.add_errors:
            raise self.add_errors.pop(0)
        handle = FakeHandle(self)
        handle.add_params = params
        self.handles.append(handle)
        return handle

    def remove_torrent(self, handle, flags=None):
        if self.remove_errors:
            raise self.remove_errors.pop(0)
        self.removed.append((handle, flags))
        if handle in self.handles:
            self.handles.remove(handle)


class FakeLtModule:
    def __init__(self):
        self.sessions: list[FakeSession] = []
        self.add_errors: list[Exception] = []

    def session(self, settings=None):
        s = FakeSession(settings)
        s.add_errors = list(self.add_errors)
        self.sessions.append(s)
        return s


class FakeParseModule(FakeLtModule):
    def parse_magnet_uri(self, uri):
        return FakeAddParams(uri)


def make_manager(on_progress=None, on_complete=None, lt_module=None, **kwargs):
    kwargs.setdefault("poll_interval", 0.01)
    return DownloadManager(
        on_progress=on_progress,
        on_complete=on_complete,
        lt_module=lt_module or FakeLtModule(),
        **kwargs,
    )


class TestAddMagnet(unittest.TestCase):
    def test_invalid_uri_raises(self):
        manager = make_manager()
        with self.assertRaises(DownloaderError):
            manager.add_magnet("http://not-a-magnet", Path("/tmp/x"))
        with self.assertRaises(DownloaderError):
            manager.add_magnet("", Path("/tmp/x"))

    def test_add_without_session_raises(self):
        manager = make_manager()
        with self.assertRaises(DownloaderError):
            manager.add_magnet("magnet:?xt=urn:btih:abc", Path("/tmp/x"))

    def test_session_error_wrapped(self):
        lt = FakeLtModule()
        lt.add_errors.append(ValueError("bad params"))
        manager = make_manager(lt_module=lt)
        manager.start()
        try:
            with self.assertRaises(DownloaderError):
                manager.add_magnet("magnet:?xt=urn:btih:abc", Path("/tmp/x"))
        finally:
            manager.stop()

    def test_add_magnet_returns_id_and_tracks_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                download_id = manager.add_magnet(
                    "magnet:?xt=urn:btih:abc", Path(tmp), name="My Torrent"
                )
                self.assertIsInstance(download_id, str)
                self.assertTrue(download_id)
                status = manager.get_status(download_id)
                self.assertIsNotNone(status)
                self.assertIn(status.state, {"queued", "metadata"})
                self.assertEqual(status.uri, "magnet:?xt=urn:btih:abc")
                self.assertEqual(status.save_path, Path(tmp))
                session = manager._session
                params = session.handles[0].add_params
                self.assertEqual(getattr(params, "uri", params.get("url")), "magnet:?xt=urn:btih:abc")
                self.assertEqual(getattr(params, "save_path", params.get("save_path")), str(Path(tmp)))
            finally:
                manager.stop()

    def test_add_magnet_uses_parse_magnet_uri_when_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager(lt_module=FakeParseModule())
            manager.start()
            try:
                download_id = manager.add_magnet(
                    "magnet:?xt=urn:btih:abc", Path(tmp), name="My Torrent"
                )
                session = manager._session
                self.assertEqual(len(session.handles), 1)
                params = session.handles[0].add_params
                self.assertIsInstance(params, FakeAddParams)
                self.assertEqual(params.uri, "magnet:?xt=urn:btih:abc")
                self.assertEqual(params.save_path, str(Path(tmp)))
                self.assertEqual(params.name, "My Torrent")
                self.assertIsNotNone(manager.get_status(download_id))
            finally:
                manager.stop()


class TestState(unittest.TestCase):
    def test_label_follows_the_torrent_state(self):
        item = DownloadItem(id="1", uri="", save_path=Path(), name="", state="queued")
        manager = make_manager()
        handle = FakeHandle(FakeSession())
        manager._handles["1"] = handle
        for state, expected in (
            ("checking_files", "checking"),
            ("checking_resume_data", "checking"),
            ("downloading", "downloading"),
        ):
            handle.status_obj = FakeStatus(state=state, has_metadata=True)
            # libtorrent's status objects always have this, whatever the torrent is doing
            handle.status_obj.checking_files = True
            manager._refresh(item, "1")
            self.assertEqual(item.state, expected)


class TestMissingLibtorrent(unittest.TestCase):
    def test_import_error_raised_at_start(self):
        manager = DownloadManager(lt_module=None)
        with mock.patch.dict("sys.modules", {"libtorrent": None}):
            with self.assertRaises(DownloaderError):
                manager.start()

    def test_module_importable_without_libtorrent(self):
        # The top-level import of core.downloader already proves the module is
        # importable without libtorrent installed (lazy import in start()).
        from core import downloader

        self.assertTrue(hasattr(downloader, "DownloadManager"))
        self.assertTrue(hasattr(downloader, "DownloadItem"))
        self.assertTrue(issubclass(downloader.DownloaderError, Exception))


class TestProgressUpdates(unittest.TestCase):
    def test_progress_callback_fires_while_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            lock = threading.Lock()

            def on_progress(item):
                with lock:
                    events.append(item)

            manager = make_manager(on_progress=on_progress)
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                handle = manager._session.handles[0]
                handle.status_obj = FakeStatus(
                    progress=0.5,
                    download_rate=1024,
                    total_wanted=2048,
                    total_wanted_done=1024,
                    num_peers=7,
                    has_metadata=True,
                )
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with lock:
                        if events:
                            break
                    time.sleep(0.01)
                self.assertTrue(events, "on_progress was never called")
                item = events[0]
                self.assertEqual(item.id, download_id)
                self.assertAlmostEqual(item.progress, 0.5)
                self.assertEqual(item.download_rate, 1024)
                self.assertEqual(item.num_peers, 7)
                self.assertEqual(item.state, "downloading")
            finally:
                manager.stop()

    def test_get_status_returns_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                snapshot = manager.get_status(download_id)
                self.assertIsNotNone(snapshot)
                snapshot.progress = 0.99
                self.assertEqual(manager.get_status(download_id).progress, 0.0)
                self.assertIsNone(manager.get_status("nope"))
            finally:
                manager.stop()


class TestPauseResumeCancel(unittest.TestCase):
    def test_pause_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                manager.pause(download_id)
                self.assertEqual(manager.get_status(download_id).state, "paused")
                handle = manager._session.handles[0]
                self.assertTrue(handle.paused)
                manager.resume(download_id)
                self.assertNotEqual(manager.get_status(download_id).state, "paused")
                self.assertFalse(handle.paused)
            finally:
                manager.stop()

    def test_cancel_without_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                handle = manager._session.handles[0]
                manager.cancel(download_id)
                self.assertEqual(manager.get_status(download_id).state, "cancelled")
                self.assertEqual(len(manager._session.removed), 1)
                removed_handle, flags = manager._session.removed[0]
                self.assertIs(removed_handle, handle)
                self.assertIsNone(flags)
                self.assertNotIn(download_id, manager._handles)
                self.assertEqual(manager._session.handles, [])
            finally:
                manager.stop()

    def test_cancel_with_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            lt = FakeParseModule()
            options_t = type("options_t", (), {"delete_files": 1})
            lt.options_t = options_t
            manager = make_manager(lt_module=lt)
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                handle = manager._session.handles[0]
                manager.cancel(download_id, delete_files=True)
                self.assertEqual(len(manager._session.removed), 1)
                removed_handle, flags = manager._session.removed[0]
                self.assertIs(removed_handle, handle)
                self.assertEqual(flags, 1)
                self.assertNotIn(download_id, manager._handles)
            finally:
                manager.stop()

    def test_unknown_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                with self.assertRaises(DownloaderError):
                    manager.pause("nope")
                with self.assertRaises(DownloaderError):
                    manager.resume("nope")
                with self.assertRaises(DownloaderError):
                    manager.cancel("nope")
            finally:
                manager.stop()

    def test_list_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                id1 = manager.add_magnet("magnet:?xt=urn:btih:aaa", Path(tmp))
                id2 = manager.add_magnet("magnet:?xt=urn:btih:bbb", Path(tmp))
                ids = {item.id for item in manager.list_downloads()}
                self.assertEqual(ids, {id1, id2})
            finally:
                manager.stop()


class TestOnComplete(unittest.TestCase):
    def test_on_complete_fires_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            completions = []
            lock = threading.Lock()

            def on_complete(item):
                with lock:
                    completions.append(item)

            manager = make_manager(on_complete=on_complete)
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                handle = manager._session.handles[0]
                handle.status_obj = FakeStatus(
                    progress=1.0, is_seeding=True, has_metadata=True, total_wanted=100
                )
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with lock:
                        if completions:
                            break
                    time.sleep(0.01)
                self.assertTrue(completions, "on_complete was never called")
                self.assertEqual(len(completions), 1)
                self.assertEqual(completions[0].id, download_id)
                self.assertEqual(completions[0].state, "completed")
                self.assertAlmostEqual(completions[0].progress, 1.0)
                # give the poll loop more chances; it must not fire again
                time.sleep(0.2)
                with lock:
                    self.assertEqual(len(completions), 1)
                # handle should be removed from the session without deleting files
                self.assertNotIn(download_id, manager._handles)
                self.assertTrue(handle.paused)
                self.assertEqual(len(manager._session.removed), 1)
                removed_handle, flags = manager._session.removed[0]
                self.assertIs(removed_handle, handle)
                self.assertIsNone(flags)
            finally:
                manager.stop()

    def test_error_state_captured(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            try:
                download_id = manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
                handle = manager._session.handles[0]
                handle.status_obj = FakeStatus(error="tracker unreachable")
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status = manager.get_status(download_id)
                    if status.state == "error":
                        break
                    time.sleep(0.01)
                status = manager.get_status(download_id)
                self.assertEqual(status.state, "error")
                self.assertIn("tracker unreachable", status.error)
            finally:
                manager.stop()


class TestThreadLifecycle(unittest.TestCase):
    def test_start_stop_idempotent(self):
        manager = make_manager()
        manager.start()
        manager.start()  # no-op second start
        manager.stop()
        manager.stop()  # no-op second stop
        self.assertIsNone(manager._thread)

    def test_session_cleared_after_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = make_manager()
            manager.start()
            manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))
            manager.stop()
            with self.assertRaises(DownloaderError):
                manager.add_magnet("magnet:?xt=urn:btih:abc", Path(tmp))


class TestBuildProxySettings(unittest.TestCase):
    def test_none_or_disabled_proxy_adds_no_keys(self):
        self.assertEqual(build_proxy_settings(None), {})
        self.assertEqual(build_proxy_settings(ProxyConfig()), {})
        self.assertEqual(
            build_proxy_settings(ProxyConfig(enabled=False, host="10.0.0.1")), {}
        )

    def test_disabled_config_leaves_session_settings_untouched(self):
        lt = FakeLtModule()
        manager = make_manager(lt_module=lt, proxy=ProxyConfig())
        manager.start()
        try:
            settings = manager._session.settings
            self.assertNotIn("proxy_hostname", settings)
            self.assertNotIn("proxy_type", settings)
        finally:
            manager.stop()

    def test_enabled_proxy_without_auth_sets_socks5_and_leak_flags(self):
        settings = build_proxy_settings(ProxyConfig(enabled=True, host=" 127.0.0.1 ", port=9050))
        self.assertEqual(settings["proxy_type"], 2)  # socks5 fallback int
        self.assertEqual(settings["proxy_hostname"], "127.0.0.1")
        self.assertEqual(settings["proxy_port"], 9050)
        self.assertNotIn("proxy_username", settings)
        self.assertNotIn("proxy_password", settings)
        self.assertTrue(settings["proxy_peer_connections"])
        self.assertTrue(settings["proxy_tracker_connections"])
        self.assertTrue(settings["proxy_hostnames"])
        self.assertTrue(settings["anonymous_mode"])
        self.assertFalse(settings["enable_upnp"])
        self.assertFalse(settings["enable_natpmp"])
        self.assertFalse(settings["enable_lsd"])

    def test_enabled_proxy_with_auth_sets_socks5_pw_and_credentials(self):
        settings = build_proxy_settings(
            ProxyConfig(enabled=True, host="10.0.0.2", port=1080, username="u", password="p")
        )
        self.assertEqual(settings["proxy_type"], 3)  # socks5_pw fallback int
        self.assertEqual(settings["proxy_hostname"], "10.0.0.2")
        self.assertEqual(settings["proxy_port"], 1080)
        self.assertEqual(settings["proxy_username"], "u")
        self.assertEqual(settings["proxy_password"], "p")

    def test_uses_lt_module_proxy_type_enum(self):
        proxy_type_t = type("proxy_type_t", (), {"socks5": 101, "socks5_pw": 102})
        lt = type("m", (), {"proxy_type_t": proxy_type_t})
        settings = build_proxy_settings(ProxyConfig(enabled=True, host="h"), lt_module=lt)
        self.assertEqual(settings["proxy_type"], 101)
        settings = build_proxy_settings(
            ProxyConfig(enabled=True, host="h", password="x"), lt_module=lt
        )
        self.assertEqual(settings["proxy_type"], 102)

    def test_invalid_host_raises(self):
        with self.assertRaises(DownloaderError):
            build_proxy_settings(ProxyConfig(enabled=True, host=""))
        with self.assertRaises(DownloaderError):
            build_proxy_settings(ProxyConfig(enabled=True, host="   "))

    def test_invalid_port_raises(self):
        with self.assertRaises(DownloaderError):
            build_proxy_settings(ProxyConfig(enabled=True, host="h", port=0))
        with self.assertRaises(DownloaderError):
            build_proxy_settings(ProxyConfig(enabled=True, host="h", port=70000))
        with self.assertRaises(DownloaderError):
            build_proxy_settings(ProxyConfig(enabled=True, host="h", port="not-a-port"))

    def test_start_with_invalid_proxy_raises(self):
        manager = make_manager(proxy=ProxyConfig(enabled=True, host=""))
        with self.assertRaises(DownloaderError):
            manager.start()

    def test_start_merges_proxy_settings_into_session(self):
        lt = FakeLtModule()
        manager = make_manager(
            lt_module=lt,
            session_settings={"alert_mask": 4095},
            proxy=ProxyConfig(enabled=True, host="127.0.0.1", port=9050),
        )
        manager.start()
        try:
            settings = manager._session.settings
            self.assertEqual(settings["alert_mask"], 4095)
            self.assertEqual(settings["proxy_hostname"], "127.0.0.1")
            self.assertEqual(settings["proxy_port"], 9050)
        finally:
            manager.stop()


class TestApplyProxy(unittest.TestCase):
    def test_apply_proxy_updates_running_session(self):
        manager = make_manager()
        manager.start()
        try:
            manager.apply_proxy(ProxyConfig(enabled=True, host="127.0.0.1", port=9050))
            session = manager._session
            self.assertEqual(len(session.applied_settings), 1)
            applied = session.applied_settings[0]
            self.assertEqual(applied["proxy_type"], 2)
            self.assertEqual(applied["proxy_hostname"], "127.0.0.1")
            self.assertEqual(applied["proxy_port"], 9050)
            self.assertTrue(applied["proxy_peer_connections"])
            self.assertEqual(session.settings["proxy_hostname"], "127.0.0.1")
        finally:
            manager.stop()

    def test_apply_proxy_disable_resets_to_none(self):
        manager = make_manager(proxy=ProxyConfig(enabled=True, host="127.0.0.1"))
        manager.start()
        try:
            manager._session.applied_settings.clear()
            manager.apply_proxy(None)
            self.assertEqual(len(manager._session.applied_settings), 1)
            applied = manager._session.applied_settings[0]
            self.assertEqual(applied["proxy_type"], 0)
            self.assertFalse(applied["anonymous_mode"])

            manager.apply_proxy(ProxyConfig())
            applied = manager._session.applied_settings[1]
            self.assertEqual(applied["proxy_type"], 0)
            self.assertFalse(applied["anonymous_mode"])
        finally:
            manager.stop()

    def test_apply_proxy_invalid_raises_and_keeps_old_config(self):
        manager = make_manager(proxy=ProxyConfig(enabled=True, host="127.0.0.1"))
        manager.start()
        try:
            with self.assertRaises(DownloaderError):
                manager.apply_proxy(ProxyConfig(enabled=True, host=""))
            self.assertEqual(manager._proxy.host, "127.0.0.1")
            self.assertEqual(manager._session.applied_settings, [])
        finally:
            manager.stop()

    def test_apply_proxy_without_session_stores_only(self):
        manager = make_manager()
        manager.apply_proxy(ProxyConfig(enabled=True, host="127.0.0.1", port=9050))
        self.assertEqual(manager._proxy.host, "127.0.0.1")
        self.assertIsNone(manager._session)


if __name__ == "__main__":
    unittest.main()