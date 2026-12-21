"""SQLite schema and the few queries the indexer and server share."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Iterable

from .extract import FileRef, Record, fts_text

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id        INTEGER PRIMARY KEY,
    key       TEXT NOT NULL UNIQUE,   -- aacid, or file:line for non-AAC dumps
    source    TEXT NOT NULL,          -- collection, e.g. zlib3_records
    ident     TEXT,                   -- id shared with the collection's file records, e.g. zlib:22430000
    title     TEXT,
    author    TEXT,
    publisher TEXT,
    year      TEXT,
    language  TEXT,
    isbn      TEXT,                   -- ISBN-13s, space-separated
    extension TEXT,
    filesize  INTEGER,
    md5       TEXT
);

-- Where files live, from AAC *_files records (data_folder = the data torrent).
CREATE TABLE IF NOT EXISTS files (
    key        TEXT PRIMARY KEY,
    md5        TEXT,
    ident      TEXT,
    torrent    TEXT NOT NULL,
    path       TEXT,
    byte_start INTEGER
);
CREATE INDEX IF NOT EXISTS files_md5 ON files(md5) WHERE md5 IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_ident ON files(ident) WHERE ident IS NOT NULL;

-- Byte-offsets map: md5 -> torrent and offset, for files packed into large torrents.
-- Loaded append-only (fast on hard drives); offsets_md5 is built once each load finishes.
CREATE TABLE IF NOT EXISTS offsets (
    md5        TEXT NOT NULL,
    torrent    TEXT NOT NULL,
    byte_start INTEGER,
    source     TEXT NOT NULL
);

-- Contentless full-text index; rowid = records.id. CJK text is spaced out by fts_text().
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    title, author, publisher, isbn,
    content = '', tokenize = 'unicode61 remove_diacritics 2'
);

-- One row per metadata file seen.
CREATE TABLE IF NOT EXISTS sources (
    name        TEXT PRIMARY KEY,
    collection  TEXT,
    size        INTEGER,
    mtime       REAL,
    records     INTEGER DEFAULT 0,
    files       INTEGER DEFAULT 0,
    skipped     INTEGER DEFAULT 0,
    status      TEXT,                 -- indexed | partial | unsupported
    note        TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

INSERT_RECORD = """INSERT OR IGNORE INTO records
    (key, source, ident, title, author, publisher, year, language, isbn, extension, filesize, md5)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""
INSERT_FILE = "INSERT OR IGNORE INTO files (key, md5, ident, torrent, path, byte_start) VALUES (?,?,?,?,?,?)"
SYNC_FTS = """INSERT INTO records_fts (rowid, title, author, publisher, isbn)
    SELECT id, fts_text(title), fts_text(author), fts_text(publisher), isbn FROM records WHERE id > ?"""


def connect(path: Path, *, readonly: bool = False, cache_mb: int = 256) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.commit()
    conn.execute(f"PRAGMA cache_size=-{cache_mb * 1024}")
    conn.create_function("fts_text", 1, fts_text, deterministic=True)
    return conn


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))


def write_batch(conn: sqlite3.Connection, records: Iterable[Record], files: Iterable[FileRef]) -> None:
    """Insert one batch and add the new records to the full-text index, in one transaction."""
    with conn:
        conn.executemany(INSERT_RECORD, (
            (r.key, r.source, r.ident, r.title, r.author, r.publisher, r.year, r.language, r.isbn,
             r.extension, r.filesize, r.md5) for r in records))
        conn.executemany(INSERT_FILE, (
            (f.key, f.md5, f.ident, f.torrent, f.path, f.byte_start) for f in files))
        high = int(meta_get(conn, "fts_rowid", "0"))
        top = conn.execute("SELECT coalesce(max(id), 0) FROM records").fetchone()[0]
        if top > high:
            conn.execute(SYNC_FTS, (high,))
            meta_set(conn, "fts_rowid", top)


def record_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT coalesce(max(id), 0) FROM records").fetchone()[0]


def has_index(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone() is not None


# ---- byte-offsets loading ------------------------------------------------------
def begin_offsets_load(conn: sqlite3.Connection, source: str) -> None:
    """Drop the md5 index while loading: random-order index inserts crawl on hard drives."""
    with conn:
        conn.execute("DROP INDEX IF EXISTS offsets_md5")
        conn.execute("DELETE FROM offsets WHERE source=?", (source,))


def write_offsets(conn: sqlite3.Connection, refs: Iterable[FileRef], source: str) -> None:
    with conn:
        conn.executemany("INSERT INTO offsets (md5, torrent, byte_start, source) VALUES (?,?,?,?)",
                         ((f.md5, f.torrent, f.byte_start, source) for f in refs))


def finish_offsets_load(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("CREATE INDEX IF NOT EXISTS offsets_md5 ON offsets(md5)")


# ---- full-text index upkeep -------------------------------------------------------
def fts_segments(conn: sqlite3.Connection) -> int:
    """Number of full-text segments, by hopping along the (segid, term) key: one seek each."""
    n, segid = 0, -1
    while True:
        segid = conn.execute("SELECT min(segid) FROM records_fts_idx WHERE segid > ?", (segid,)).fetchone()[0]
        if segid is None:
            return n
        n += 1


def merge_fts(conn: sqlite3.Connection, budget_s: float, step_pages: int = 2000) -> bool:
    """Merge full-text segments a step at a time (one commit each) for up to budget_s.

    Every search term is looked up once per segment, and the many small batches written
    while indexing leave dozens of them. Returns True once the index is fully merged.
    """
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        before = conn.total_changes
        with conn:
            conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES ('merge', ?)", (-step_pages,))
        if conn.total_changes - before < 2:
            return True
    return False


# ---- lookups for search results ---------------------------------------------------
def _in(column: str, n: int) -> str:
    return f"{column} IN ({','.join('?' * n)})"


def locate_many(conn: sqlite3.Connection, keys: list[tuple[str | None, str | None]]) -> list[tuple | None]:
    """(torrent, path, byte_start) for each (md5, ident): by md5, then shared id, then byte offsets.

    A few batched queries instead of several per result: on hard drives every query is seeks.
    """
    md5s = sorted({m for m, _ in keys if m})
    idents = sorted({i for _, i in keys if i})
    by_md5, by_ident, by_offset = {}, {}, {}
    if md5s:
        # key 'bo:…' rows are a byte-offsets load left half-done by 0.1.0; offsets replaces them
        for md5, *loc in conn.execute(
                f"SELECT md5, torrent, path, byte_start FROM files WHERE {_in('md5', len(md5s))} "
                "AND key NOT LIKE 'bo:%'", md5s):
            by_md5.setdefault(md5, tuple(loc))
    if idents:
        for ident, *loc in conn.execute(
                f"SELECT ident, torrent, path, byte_start FROM files WHERE {_in('ident', len(idents))}", idents):
            by_ident.setdefault(ident, tuple(loc))
    rest = [m for m in md5s if m not in by_md5]
    if rest and has_index(conn, "offsets_md5"):  # skipped while a load is rebuilding the index
        for md5, torrent, start in conn.execute(
                f"SELECT md5, torrent, byte_start FROM offsets WHERE {_in('md5', len(rest))}", rest):
            by_offset.setdefault(md5, (torrent, None, start))
    return [by_md5.get(m) or by_ident.get(i) or by_offset.get(m) for m, i in keys]
