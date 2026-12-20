"""Stream JSON records out of metadata files, whatever they are packed in."""

from __future__ import annotations

import gzip
import io
import tarfile
from pathlib import Path
from typing import Callable, Iterator

import orjson
import zstandard

SEEKABLE_MAGIC = b"\xb1\xea\x92\x8f"  # zstd seekable-format footer, 0x8F92EAB1 little-endian
JSONL_SUFFIXES = (".jsonl", ".jsonl.gz", ".jsonl.zst", ".jsonl.seekable.zst", ".json.gz", ".json.zst")
TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz")

Progress = Callable[[float], None]


def kind(path: Path) -> str | None:
    """'jsonl', 'tar' or None (not a format this indexer reads)."""
    name = path.name.lower()
    if name.endswith(JSONL_SUFFIXES):
        return "jsonl"
    if name.endswith(TAR_SUFFIXES):
        return "tar"
    return None


def looks_truncated(path: Path) -> bool:
    """Anna's .seekable.zst files end with a seek table; one without it was probably cut short."""
    if not path.name.endswith(".seekable.zst"):
        return False
    try:
        with path.open("rb") as f:
            f.seek(-4, 2)
            return f.read(4) != SEEKABLE_MAGIC
    except OSError:
        return True


def _decompressed(path: Path, raw: io.BufferedReader) -> io.BufferedIOBase:
    name = path.name.lower()
    if name.endswith(".zst"):
        reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True)
        return io.BufferedReader(reader, buffer_size=1 << 20)
    if name.endswith((".gz", ".tgz")):
        return io.BufferedReader(gzip.GzipFile(fileobj=raw), buffer_size=1 << 20)
    return raw


def iter_records(path: Path, progress: Progress | None = None) -> Iterator[tuple[str, object]]:
    """Yield (fallback_key, parsed_record). The key is used when a record has no aacid."""
    k = kind(path)
    size = max(path.stat().st_size, 1)
    with path.open("rb", buffering=1 << 20) as raw:
        stream = _decompressed(path, raw)
        if k == "jsonl":
            for n, line in enumerate(stream, 1):
                if progress and n % 50000 == 0:
                    progress(min(raw.tell() / size, 1.0))
                line = line.strip()
                if not line:
                    continue
                try:
                    yield f"{path.name}:{n}", orjson.loads(line)
                except orjson.JSONDecodeError:
                    continue
        elif k == "tar":
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                for n, member in enumerate(tar, 1):
                    if progress and n % 2000 == 0:
                        progress(min(raw.tell() / size, 1.0))
                    if not member.isfile() or not member.name.endswith(".json"):
                        continue
                    data = tar.extractfile(member)
                    if data is None:
                        continue
                    try:
                        yield f"{path.name}:{member.name}", orjson.loads(data.read())
                    except orjson.JSONDecodeError:
                        continue
        else:
            raise ValueError(f"unsupported format: {path.name}")
