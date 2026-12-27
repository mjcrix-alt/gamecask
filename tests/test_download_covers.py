"""Tests for the Downloads page text and cover lookup. No display or network is needed."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Pango", "1.0")
from gi.repository import Pango
import requests

from core import steamgriddb
from core.downloader import DownloadItem
from core.steamgriddb import SteamGridDBClient
from ui.downloads_tab import download_stats_text, format_eta, is_magnet, magnet_name


class _Response:
    def __init__(self, status: int = 200, payload: object = None, content: bytes = b"") -> None:
        self.status_code = status
        self.content = content
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _found(data: list) -> _Response:
    return _Response(payload={"success": True, "data": data})


class DownloadTextTests(unittest.TestCase):
    def test_magnet_links(self) -> None:
        uri = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Some%20Game%20v1.2"
        self.assertTrue(is_magnet(uri))
        self.assertTrue(is_magnet("  " + uri + "\n"))
        self.assertEqual(magnet_name(uri), "Some Game v1.2")
        self.assertEqual(magnet_name("magnet:?xt=urn:btih:abc"), "")
        self.assertFalse(is_magnet("https://example.com/file.torrent"))
        self.assertFalse(is_magnet("magnet:?dn=no-hash"))

    def test_download_formatting_helpers(self) -> None:
        self.assertEqual(format_eta(0, 1024), "")
        self.assertEqual(format_eta(1024, 0), "")
        self.assertEqual(format_eta(30 * 1024, 1024), "~30s left")
        self.assertEqual(format_eta(12 * 60 * 1024, 1024), "~12m left")
        self.assertEqual(format_eta(90 * 60 * 1024, 1024), "~1h 30m left")

        fetching = DownloadItem(id="a", uri="magnet:?x", save_path=Path("/tmp/a"), name="A", state="metadata", num_peers=4)
        self.assertIn("4 peers", download_stats_text(fetching))

        active = DownloadItem(
            id="b",
            uri="magnet:?y",
            save_path=Path("/tmp/b"),
            name="B",
            state="downloading",
            downloaded_bytes=1024 * 1024 * 512,
            total_bytes=1024 * 1024 * 1024,
            download_rate=1024 * 1024 * 16,
            num_peers=12,
        )
        text = download_stats_text(active)
        self.assertIn("of", text)
        self.assertIn("/s", text)
        self.assertIn("12 peers", text)


class FetchTitleCoverTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "covers"
        self.client = SteamGridDBClient("key")
        patcher = mock.patch.object(SteamGridDBClient, "_get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, title: str = "Portal 2 [Repack]") -> Path | None:
        return self.client.fetch_title_cover(title, self.cache)

    def test_cache_hit_needs_no_key_or_network(self) -> None:
        self.cache.mkdir()
        cached = self.cache / "portal-2.png"
        cached.write_bytes(b"png")
        self.client = SteamGridDBClient("")
        self.assertEqual(self.fetch(), cached)
        self.get.assert_not_called()

    def test_missing_key_returns_none_without_network(self) -> None:
        self.client = SteamGridDBClient("")
        self.assertIsNone(self.fetch())
        self.get.assert_not_called()

    def test_download_is_cached(self) -> None:
        self.get.side_effect = [
            _found([{"id": 7, "name": "Portal 2"}]),
            _found([{"url": "https://img.example/a.png"}]),
            _Response(content=b"image"),
        ]
        path = self.fetch()
        self.assertEqual(path, self.cache / "portal-2.png")
        self.assertEqual(path.read_bytes(), b"image")
        self.assertEqual(self.get.call_args_list[1].kwargs["params"], {"types": "static", "dimensions": "600x900"})
        self.assertEqual(self.fetch(), path)
        self.assertEqual(self.get.call_count, 3)

    def test_falls_back_to_any_dimensions(self) -> None:
        self.get.side_effect = [
            _found([{"id": 7, "name": "Portal 2"}]),
            _found([]),
            _found([{"url": "https://img.example/a.png"}]),
            _Response(content=b"image"),
        ]
        self.assertIsNotNone(self.fetch())
        self.assertEqual(self.get.call_args_list[2].kwargs["params"], {"types": "static"})

    def test_unmatched_title_is_looked_up_once(self) -> None:
        self.get.return_value = _found([])
        self.assertIsNone(self.fetch("Nothing Like It"))
        self.assertIsNone(self.fetch("Nothing Like It [Repack]"))
        self.assertEqual(self.get.call_count, 1)

    def test_failures_return_none(self) -> None:
        errors = requests.exceptions
        for result in (
            errors.ConnectionError("down"),
            errors.Timeout("slow"),
            _Response(429),
            _Response(401),
            _Response(payload=["not", "a", "dict"]),
            _found([{"no": "id"}]),
        ):
            with self.subTest(result=result):
                self.client = SteamGridDBClient("key")
                self.get.side_effect = [result]
                self.assertIsNone(self.fetch())

    def test_failed_image_download_leaves_no_file(self) -> None:
        self.get.side_effect = [
            _found([{"id": 7, "name": "Portal 2"}]),
            _found([{"url": "https://img.example/a.png"}]),
            _Response(500),
        ]
        self.assertIsNone(self.fetch())
        self.assertFalse((self.cache / "portal-2.png").exists())

    def test_discarded_cover_is_not_fetched_again(self) -> None:
        self.cache.mkdir()
        cached = self.cache / "portal-2.png"
        cached.write_bytes(b"<html>")
        self.client.discard_title_cover(cached)
        self.assertFalse(cached.exists())
        self.assertIsNone(self.fetch())
        self.get.assert_not_called()

    def test_non_latin_titles_do_not_share_a_cover(self) -> None:
        slugs = {steamgriddb._cover_slug(t) for t in ("東方", "ゼルダ", "Game")}
        self.assertEqual(len(slugs), 3)


if __name__ == "__main__":
    unittest.main()
