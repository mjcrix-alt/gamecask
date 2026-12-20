"""Tests for the standalone torrent downloader module using a mocked libtorrent."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from core.downloader import DownloadItem, DownloadManager, DownloaderError


class FakeStatus:
    def __init__(self, **kwargs):
        self.progress = kwargs.get("progress", 0.0)
        self.download_rate = kwargs.get("download_rate", 0)
        self.total_wanted = kwargs.get("total_wanted", 0)
        self.total_downloaded = kwargs.get("total_downloaded", 0)
        self.num_peers = kwargs.get("num_peers", 0)
        self.is_seeding = kwargs.get("is_seeding", False)
        self.needs_checking = kwargs.get("needs_checking", False)
        self.checking_files = kwargs.get("checking_files", False)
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


class TestMissingLibtorrent(unittest.TestCase):
    def test_import_error_raised_at_start(self):
        manager = DownloadManager(lt_module=None)
        with mock.patch("core.downloader.lt", None):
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
                    total_downloaded=1024,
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


if __name__ == "__main__":
    unittest.main()