"""Settings, read once from ATOR_* environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TORRENT_LIST = "https://raw.githubusercontent.com/Project-ELYX/ATor/data/swarm_triage.json"


def parse_duration(text: str) -> float:
    """'90', '90s', '15m', '6h', '1d' -> seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", text)
    if not m:
        raise ValueError(f"not a duration: {text!r}")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _get(env: dict, name: str, default: str | None = None) -> str | None:
    value = env.get("ATOR_" + name)
    return default if value in (None, "") else value


def _secret(env: dict, name: str) -> str | None:
    """ATOR_<NAME>, or the contents of the file named by ATOR_<NAME>_FILE."""
    path = _get(env, name + "_FILE")
    if path:
        return Path(path).read_text().strip()
    return _get(env, name)


def _path_map(text: str | None) -> tuple[str, str] | None:
    """'/downloads:/metadata' -> ('/downloads', '/metadata'): qBittorrent's path, then ours."""
    if not text:
        return None
    qbit, sep, local = text.partition(":")
    if not sep or not qbit or not local:
        raise ValueError("ATOR_QBIT_PATH_MAP must look like /qbittorrent/path:/local/path")
    return qbit.rstrip("/"), local.rstrip("/")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("/data")
    metadata_dir: Path = Path("/metadata")
    site_dir: Path = Path("/usr/share/ator/site")
    port: int = 8080
    scan_interval: float = 300.0
    min_file_age: float = 300.0
    sqlite_cache_mb: int = 1024
    merge_budget: float = 600.0
    rate_limit_per_min: int = 120

    qbit_url: str | None = None
    qbit_username: str | None = None
    qbit_password: str | None = None
    qbit_category: str = "ator-metadata"
    qbit_save_path: str = "/downloads/ator-metadata"
    qbit_path_map: tuple[str, str] | None = None

    torrent_list_url: str = DEFAULT_TORRENT_LIST
    torrent_policy: str = "current"
    torrent_exclude: tuple[str, ...] = ()
    list_refresh: float = 6 * 3600.0
    wave_min_wait: float = 3600.0
    wave_max_wait: float = 24 * 3600.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "index.db"

    @property
    def status_path(self) -> Path:
        return self.data_dir / "status.json"

    @property
    def qbit_enabled(self) -> bool:
        return bool(self.qbit_url)

    def local_path(self, qbit_path: str) -> Path:
        """A path as qBittorrent reports it -> the same file as this container sees it."""
        if self.qbit_path_map:
            src, dst = self.qbit_path_map
            if qbit_path == src or qbit_path.startswith(src + "/"):
                return Path(dst + qbit_path[len(src):])
        return Path(qbit_path)

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = os.environ if env is None else env
        d = cls()
        policy = _get(env, "TORRENTS", d.torrent_policy).lower()
        if policy not in ("current", "all", "none"):
            raise ValueError("ATOR_TORRENTS must be current, all or none")
        exclude = tuple(p.strip() for p in (_get(env, "TORRENTS_EXCLUDE", "") or "").split(",") if p.strip())
        return cls(
            data_dir=Path(_get(env, "DATA_DIR", str(d.data_dir))),
            metadata_dir=Path(_get(env, "METADATA_DIR", str(d.metadata_dir))),
            site_dir=Path(_get(env, "SITE_DIR", str(d.site_dir))),
            port=int(_get(env, "PORT", str(d.port))),
            scan_interval=parse_duration(_get(env, "SCAN_INTERVAL", "5m")),
            min_file_age=parse_duration(_get(env, "MIN_FILE_AGE", "5m")),
            sqlite_cache_mb=int(_get(env, "SQLITE_CACHE_MB", str(d.sqlite_cache_mb))),
            merge_budget=parse_duration(_get(env, "MERGE_BUDGET", "10m")),
            rate_limit_per_min=int(_get(env, "RATE_LIMIT_PER_MIN", str(d.rate_limit_per_min))),
            qbit_url=(_get(env, "QBIT_URL") or "").rstrip("/") or None,
            qbit_username=_get(env, "QBIT_USERNAME"),
            qbit_password=_secret(env, "QBIT_PASSWORD"),
            qbit_category=_get(env, "QBIT_CATEGORY", d.qbit_category),
            qbit_save_path=_get(env, "QBIT_SAVE_PATH", d.qbit_save_path).rstrip("/"),
            qbit_path_map=_path_map(_get(env, "QBIT_PATH_MAP")),
            torrent_list_url=_get(env, "TORRENT_LIST_URL", d.torrent_list_url),
            torrent_policy=policy,
            torrent_exclude=exclude,
            list_refresh=parse_duration(_get(env, "LIST_REFRESH", "6h")),
            wave_min_wait=parse_duration(_get(env, "WAVE_MIN_WAIT", "1h")),
            wave_max_wait=parse_duration(_get(env, "WAVE_MAX_WAIT", "24h")),
        )
