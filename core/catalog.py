"""Download catalog: fetch JSON sources, cache entries in SQLite, search them.

Standalone module: it imports nothing from `ui/` or the other `core/` modules, so it can be
tested and wired in independently. Only the Python standard library is used.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "gamecask" / "catalog.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    file_size TEXT NOT NULL DEFAULT '',
    upload_date TEXT NOT NULL DEFAULT '',
    uris_json TEXT NOT NULL DEFAULT '[]',
    source_url TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    UNIQUE (source_url, title)
);
CREATE INDEX IF NOT EXISTS entries_upload_date_id ON entries (upload_date DESC, id DESC);
CREATE INDEX IF NOT EXISTS entries_source_url ON entries (source_url);
"""

_SORT_ORDERS = {
    "newest": "upload_date DESC, id DESC",
    "title": "lower(title) ASC, id ASC",
}
_TITLE_MATCHES = "lower(title) LIKE lower(?) ESCAPE '\\'"


class CatalogError(RuntimeError):
    """Raised when a catalog fetch or parse fails fatally."""


def _resolve_db_path(db_path: Path | str | None) -> Path:
    return Path(db_path) if db_path is not None else DEFAULT_DB_PATH


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    path = _resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> Path:
    """Create the catalog database and its table if needed. Returns the database path."""
    path = _resolve_db_path(db_path)
    with _connect(path) as conn:
        conn.executescript(_SCHEMA)
    return path


def _fetch_json(url: str, timeout: int) -> Any:
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise CatalogError(f"Unsupported catalog URL scheme: {scheme or url!r}")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CatalogError(f"Catalog server returned HTTP {exc.code} for {url}.") from exc
    except urllib.error.URLError as exc:
        raise CatalogError(f"Could not reach the catalog at {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise CatalogError(f"The catalog at {url} timed out.") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError(f"The catalog at {url} is not valid JSON: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise CatalogError(f"The catalog at {url} is not valid UTF-8 text.") from exc


def _parse_entry(raw: Any) -> dict | None:
    """One catalog entry -> a row dict, or None if the entry is malformed."""
    if not isinstance(raw, dict):
        return None
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    file_size = raw.get("fileSize")
    upload_date = raw.get("uploadDate")
    uris = raw.get("uris")
    return {
        "title": title.strip(),
        "file_size": file_size if isinstance(file_size, str) else "",
        "upload_date": upload_date if isinstance(upload_date, str) else "",
        "uris": [u for u in uris if isinstance(u, str)] if isinstance(uris, list) else [],
    }


def sync_source(url: str, db_path: Path | str | None = None, timeout: int = 15) -> int:
    """Fetch `url`, upsert its entries into the catalog database, return how many were synced.

    Malformed individual entries are skipped; a fatal fetch/parse problem raises CatalogError.
    """
    payload = _fetch_json(url, timeout)
    if isinstance(payload, list):
        raw_entries = payload
        source_name = ""
    elif isinstance(payload, dict):
        raw_entries = payload.get("downloads")
        if raw_entries is None:
            raise CatalogError(f"The catalog at {url} has no 'downloads' list.")
        source_name = payload.get("name") if isinstance(payload.get("name"), str) else ""
    else:
        raise CatalogError(f"The catalog at {url} is not an object or a list.")
    if not isinstance(raw_entries, list):
        raise CatalogError(f"The 'downloads' value at {url} is not a list.")

    init_db(db_path)
    synced = 0
    with _connect(db_path) as conn:
        for raw in raw_entries:
            entry = _parse_entry(raw)
            if entry is None:
                continue
            conn.execute(
                """
                INSERT INTO entries (title, file_size, upload_date, uris_json, source_url, source_name)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (source_url, title) DO UPDATE SET
                    file_size = excluded.file_size,
                    upload_date = excluded.upload_date,
                    uris_json = excluded.uris_json,
                    source_name = excluded.source_name
                """,
                (
                    entry["title"],
                    entry["file_size"],
                    entry["upload_date"],
                    json.dumps(entry["uris"]),
                    url,
                    source_name,
                ),
            )
            synced += 1
    return synced


def _row_to_dict(row: sqlite3.Row) -> dict:
    entry = dict(row)
    try:
        entry["uris"] = json.loads(entry.pop("uris_json"))
    except (ValueError, KeyError):
        entry["uris"] = []
    return entry


def _title_filter(query: str) -> str:
    """A LIKE pattern matching titles that contain `query` literally (use with ESCAPE '\\')."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search(
    query: str = "",
    limit: int = 50,
    offset: int = 0,
    sort: str = "newest",
    db_path: Path | str | None = None,
) -> list[dict]:
    """Case-insensitive title search, sorted by "newest" upload or by "title". Empty query = all."""
    if sort not in _SORT_ORDERS:
        raise ValueError(f"Unknown catalog sort order: {sort!r}")
    path = _resolve_db_path(db_path)
    if not path.exists():
        return []
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    with _connect(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM entries WHERE {_TITLE_MATCHES} ORDER BY {_SORT_ORDERS[sort]} LIMIT ? OFFSET ?",
            (_title_filter(query), limit, offset),
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def count(query: str = "", db_path: Path | str | None = None) -> int:
    """How many entries `search` can return for `query` across all pages."""
    path = _resolve_db_path(db_path)
    if not path.exists():
        return 0
    with _connect(path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM entries WHERE {_TITLE_MATCHES}", (_title_filter(query),)
        ).fetchone()
    return int(row[0])


def format_upload_date(value: str) -> str:
    """An ISO date such as `2025-02-17T14:15:39.461Z` as `Feb 17, 2025`; other text is unchanged."""
    text = value.strip()
    try:
        date = datetime.fromisoformat(text)
    except ValueError:
        return text
    return f"{date:%b} {date.day}, {date.year}"


def get_entry(entry_id: int, db_path: Path | str | None = None) -> dict | None:
    """One catalog entry as a dict with `uris` parsed back into a list, or None."""
    path = _resolve_db_path(db_path)
    if not path.exists():
        return None
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    return _row_to_dict(row) if row is not None else None


def list_sources(db_path: Path | str | None = None) -> list[dict]:
    """Distinct synced sources with their entry counts."""
    path = _resolve_db_path(db_path)
    if not path.exists():
        return []
    with _connect(path) as conn:
        rows = conn.execute(
            """
            SELECT source_url, source_name, COUNT(*) AS entry_count
            FROM entries GROUP BY source_url, source_name ORDER BY source_url
            """
        ).fetchall()
    return [dict(row) for row in rows]


def remove_source(url: str, db_path: Path | str | None = None) -> int:
    """Delete every entry synced from `url`. Returns how many rows were deleted."""
    path = _resolve_db_path(db_path)
    if not path.exists():
        return 0
    with _connect(path) as conn:
        cursor = conn.execute("DELETE FROM entries WHERE source_url = ?", (url,))
    return cursor.rowcount