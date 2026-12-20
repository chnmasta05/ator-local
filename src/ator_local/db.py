"""SQLite schema and the few queries the indexer and server share."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from .extract import FileRef, Record, fts_text

SCHEMA_VERSION = 1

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

-- Where files live: from *_files records (data_folder) and the byte-offsets collection.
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
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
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


def locate(conn: sqlite3.Connection, md5: str | None, ident: str | None) -> tuple | None:
    """(torrent, path, byte_start) for a record, by md5 first, then by shared collection id."""
    if md5:
        row = conn.execute("SELECT torrent, path, byte_start FROM files WHERE md5=? LIMIT 1", (md5,)).fetchone()
        if row:
            return row
    if ident:
        return conn.execute("SELECT torrent, path, byte_start FROM files WHERE ident=? LIMIT 1", (ident,)).fetchone()
    return None
