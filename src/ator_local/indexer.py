"""The indexing loop: keep qBittorrent fed with metadata torrents, index what has finished."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from . import db, reader, torrents
from .config import Settings
from .extract import BYTEOFFSETS, collection_of, extract

log = logging.getLogger(__name__)

BATCH = 20000


class Status:
    """Progress for the search page, written atomically to status.json (throttled)."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {"state": "starting"}
        self._last = 0.0

    def update(self, force: bool = False, **fields) -> None:
        self.data.update(fields)
        now = time.time()
        if not force and now - self._last < 3:
            return
        self._last = now
        self.data["updated"] = _iso(now)
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.data))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot write %s: %s", self.path, e)


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def file_priority(path: Path) -> tuple:
    return (0 if "zlib" in path.name else 1, path.stat().st_size, path.name)


class Indexer:
    def __init__(self, settings: Settings, qbit: torrents.QBittorrent | None = None):
        self.s = settings
        self.conn = db.connect(settings.db_path, cache_mb=settings.sqlite_cache_mb)
        if qbit is None and settings.qbit_enabled:
            qbit = torrents.QBittorrent(settings.qbit_url, settings.qbit_username, settings.qbit_password)
        self.qbit = qbit
        self.status = Status(settings.status_path)
        self.plan: list[torrents.Torrent] = [torrents.Torrent(**t) for t in
                                             json.loads(db.meta_get(self.conn, "plan", "[]"))]
        self.known: set[str] = set(json.loads(db.meta_get(self.conn, "metadata_hashes", "[]")))
        self.plan_at = 0.0
        self._warned: set[str] = set()

    # ---- loop -------------------------------------------------------------
    def run(self) -> None:
        mode = f"qBittorrent at {self.s.qbit_url}" if self.qbit else f"folder {self.s.metadata_dir}"
        log.info("indexing into %s; files from %s", self.s.db_path, mode)
        while True:
            try:
                self.cycle()
            except Exception as e:  # keep the service alive; the next cycle retries
                log.exception("cycle failed")
                self.status.update(force=True, state="error", current=None, last_error=f"{type(e).__name__}: {e}")
            time.sleep(self.s.scan_interval)

    def cycle(self) -> None:
        if self.qbit:
            present = self.sync_torrents()
            files = list(self.finished_files(present))
        else:
            files = list(self.folder_files())
        pending = [p for p in files if self.needs_indexing(p)]
        self.status.update(force=True, state="indexing" if pending else "idle", current=None,
                           mode="qbittorrent" if self.qbit else "folder", **self.summary())
        for i, path in enumerate(sorted(pending, key=file_priority), 1):
            self.index_file(path, i, len(pending))
        if not pending:
            self.tidy_fts()
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.status.update(force=True, state="idle", current=None, last_error=None,
                           next_check=_iso(time.time() + self.s.scan_interval), **self.summary())

    def tidy_fts(self) -> None:
        """When there is nothing to index, merge full-text segments so searches need fewer seeks."""
        if self.s.merge_budget <= 0 or db.fts_segments(self.conn) <= 1:
            return
        self.status.update(force=True, state="optimizing", current=None)
        done = db.merge_fts(self.conn, self.s.merge_budget)
        log.info("search index: %d segment(s) left%s", db.fts_segments(self.conn), "" if done else ", continuing later")

    # ---- torrents ----------------------------------------------------------
    def refresh_plan(self) -> None:
        if self.plan and time.time() - self.plan_at < self.s.list_refresh:
            return
        try:
            listed = torrents.fetch_list(self.s.torrent_list_url)
        except Exception as e:
            log.warning("could not fetch the torrent list (%s); keeping the last one", e)
            self.status.update(list_error=str(e))
            self.plan_at = time.time() - self.s.list_refresh + 600  # retry in 10 minutes
            return
        self.plan = torrents.plan(listed, self.s.torrent_policy, self.s.torrent_exclude)
        self.known = {t.btih for t in listed}
        self.plan_at = time.time()
        with self.conn:
            db.meta_set(self.conn, "plan", json.dumps([asdict(t) for t in self.plan]))
            db.meta_set(self.conn, "metadata_hashes", json.dumps(sorted(self.known)))
        self.status.update(list_error=None, list_updated=_iso(self.plan_at))
        log.info("torrent plan: %d metadata torrents, %.2f TB", len(self.plan),
                 sum(t.size for t in self.plan) / 1e12)

    def sync_torrents(self) -> dict[str, dict]:
        self.refresh_plan()
        present = {t["hash"].lower(): t for t in self.qbit.torrents()}
        started = {int(k): v for k, v in json.loads(db.meta_get(self.conn, "waves_started", "{}")).items()}
        if torrents.advance(self.qbit, self.plan, present, self.s.qbit_save_path, self.s.qbit_category,
                            started, time.time(), self.s.wave_min_wait, self.s.wave_max_wait):
            present = {t["hash"].lower(): t for t in self.qbit.torrents()}
        with self.conn:
            db.meta_set(self.conn, "waves_started", json.dumps(started))
        mine = [present[t.btih] for t in self.plan if t.btih in present]
        self.status.update(torrents={
            "wanted": len(self.plan),
            "in_client": len(mine),
            "complete": sum(torrents.is_complete(t) for t in mine),
            "downloading": sum(t.get("state") in torrents.ACTIVE_STATES for t in mine),
            "bytes_left": sum(int(t.get("amount_left", 0)) for t in mine),
            "waves_started": len(started),
            "waves": len(torrents.waves(self.plan)),
        })
        return present

    def finished_files(self, present: dict[str, dict]) -> Iterator[Path]:
        """Files of every finished metadata torrent in the client, whoever added it."""
        wanted = self.known | {t.btih for t in self.plan}
        for h, info in present.items():
            if (h in wanted or info.get("category") == self.s.qbit_category) and torrents.is_complete(info):
                root = self.s.local_path(info.get("content_path") or info.get("save_path", ""))
                try:
                    found = list(self._files_under(root))
                except OSError as e:
                    found = []
                    log.warning("cannot read %s: %s", root, e)
                if not found and h not in self._warned:
                    self._warned.add(h)
                    log.warning("%s is finished but %s is not visible here; check the volume mount"
                                " (and ATOR_QBIT_PATH_MAP)", info.get("name"), root)
                yield from found

    def folder_files(self) -> Iterator[Path]:
        """Without qBittorrent: files not modified for a while, skipping .!qB partials."""
        cutoff = time.time() - self.s.min_file_age
        for p in self._files_under(self.s.metadata_dir):
            if not p.name.endswith(".!qB") and p.stat().st_mtime < cutoff:
                yield p

    @staticmethod
    def _files_under(root: Path) -> Iterator[Path]:
        if root.is_file():
            yield root
        elif root.is_dir():
            yield from (p for p in sorted(root.rglob("*")) if p.is_file())

    # ---- files ---------------------------------------------------------------
    def needs_indexing(self, path: Path) -> bool:
        st = path.stat()
        row = self.conn.execute("SELECT size, mtime FROM sources WHERE name=?", (path.name,)).fetchone()
        return row is None or row[0] != st.st_size or abs(row[1] - st.st_mtime) > 1

    def _finish(self, path: Path, collection: str, status: str, note: str | None,
                records: int = 0, files: int = 0, skipped: int = 0) -> None:
        st = path.stat()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?,?,?)",
                (path.name, collection, st.st_size, st.st_mtime, records, files, skipped, status, note,
                 _iso(time.time())))

    def index_file(self, path: Path, position: int = 1, total: int = 1) -> None:
        collection = collection_of(path.name)
        if reader.kind(path) is None:
            self._finish(path, collection, "unsupported", "not a format this indexer reads")
            return
        note = "no seek table at the end; the file may be incomplete" if reader.looks_truncated(path) else None
        log.info("indexing %s (%.2f GB) [%d/%d]", path.name, path.stat().st_size / 1e9, position, total)
        offsets = collection == BYTEOFFSETS
        if offsets:
            db.begin_offsets_load(self.conn, path.name)
        records, files = [], []
        n_rec = n_file = skipped = 0
        start = time.time()

        def progress(frac: float) -> None:
            elapsed = max(time.time() - start, 1e-6)
            self.status.update(state="indexing", current={
                "file": path.name, "collection": collection, "progress": round(frac, 4),
                "records": n_rec, "rate": int((n_rec + n_file) / elapsed), "position": position, "of": total,
            })

        def flush() -> None:
            if offsets:
                db.write_offsets(self.conn, files, path.name)
            else:
                db.write_batch(self.conn, records, files)
            records.clear()
            files.clear()

        try:
            for fallback_key, obj in reader.iter_records(path, progress):
                try:
                    rec, ref = extract(obj, collection, fallback_key)
                except Exception:
                    skipped += 1
                    continue
                if rec:
                    records.append(rec)
                    n_rec += 1
                if ref:
                    files.append(ref)
                    n_file += 1
                if len(records) + len(files) >= BATCH:
                    flush()
        except Exception as e:  # corrupt frame, truncated archive, I/O error
            note = f"{note}; " if note else ""
            note += f"stopped early: {type(e).__name__}: {e}"
            log.warning("%s: %s (keeping %d records read before it)", path.name, e, n_rec)
        flush()
        if offsets:
            log.info("  building the md5 lookup for %d byte offsets", n_file)
            self.status.update(force=True, current={"file": path.name, "collection": collection, "progress": 1.0,
                                                    "records": 0, "rate": 0, "position": position, "of": total,
                                                    "note": "building md5 lookup"})
            db.finish_offsets_load(self.conn)
        self._finish(path, collection, "partial" if note else "indexed", note, n_rec, n_file, skipped)
        log.info("  %s: %d records, %d file locations in %.0fs", collection, n_rec, n_file, time.time() - start)

    def summary(self) -> dict:
        rows = self.conn.execute(
            "SELECT name, collection, records, files, status, note, finished_at FROM sources "
            "ORDER BY finished_at DESC").fetchall()
        counts: dict[str, int] = {}
        for r in rows:
            counts[r[4]] = counts.get(r[4], 0) + 1
        return {
            "records": db.record_count(self.conn),
            "fts_segments": db.fts_segments(self.conn),
            "sources": counts,
            "recent": [dict(zip(("name", "collection", "records", "files", "status", "note", "at"), r))
                       for r in rows[:30]],
        }
