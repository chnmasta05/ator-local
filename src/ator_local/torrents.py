"""Which metadata torrents to fetch, and a small qBittorrent Web API client.

The list comes from ATor's data branch (refreshed every two hours with live
seeder counts). Anna's Archive marks a torrent "obsolete" when a newer one
contains the same records (most collections are re-released as cumulative
snapshots), so the default policy takes every current metadata torrent, plus
the newest seeded older snapshot wherever the current one has no seeders.
Overlap is harmless: the indexer de-duplicates records by aacid.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.cookiejar import CookieJar
from typing import Iterable

log = logging.getLogger(__name__)

BTIH_RE = re.compile(r"xt=urn:btih:([0-9a-fA-F]{40})")
RANGE_RE = re.compile(r"__(\d{8}T\d{6}Z)--([0-9A-Za-z]+)")
DONE_STATES = {"uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "forcedUP"}
ACTIVE_STATES = {"downloading", "forcedDL", "checkingDL", "queuedDL", "allocating", "moving"}


@dataclass(frozen=True)
class Torrent:
    btih: str
    name: str
    group: str
    size: int
    seeders: int
    obsolete: bool
    magnet: str

    @property
    def series(self) -> str:
        """Snapshots of the same collection share a series: name without date range or suffix."""
        n = self.name.removesuffix(".torrent")
        n = RANGE_RE.sub("", n)
        return re.sub(r"(\.corrected)?\.(jsonl\.seekable\.zst|jsonl\.zst)$", "", n)

    @property
    def snapshot(self) -> tuple[str, str, str]:
        """Sort key, newest last: the end of the record date range, then its start."""
        m = RANGE_RE.search(self.name)
        if not m:
            return "", "", self.name
        start, end = m.groups()
        return (end if re.fullmatch(r"\d{8}T\d{6}Z", end) else start), start, self.name


def parse_list(data: object) -> list[Torrent]:
    """Metadata torrents from ATor's swarm_triage.json, or Anna's torrents.json / torrentlist_combined.json."""
    rows = data.get("rows", []) if isinstance(data, dict) else data
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("is_metadata"):
            continue
        magnet = r.get("magnet") or r.get("magnet_link") or ""
        m = BTIH_RE.search(magnet)
        btih = (r.get("btih") or (m.group(1) if m else "")).lower()
        if not btih or not magnet:
            continue
        size = r.get("data_size") or int(float(r.get("data_size_gb") or 0) * 1e9)
        seeders = r.get("live_seeders", r.get("seeders", 0)) or 0
        out.append(Torrent(
            btih=btih,
            name=r.get("name") or r.get("display_name") or btih,
            group=r.get("source") or r.get("group_name") or "",
            size=int(size),
            seeders=int(seeders),
            obsolete=bool(r.get("obsolete")),
            magnet=magnet,
        ))
    return out


def fetch_list(url: str, timeout: float = 60) -> list[Torrent]:
    req = urllib.request.Request(url, headers={"User-Agent": "ator-local"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse_list(json.load(resp))


def priority(t: Torrent) -> tuple:
    """zlib first, then the byte-offsets map, then other AAC collections, other dumps, images last."""
    name = t.name.lower()
    if t.group == "zlib" or "zlib" in name:
        rank = 0
    elif "byteoffsets" in name:
        rank = 1
    elif "covers" in name or "thumbs" in name:
        rank = 4
    elif name.startswith("annas_archive_meta__aacid__"):
        rank = 2
    else:
        rank = 3
    return rank, t.size, t.name


def plan(torrents: Iterable[Torrent], policy: str = "current", exclude: Iterable[str] = ()) -> list[Torrent]:
    """Torrents to fetch, in priority order. policy: current | all | none."""
    exclude = [e.lower() for e in exclude]
    torrents = [t for t in torrents if not any(e in t.name.lower() for e in exclude)]
    if policy == "none":
        return []
    if policy == "all":
        chosen = torrents
    else:
        by_series: dict[str, list[Torrent]] = {}
        for t in torrents:
            by_series.setdefault(t.series, []).append(t)
        chosen = []
        for snaps in by_series.values():
            current = [t for t in snaps if not t.obsolete]
            chosen.extend(current)
            if not any(t.seeders > 0 for t in current):
                seeded = sorted((t for t in snaps if t.obsolete and t.seeders > 0), key=lambda t: t.snapshot)
                if seeded:
                    chosen.append(seeded[-1])
    return sorted({t.btih: t for t in chosen}.values(), key=priority)


# ---- qBittorrent -------------------------------------------------------------
class QBittorrentError(RuntimeError):
    pass


class QBittorrent:
    """The handful of qBittorrent Web API v2 calls this project needs."""

    def __init__(self, url: str, username: str | None = None, password: str | None = None, timeout: float = 30):
        self.url = url.rstrip("/")
        self.username, self.password, self.timeout = username, password, timeout
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self._logged_in = False

    def _request(self, method: str, path: str, data: dict | None = None, multipart: bool = False,
                 retry: bool = True) -> bytes:
        url = f"{self.url}/api/v2/{path}"
        body, headers = None, {"Referer": self.url}
        if data is not None and multipart:
            boundary = uuid.uuid4().hex
            parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                     for k, v in data.items()]
            body = ("".join(parts) + f"--{boundary}--\r\n").encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 403 and retry and path != "auth/login":
                self.login()
                return self._request(method, path, data, multipart, retry=False)
            raise QBittorrentError(f"{method} {path}: HTTP {e.code} {e.read()[:200]!r}") from e
        except urllib.error.URLError as e:
            raise QBittorrentError(f"cannot reach qBittorrent at {self.url}: {e.reason}") from e

    def login(self) -> None:
        if not self.username:
            return  # qBittorrent may allow this client without a password (subnet whitelist)
        reply = self._request("POST", "auth/login", {"username": self.username, "password": self.password or ""})
        if reply.strip() != b"Ok.":
            raise QBittorrentError("qBittorrent rejected the username or password")
        self._logged_in = True

    def version(self) -> str:
        return self._request("GET", "app/version").decode().strip()

    def torrents(self, category: str | None = None, hashes: Iterable[str] | None = None) -> list[dict]:
        q = {}
        if category is not None:
            q["category"] = category
        if hashes:
            q["hashes"] = "|".join(hashes)
        path = "torrents/info" + ("?" + urllib.parse.urlencode(q) if q else "")
        return json.loads(self._request("GET", path))

    def files(self, btih: str) -> list[dict]:
        return json.loads(self._request("GET", "torrents/files?" + urllib.parse.urlencode({"hash": btih})))

    def ensure_category(self, name: str, save_path: str) -> None:
        try:
            self._request("POST", "torrents/createCategory", {"category": name, "savePath": save_path})
        except QBittorrentError as e:
            if "409" not in str(e):  # already exists
                raise

    def add(self, magnets: list[str], save_path: str, category: str, tags: str) -> None:
        self._request("POST", "torrents/add", {
            "urls": "\n".join(magnets), "savepath": save_path, "category": category,
            "tags": tags, "autoTMM": "false",
        }, multipart=True)

def is_complete(info: dict) -> bool:
    return float(info.get("progress", 0)) >= 1.0 and info.get("state") in DONE_STATES


def waves(wanted: list[Torrent]) -> list[list[Torrent]]:
    """Group the plan by priority rank: zlib, byte offsets, other records/files, other dumps, images."""
    groups: dict[int, list[Torrent]] = {}
    for t in wanted:
        groups.setdefault(priority(t)[0], []).append(t)
    return [groups[k] for k in sorted(groups)]


def advance(qbit: QBittorrent, wanted: list[Torrent], present: dict[str, dict], save_path: str,
            category: str, started: dict[int, float], now: float, min_wait: float,
            max_wait: float) -> list[Torrent]:
    """Add the plan to qBittorrent one priority wave at a time.

    Many setups (yours included) run with qBittorrent's queue turned off, so priority is
    enforced by when torrents are added: the next wave is added once an earlier wave is
    finished, or is at least min_wait old with nothing still downloading, or is max_wait old.
    ``started`` maps wave index to the time it was added and is updated in place.
    Returns the torrents added.
    """
    for i, wave in enumerate(waves(wanted)):
        missing = [t for t in wave if t.btih not in present]
        if missing:
            qbit.ensure_category(category, save_path)
            for j in range(0, len(missing), 20):
                qbit.add([t.magnet for t in missing[j:j + 20]], save_path, category, "ator-metadata")
            started.setdefault(i, now)
            log.info("added %d metadata torrents (priority wave %d)", len(missing), i + 1)
            return missing
        started.setdefault(i, now)
        age = now - started[i]
        done = all(is_complete(present[t.btih]) for t in wave)
        busy = any(present[t.btih].get("state") in ACTIVE_STATES for t in wave)
        if not done and (age < min_wait or (busy and age < max_wait)):
            return []
    return []
