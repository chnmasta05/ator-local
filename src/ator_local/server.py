"""HTTP server: the ATor site (with working search) plus a small JSON API.

    GET /api/search?q=...&limit=20&offset=0
    GET /api/status
    GET /healthz

The ATor site is served as-is from ATOR_SITE_DIR, with one addition: the search
page loads /ator-local.js, which points the page's search at this server and
shows live indexer status. Standard library only.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db
from .config import Settings
from .extract import CJK_RE, isbn10_to_13

log = logging.getLogger(__name__)

MAX_LIMIT = 50
WORD_RE = re.compile(r"\w+")
ISBN_QUERY_RE = re.compile(r"(?:97[89])?\d{9}[\dXx]")


class BadQuery(ValueError):
    pass


def build_match(q: str) -> str:
    """Free text -> FTS5 query in which every word (or ISBN) must match."""
    q = q.strip()[:200]
    compact = re.sub(r"[\s-]", "", q)
    if ISBN_QUERY_RE.fullmatch(compact):
        return '"%s"' % (compact if len(compact) == 13 else isbn10_to_13(compact.upper()))
    terms = []
    for word in WORD_RE.findall(q)[:12]:
        if CJK_RE.search(word):  # indexed one character at a time: search as a phrase
            terms.append('"%s"' % " ".join(c for c in CJK_RE.sub(r" \1 ", word).split()))
        else:
            terms.append('"%s"' % word)
    if not terms:
        raise BadQuery("Type at least one word.")
    return " ".join(terms)


class Search:
    def __init__(self, settings: Settings, rank_timeout: float = 3.0, query_timeout: float = 15.0):
        self.db_path = settings.db_path
        self.rank_timeout, self.query_timeout = rank_timeout, query_timeout

    @staticmethod
    def _timed(conn: sqlite3.Connection, sql: str, args: tuple, seconds: float) -> list:
        deadline = time.monotonic() + seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.set_progress_handler(None, 0)

    def __call__(self, q: str, limit: int = 20, offset: int = 0) -> tuple[int, dict]:
        match = build_match(q)
        if not self.db_path.exists():
            return 503, {"error": "The index has not been created yet."}
        conn = db.connect(self.db_path, readonly=True, cache_mb=64)
        want = limit + 1  # one extra row tells whether there is another page
        try:
            ranked = True
            try:
                ids = self._timed(conn, "SELECT rowid FROM records_fts WHERE records_fts MATCH ? "
                                        "ORDER BY rank LIMIT ? OFFSET ?", (match, want, offset), self.rank_timeout)
            except sqlite3.OperationalError as e:
                if "interrupt" not in str(e):
                    raise
                ranked = False  # very common words: return matches without relevance ranking
                ids = self._timed(conn, "SELECT rowid FROM records_fts WHERE records_fts MATCH ? LIMIT ? OFFSET ?",
                                  (match, want, offset), self.query_timeout)
            ids = [r[0] for r in ids]
            # Offsets count index rows (the page advances by `limit`), so copies of a book are
            # collapsed within a page; a page can show slightly fewer than `limit` books.
            return 200, {"query": q, "results": self._results(conn, ids[:limit]), "has_more": len(ids) > limit,
                         "ranked": ranked, "offset": offset}
        except sqlite3.OperationalError as e:
            if "interrupt" in str(e):
                return 504, {"error": "That search is too broad. Add another word."}
            if "no such table" in str(e):
                return 503, {"error": "The index is still being created."}
            raise
        finally:
            conn.close()

    @staticmethod
    def _results(conn: sqlite3.Connection, ids: list[int]) -> list[dict]:
        """Rows for ids (in rank order), one per book, with torrent locations; a handful of queries."""
        if not ids:
            return []
        rows = {r[0]: r[1:] for r in conn.execute(
            "SELECT id, title, author, publisher, year, language, isbn, extension, filesize, md5, source, ident "
            f"FROM records WHERE id IN ({','.join('?' * len(ids))})", ids)}
        seen, picked = set(), []
        for i in ids:
            row = rows.get(i)
            if not row:
                continue
            key = row[10] or row[8] or i  # same zlib/IA id or same md5: the same book scraped again
            if key not in seen:
                seen.add(key)
                picked.append(row)
        locations = db.locate_many(conn, [(r[8], r[10]) for r in picked])
        out = []
        for (title, author, publisher, year, language, isbn, ext, size, md5, source, _), loc in zip(picked, locations):
            item = {"title": title or "Untitled", "author": author or "", "publisher": publisher or "",
                    "year": year or "", "lang": language or "", "isbn": isbn or "", "format": ext or "",
                    "size_bytes": size or 0, "md5": md5 or "", "source": source}
            if loc:
                item["torrent"], item["file_path"], item["byte_start"] = loc[0], loc[1] or "", loc[2]
            out.append(item)
        return out


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


def read_status(settings: Settings) -> dict:
    try:
        s = json.loads(settings.status_path.read_text())
    except (OSError, ValueError):
        s = {"state": "starting"}
    paths = [settings.db_path, settings.db_path.with_name(settings.db_path.name + "-wal")]
    s["db_bytes"] = sum(p.stat().st_size for p in paths if p.exists())
    s["search_ready"] = bool(s.get("records"))
    return s


class Handler(SimpleHTTPRequestHandler):
    server_version = "ator-local"

    def __init__(self, *args, settings: Settings, search: Search, limiter: RateLimiter, overlay: bytes, **kw):
        self.settings, self.search, self.limiter, self.overlay = settings, search, limiter, overlay
        super().__init__(*args, directory=str(settings.site_dir), **kw)

    def log_request(self, code="-", size="-"):
        code = str(getattr(code, "value", code))
        if self.path.startswith("/api/search") or code[:1] in "45":
            log.info('%s "%s" %s', self.address_string(), self.requestline, code)

    def log_error(self, fmt, *args):
        pass  # log_request already records 4xx/5xx

    def send_body(self, code: int, body: bytes | str, ctype: str) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, code: int, obj: dict) -> None:
        self.send_body(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def route(self) -> bool:
        path = urlsplit(self.path).path
        if path == "/api/search":
            self.api_search()
        elif path == "/api/status":
            self.send_json(200, read_status(self.settings))
        elif path == "/healthz":
            self.send_body(200, "ok\n", "text/plain")
        elif path == "/ator-local.js":
            self.send_body(200, self.overlay, "text/javascript; charset=utf-8")
        elif path in ("/search/", "/search/index.html"):
            html = (self.settings.site_dir / "search" / "index.html").read_text()
            tag = '<script src="/ator-local.js"></script>\n'
            html = html.replace("</body>", tag + "</body>", 1) if "</body>" in html else html + tag
            self.send_body(200, html, "text/html; charset=utf-8")
        else:
            return False
        return True

    def _handle(self, fallback) -> None:
        try:
            if not self.route():
                fallback()
        except BrokenPipeError:
            pass
        except Exception:
            log.exception("error serving %s", self.path)
            try:
                self.send_json(500, {"error": "Internal error"})
            except Exception:
                pass

    def do_GET(self):
        self._handle(super().do_GET)

    def do_HEAD(self):
        self._handle(super().do_HEAD)

    def api_search(self) -> None:
        client = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
        if not self.limiter.allow(client):
            self.send_json(429, {"error": "Too many searches; wait a minute."})
            return
        qs = parse_qs(urlsplit(self.path).query)
        try:
            limit = max(1, min(int(qs.get("limit", ["20"])[0]), MAX_LIMIT))
            offset = max(0, min(int(qs.get("offset", ["0"])[0]), 10000))
            code, body = self.search(qs.get("q", [""])[0], limit, offset)
        except ValueError as e:  # includes BadQuery
            code, body = 400, {"error": str(e) or "Bad request"}
        self.send_json(code, body)


def make_server(settings: Settings, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    overlay = resources.files("ator_local").joinpath("static/ator-local.js").read_bytes()
    handler = partial(Handler, settings=settings, search=Search(settings),
                      limiter=RateLimiter(settings.rate_limit_per_min), overlay=overlay)
    httpd = ThreadingHTTPServer((host, settings.port), handler)
    httpd.daemon_threads = True
    return httpd


def serve(settings: Settings) -> None:
    if not (settings.site_dir / "search" / "index.html").exists():
        raise SystemExit(f"ATor site not found in {settings.site_dir} (set ATOR_SITE_DIR)")
    httpd = make_server(settings)
    log.info("serving http://0.0.0.0:%d/search/ from %s", settings.port, settings.db_path)
    httpd.serve_forever()
