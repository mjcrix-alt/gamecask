"""Tests for the standalone catalog fetch/cache/search module."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from core import catalog
from core.catalog import (
    CatalogError,
    get_entry,
    init_db,
    list_sources,
    remove_source,
    search,
    sync_source,
)

EXAMPLE_PAYLOAD = {
    "name": "Example Source",
    "downloads": [
        {
            "title": "Example Title",
            "fileSize": "6.98 GB",
            "uploadDate": "2026-11-12T00:00:00.000Z",
            "uris": ["magnet:?xt=urn:btih:aaa", "https://example.com/file.bin"],
        },
        {
            "title": "Older Entry",
            "fileSize": "1.0 GB",
            "uploadDate": "2025-01-01T00:00:00.000Z",
            "uris": ["magnet:?xt=urn:btih:bbb"],
        },
    ],
}


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def _urlopen(payload: bytes | str | None = None, error: Exception | None = None):
    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        if error is not None:
            raise error
        body = payload if payload is not None else b""
        return _FakeResponse(body if isinstance(body, bytes) else body.encode("utf-8"))

    return fake_urlopen


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "catalog.db"

    def sync(self, url: str, payload=None, error=None) -> int:
        body = json.dumps(payload if payload is not None else EXAMPLE_PAYLOAD)
        with mock.patch("urllib.request.urlopen", _urlopen(body, error)):
            return sync_source(url, db_path=self.db, timeout=5)

    def test_init_db_creates_file(self) -> None:
        path = init_db(self.db)
        self.assertTrue(path.exists())
        self.assertEqual(path, self.db)

    def test_sync_returns_count_and_upserts(self) -> None:
        self.assertEqual(self.sync("https://a.example/cat.json"), 2)
        # Re-syncing the same source + title updates rows instead of duplicating them.
        updated = json.loads(json.dumps(EXAMPLE_PAYLOAD))
        updated["downloads"][0]["fileSize"] = "9.99 GB"
        self.assertEqual(self.sync("https://a.example/cat.json", payload=updated), 2)
        entries = search(db_path=self.db)
        self.assertEqual(len(entries), 2)
        newest = entries[0]
        self.assertEqual(newest["title"], "Example Title")
        self.assertEqual(newest["file_size"], "9.99 GB")
        self.assertEqual(newest["source_url"], "https://a.example/cat.json")
        self.assertEqual(newest["source_name"], "Example Source")

    def test_top_level_list_is_accepted(self) -> None:
        payload = [{"title": "Bare", "fileSize": "2 GB", "uploadDate": "2026-01-01T00:00:00Z", "uris": []}]
        self.assertEqual(self.sync("https://b.example/cat.json", payload=payload), 1)
        entry = search(query="bare", db_path=self.db)[0]
        self.assertEqual(entry["uris"], [])

    def test_search_empty_query_returns_latest_first(self) -> None:
        self.sync("https://a.example/cat.json")
        results = search(db_path=self.db)
        self.assertEqual([r["title"] for r in results], ["Example Title", "Older Entry"])

    def test_search_is_case_insensitive(self) -> None:
        self.sync("https://a.example/cat.json")
        results = search("EXample", db_path=self.db)
        self.assertEqual([r["title"] for r in results], ["Example Title"])

    def test_search_limit_and_offset(self) -> None:
        self.sync("https://a.example/cat.json")
        results = search(limit=1, offset=1, db_path=self.db)
        self.assertEqual([r["title"] for r in results], ["Older Entry"])

    def test_search_missing_db_returns_empty(self) -> None:
        self.assertEqual(search(db_path=self.db), [])

    def sync_titles(self, *titles: str, date: str = "") -> None:
        entries = [{"title": t, "uploadDate": date, "uris": []} for t in titles]
        self.sync("https://t.example/cat.json", payload=entries)

    def titles(self, *args, **kwargs) -> list[str]:
        return [e["title"] for e in search(*args, db_path=self.db, **kwargs)]

    def test_sort_orders(self) -> None:
        self.sync_titles("banana", "Cherry", date="2025-01-01")
        self.sync_titles("Apple", date="2024-01-01")
        self.assertEqual(self.titles(sort="newest"), ["Cherry", "banana", "Apple"])
        self.assertEqual(self.titles(), self.titles(sort="newest"))
        self.assertEqual(self.titles(sort="title"), ["Apple", "banana", "Cherry"])
        with self.assertRaises(ValueError):
            search(sort="id; DROP TABLE entries", db_path=self.db)

    def test_pages_cover_every_entry_once(self) -> None:
        names = [f"Game {i:03}" for i in range(65)]
        self.sync_titles(*names)
        for sort in ("newest", "title"):
            pages = [self.titles(limit=50, offset=o, sort=sort) for o in (0, 50, 100)]
            self.assertEqual([len(p) for p in pages], [50, 15, 0])
            self.assertEqual(sorted(pages[0] + pages[1]), names)

    def test_count(self) -> None:
        self.assertEqual(catalog.count(db_path=self.db), 0)
        self.sync_titles("Batman One", "BATMAN Two", "Other")
        self.assertEqual(catalog.count(db_path=self.db), 3)
        self.assertEqual(catalog.count("batman", db_path=self.db), 2)
        self.assertEqual(catalog.count("nope", db_path=self.db), 0)

    def test_like_wildcards_are_literal(self) -> None:
        self.sync_titles("100% Orange", "100 Orange", "snake_case", "snakeXcase", "back\\slash")
        for query, expected in (("%", "100% Orange"), ("0% o", "100% Orange"), ("_", "snake_case"), ("\\", "back\\slash")):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), [expected])
                self.assertEqual(catalog.count(query, db_path=self.db), 1)

    def test_format_upload_date(self) -> None:
        for value, expected in (
            ("2025-02-17T14:15:39.461Z", "Feb 17, 2025"),
            ("2025-02-07", "Feb 7, 2025"),
            ("", ""),
            ("  ", ""),
            ("last Tuesday", "last Tuesday"),
            ("2025-13-45", "2025-13-45"),
        ):
            with self.subTest(value=value):
                self.assertEqual(catalog.format_upload_date(value), expected)

    def test_get_entry_parses_uris(self) -> None:
        self.sync("https://a.example/cat.json")
        entry = get_entry(1, db_path=self.db)
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(entry["uris"], ["magnet:?xt=urn:btih:aaa", "https://example.com/file.bin"])
        self.assertNotIn("uris_json", entry)

    def test_get_entry_missing(self) -> None:
        init_db(self.db)
        self.assertIsNone(get_entry(999, db_path=self.db))
        self.assertIsNone(get_entry(1, db_path=Path(tempfile.gettempdir()) / "does-not-exist-cat.db"))

    def test_list_sources(self) -> None:
        self.sync("https://a.example/cat.json")
        sources = list_sources(self.db)
        self.assertEqual(
            sources,
            [{"source_url": "https://a.example/cat.json", "source_name": "Example Source", "entry_count": 2}],
        )
        self.assertEqual(list_sources(Path(tempfile.gettempdir()) / "nope-cat.db"), [])

    def test_malformed_entries_are_skipped(self) -> None:
        payload = {
            "name": "Mixed",
            "downloads": [
                {"title": "Good", "uris": ["magnet:?x"]},
                {"not_title": 5},
                {"title": ""},
                "junk",
                {"title": "Ok but bad types", "uris": "not-a-list", "fileSize": 42},
            ],
        }
        self.assertEqual(self.sync("https://c.example/cat.json", payload=payload), 2)
        titles = [r["title"] for r in search(db_path=self.db)]
        self.assertEqual(sorted(titles), ["Good", "Ok but bad types"])

    def test_http_error_raises_catalog_error(self) -> None:
        with mock.patch("urllib.request.urlopen", _urlopen(error=urllib.error.HTTPError("u", 404, "Not Found", None, None))):
            with self.assertRaisesRegex(CatalogError, "HTTP 404"):
                sync_source("https://a.example/cat.json", db_path=self.db)

    def test_network_error_raises_catalog_error(self) -> None:
        with mock.patch("urllib.request.urlopen", _urlopen(error=urllib.error.URLError("connection refused"))):
            with self.assertRaisesRegex(CatalogError, "Could not reach"):
                sync_source("https://a.example/cat.json", db_path=self.db)

    def test_timeout_raises_catalog_error(self) -> None:
        with mock.patch("urllib.request.urlopen", _urlopen(error=TimeoutError())):
            with self.assertRaisesRegex(CatalogError, "timed out"):
                sync_source("https://a.example/cat.json", db_path=self.db)

    def test_invalid_json_raises_catalog_error(self) -> None:
        with mock.patch("urllib.request.urlopen", _urlopen(b"{not json")):
            with self.assertRaisesRegex(CatalogError, "not valid JSON"):
                sync_source("https://a.example/cat.json", db_path=self.db)

    def test_bad_payload_shape_raises_catalog_error(self) -> None:
        for payload in (42, {"name": "x"}, {"downloads": "not-a-list"}):
            with self.subTest(payload=payload):
                with mock.patch("urllib.request.urlopen", _urlopen(json.dumps(payload))):
                    with self.assertRaises(CatalogError):
                        sync_source("https://a.example/cat.json", db_path=self.db)

    def test_unsupported_scheme_raises_catalog_error(self) -> None:
        with self.assertRaisesRegex(CatalogError, "Unsupported"):
            sync_source("ftp://a.example/cat.json", db_path=self.db)

    def test_default_db_path_is_used_when_no_path_is_given(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        default = Path(tmp.name) / "catalog.db"
        with mock.patch.object(catalog, "DEFAULT_DB_PATH", default):
            path = init_db()
        self.assertEqual(path, default)
        self.assertTrue(path.exists())

    def test_remove_source_deletes_only_that_sources_entries(self) -> None:
        self.sync("https://a.example/cat.json")
        self.assertEqual(remove_source("https://a.example/cat.json", db_path=self.db), 2)
        self.assertEqual(search(db_path=self.db), [])
        self.assertEqual(list_sources(self.db), [])

    def test_remove_source_unknown_source_or_missing_db_returns_zero(self) -> None:
        self.sync("https://a.example/cat.json")
        self.assertEqual(remove_source("https://nope.example/cat.json", db_path=self.db), 0)
        missing = Path(tempfile.gettempdir()) / "no-such-catalog-db.db"
        self.assertFalse(missing.exists())
        self.assertEqual(remove_source("https://a.example/cat.json", db_path=missing), 0)