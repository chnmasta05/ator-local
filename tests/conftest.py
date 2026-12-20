import json
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import zstandard

AAC = "annas_archive_meta__aacid__"


def write_seekable(path: Path, records: list, frame: int = 500, footer: bool = True) -> Path:
    """Write records as a multi-frame .jsonl.seekable.zst with a zstd seek table, like Anna's files."""
    c = zstandard.ZstdCompressor(level=3)
    entries = []
    with path.open("wb") as f:
        for i in range(0, len(records), frame):
            raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records[i:i + frame]).encode()
            comp = c.compress(raw)
            f.write(comp)
            entries.append((len(comp), len(raw)))
        if footer:
            body = b"".join(struct.pack("<II", a, b) for a, b in entries)
            body += struct.pack("<IB", len(entries), 0) + b"\xb1\xea\x92\x8f"
            f.write(struct.pack("<II", 0x184D2A5E, len(body)) + body)
    return path


def zlib_record(zid: int, title: str, **extra) -> dict:
    meta = {"zlibrary_id": zid, "date_added": "2022-08-24", "extension": "epub", "filesize_reported": 483359,
            "md5_reported": f"{zid:032x}", "title": title, "author": "Hélène Gaudy",
            "publisher": "Edicions de 1984", "language": "catalan", "year": "2022",
            "isbns": ["9788418858505"], "description": "long text"}
    meta.update(extra)
    return {"aacid": f"aacid__zlib3_records__20240809T171652Z__{zid}__x{zid}", "metadata": meta}


def zlib_file(zid: int) -> dict:
    return {"aacid": f"aacid__zlib3_files__20230808T051503Z__{zid}__f{zid}",
            "data_folder": "annas_archive_data__aacid__zlib3_files__20230808T051503Z--20230809T223215Z",
            "metadata": {"zlibrary_id": zid, "md5": f"{zid + 10**9:032x}"}}


@pytest.fixture
def site(tmp_path) -> Path:
    root = tmp_path / "site"
    (root / "search").mkdir(parents=True)
    (root / "search" / "index.html").write_text(
        '<html><body><div class="search-bar"></div><div id="search-status"><span class="building">'
        "Index is being built</span></div><script src=\"../js/search/search.js\"></script></body></html>")
    (root / "index.html").write_text("<html>dashboard</html>")
    return root


class FakeQbit:
    """Enough of qBittorrent's Web API v2 for the indexer: login, info, add, createCategory."""

    def __init__(self, password="secret"):
        self.password = password
        self.torrents: dict[str, dict] = {}
        self.categories: dict[str, str] = {}
        self.added_batches: list[list[str]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=b"", ctype="text/plain"):
                self.send_response(code)
                if code == 200 and self.path.endswith("/auth/login") and body == b"Ok.":
                    self.send_header("Set-Cookie", "SID=good; path=/")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authed(self):
                return "SID=good" in (self.headers.get("Cookie") or "")

            def _form(self):
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                ctype = self.headers.get("Content-Type", "")
                if ctype.startswith("multipart/form-data"):
                    boundary = ctype.split("boundary=")[1]
                    out = {}
                    for part in data.split("--" + boundary):
                        if 'name="' in part:
                            head, _, value = part.partition("\r\n\r\n")
                            out[head.split('name="')[1].split('"')[0]] = value.rstrip("\r\n")
                    return out
                return {k: v[0] for k, v in parse_qs(data).items()}

            def do_GET(self):
                url = urlsplit(self.path)
                if not self._authed():
                    return self._reply(403, b"Forbidden")
                if url.path == "/api/v2/app/version":
                    return self._reply(200, b"v5.1.2")
                if url.path == "/api/v2/torrents/info":
                    q = parse_qs(url.query)
                    rows = list(fake.torrents.values())
                    if "category" in q:
                        rows = [r for r in rows if r["category"] == q["category"][0]]
                    return self._reply(200, json.dumps(rows).encode(), "application/json")
                self._reply(404)

            def do_POST(self):
                url = urlsplit(self.path)
                form = self._form()
                if url.path == "/api/v2/auth/login":
                    ok = form.get("password") == fake.password
                    return self._reply(200, b"Ok." if ok else b"Fails.")
                if not self._authed():
                    return self._reply(403, b"Forbidden")
                if url.path == "/api/v2/torrents/createCategory":
                    if form["category"] in fake.categories:
                        return self._reply(409, b"exists")
                    fake.categories[form["category"]] = form["savePath"]
                    return self._reply(200)
                if url.path == "/api/v2/torrents/add":
                    magnets = form["urls"].split("\n")
                    fake.added_batches.append(magnets)
                    for m in magnets:
                        h = m.split("btih:")[1][:40].lower()
                        fake.torrents[h] = {"hash": h, "name": h, "category": form.get("category", ""),
                                            "save_path": form["savepath"], "content_path": form["savepath"] + "/" + h,
                                            "state": "metaDL", "progress": 0, "amount_left": 1000}
                    return self._reply(200, b"Ok.")
                self._reply(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def finish(self, btih: str, content_path: Path) -> None:
        self.torrents[btih].update(state="stalledUP", progress=1, amount_left=0, content_path=str(content_path))


@pytest.fixture
def fake_qbit():
    q = FakeQbit()
    yield q
    q.httpd.shutdown()
