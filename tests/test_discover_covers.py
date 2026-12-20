"""Tests for Discover tab text formatting and cover lookup. No display or network is needed."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Pango", "1.0")
from gi.repository import Pango

from core import steamgriddb
from core.steamgriddb import SteamGridDBClient
from ui.discover_tab import count_text, row_markup


class _Response:
    def __init__(self, status: int = 200, payload: object = None, content: bytes = b"") -> None:
        self.status_code = status
        self.content = content
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _found(data: list) -> _Response:
    return _Response(payload={"success": True, "data": data})


class RowTextTests(unittest.TestCase):
    def test_markup_is_escaped(self) -> None:
        title = '<Test> & "100%"'
        markup = row_markup(
            {"title": title, "file_size": "1 GB", "upload_date": "2025-02-17T14:15:39.461Z", "source_name": "A & <B>"}
        )
        parsed = [Pango.parse_markup(text, -1, "\0")[2] for text in markup]
        self.assertEqual(parsed, [title, "1 GB • Feb 17, 2025 • A & <B>"])
        self.assertIn("&lt;Test&gt; &amp;", markup[0])

    def test_blank_details_are_left_out(self) -> None:
        entry = {"title": "X", "file_size": "", "upload_date": "", "source_name": ""}
        self.assertEqual(row_markup(entry), ("X", ""))

    def test_count_text(self) -> None:
        self.assertEqual(count_text(50, 7428, ""), "Showing 50 of 7,428 games")
        self.assertEqual(count_text(12, 12, "batman"), '12 results for "batman"')
        self.assertEqual(count_text(1, 1, "x"), '1 result for "x"')
        self.assertEqual(count_text(50, 60, "x"), 'Showing 50 of 60 results for "x"')


class FetchDiscoverCoverTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "covers"
        self.client = SteamGridDBClient("key")
        patcher = mock.patch.object(steamgriddb.requests, "get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, title: str = "Portal 2 [Repack]") -> Path | None:
        return self.client.fetch_discover_cover(title, self.cache)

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
        errors = steamgriddb.requests.exceptions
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
        self.client.discard_discover_cover(cached)
        self.assertFalse(cached.exists())
        self.assertIsNone(self.fetch())
        self.get.assert_not_called()

    def test_non_latin_titles_do_not_share_a_cover(self) -> None:
        slugs = {steamgriddb._cover_slug(t) for t in ("東方", "ゼルダ", "Game")}
        self.assertEqual(len(slugs), 3)


if __name__ == "__main__":
    unittest.main()
