"""Turn one metadata record into a searchable row and/or a file location.

Anna's Archive metadata comes in many shapes. AAC records look like
``{"aacid": ..., "metadata": {...}}`` (plus ``data_folder`` for *_files
collections); other dumps are plain JSON objects. Rather than one parser per
collection, fields are looked up by a list of known key names in the record and
in the dicts nested one or two levels inside it. Use ``ator-local survey FILE``
to see how a new collection's records are shaped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterator

AAC_PREFIX = "annas_archive_meta__aacid__"
BYTEOFFSETS = "torrents_byteoffsets_records"

TITLE = ("title", "title_best", "title_en", "title_cz", "book_title", "title_main", "titles")
AUTHOR = ("author", "authors", "author_best", "creator", "creators", "author_name", "authors_en")
PUBLISHER = ("publisher", "publisher_best", "publishers", "publisher_name")
YEAR = ("year", "year_best", "publication_year", "publisheddate", "date_published",
        "publication_date", "pub_date", "issued", "date")
LANGUAGE = ("language", "languages", "language_codes", "lang")
ISBN = ("isbn", "isbns", "isbn13", "isbn10", "isbn_13", "isbn_10", "isbns_multiple",
        "industryidentifiers", "identifiers_unified", "identifiers")
EXTENSION = ("extension", "extension_best", "ext", "file_extension", "format")
FILESIZE = ("filesize", "filesize_reported", "filesize_best", "file_size", "size", "bytes")
MD5 = ("md5", "md5_reported", "md5_best")
IDENTS = {"zlibrary_id": "zlib", "ia_id": "ia"}  # ids shared between a collection's records and files

MD5_RE = re.compile(r"[0-9a-f]{32}")
YEAR_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
ISBN_RE = re.compile(r"(?<![0-9Xx])(?:97[89][0-9]{10}|[0-9]{9}[0-9Xx])(?![0-9Xx])")
EXT_RE = re.compile(r"[a-z0-9]{1,6}")
CJK_RE = re.compile(r"([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
MAX_TEXT = 500


@dataclass(frozen=True, slots=True)
class Record:
    key: str
    source: str
    ident: str | None
    title: str | None
    author: str | None
    publisher: str | None
    year: str | None
    language: str | None
    isbn: str | None
    extension: str | None
    filesize: int | None
    md5: str | None


@dataclass(frozen=True, slots=True)
class FileRef:
    key: str
    md5: str | None
    ident: str | None
    torrent: str
    path: str | None
    byte_start: int | None


# ---- names ---------------------------------------------------------------
def collection_of(filename: str) -> str:
    """annas_archive_meta__aacid__zlib3_records__2023...jsonl.seekable.zst -> zlib3_records"""
    if filename.startswith(AAC_PREFIX):
        return filename[len(AAC_PREFIX):].split("__", 1)[0]
    return re.sub(r"(\.(jsonl|json|tar|gz|tgz|zst|seekable))+$", "", filename)


# ---- text helpers ----------------------------------------------------------
def fts_text(value: str | None) -> str | None:
    """Space out CJK characters so the unicode61 tokenizer indexes them one by one."""
    if not value:
        return value
    return CJK_RE.sub(r" \1 ", value)


def _strings(value: Any, limit: int = 20) -> Iterator[str]:
    """Flatten strings out of nested lists/dicts (dicts: prefer name/value/text/identifier)."""
    stack = [value]
    while stack and limit > 0:
        v = stack.pop(0)
        if isinstance(v, str):
            limit -= 1
            yield v
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            limit -= 1
            yield str(v)
        elif isinstance(v, list):
            stack.extend(v[:limit])
        elif isinstance(v, dict):
            for k in ("name", "value", "text", "identifier", "title"):
                if k in v:
                    stack.append(v[k])
                    break
            else:
                stack.extend(x for x in v.values() if isinstance(x, (str, list, dict)))


def _text(value: Any, sep: str = "; ") -> str | None:
    seen, parts = set(), []
    for s in _strings(value, limit=10):
        s = " ".join(s.split())
        if s and s.lower() not in seen:
            seen.add(s.lower())
            parts.append(s)
    out = sep.join(parts)
    return out[:MAX_TEXT] or None


def _isbn10_ok(s: str) -> bool:
    total = sum((10 - i) * (10 if c in "Xx" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0 and all(c.isdigit() for c in s[:9])


def _isbn13_ok(s: str) -> bool:
    return sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s)) % 10 == 0


def isbn10_to_13(s: str) -> str:
    core = "978" + s[:9]
    check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)


def normalize_isbns(values: Any) -> list[str]:
    """Valid ISBN-13s (ISBN-10s converted), in order of appearance, without duplicates."""
    out: list[str] = []
    for s in _strings(values, limit=40):
        for raw in ISBN_RE.findall(s.replace("-", "").replace(" ", "")):
            raw = raw.upper()
            if len(raw) == 13 and _isbn13_ok(raw):
                isbn = raw
            elif len(raw) == 10 and _isbn10_ok(raw):
                isbn = isbn10_to_13(raw)
            else:
                continue
            if isbn not in out:
                out.append(isbn)
    return out


def _md5(value: Any) -> str | None:
    if isinstance(value, str):
        v = value.strip().lower()
        if MD5_RE.fullmatch(v):
            return v
    return None


def _int(value: Any, minimum: int = 1) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= minimum else None


# ---- lookup ----------------------------------------------------------------
class _Fields:
    """Case-insensitive key lookup over a record and the dicts nested inside it."""

    __slots__ = ("scopes",)

    def __init__(self, obj: dict):
        scopes = [obj]
        for v in obj.values():
            if isinstance(v, dict):
                scopes.append(v)
        for scope in scopes[1:]:
            for v in scope.values():
                if isinstance(v, dict) and len(scopes) < 12:
                    scopes.append(v)
        self.scopes = [{k.lower(): v for k, v in s.items() if isinstance(k, str)} for s in scopes]

    def get(self, names: tuple[str, ...]) -> Any:
        for scope in self.scopes:
            for name in names:
                v = scope.get(name)
                if v not in (None, "", [], {}):
                    return v
        return None


def extract(rec: Any, collection: str, fallback_key: str) -> tuple[Record | None, FileRef | None]:
    """One parsed JSON record -> (searchable record or None, file location or None)."""
    if not isinstance(rec, dict):
        return None, None
    aacid = rec.get("aacid")
    key = aacid if isinstance(aacid, str) and aacid else fallback_key
    meta = rec.get("metadata") if aacid else rec
    if not isinstance(meta, dict):
        meta = {}

    if collection == BYTEOFFSETS:
        md5, torrent = _md5(meta.get("md5")), meta.get("torrent_filename")
        if md5 and isinstance(torrent, str) and torrent:
            return None, FileRef(f"bo:{md5}:{torrent}", md5, None, torrent, None, _int(meta.get("byte_start"), 0))
        return None, None

    f = _Fields(meta)
    md5 = _md5(f.get(MD5))
    ident = None
    for k, prefix in IDENTS.items():
        v = meta.get(k)
        if v not in (None, ""):
            ident = f"{prefix}:{v}"
            break

    file_ref = None
    folder = rec.get("data_folder")
    if isinstance(folder, str) and folder:
        file_ref = FileRef(key, md5, ident, folder + ".torrent", f"{folder}/{key}", None)

    title = _text(f.get(TITLE), sep=" / ")
    isbns = normalize_isbns(f.get(ISBN))
    if not title and not isbns:
        return None, file_ref

    year = None
    for s in _strings(f.get(YEAR), limit=3):
        m = YEAR_RE.search(s)
        if m:
            year = m.group(1)
            break
    ext = _text(f.get(EXTENSION))
    ext = ext.lower().lstrip(".") if ext else None
    record = Record(
        key=key,
        source=collection,
        ident=ident,
        title=title,
        author=_text(f.get(AUTHOR)),
        publisher=_text(f.get(PUBLISHER)),
        year=year,
        language=_text(f.get(LANGUAGE), sep=", "),
        isbn=" ".join(isbns) or None,
        extension=ext if ext and EXT_RE.fullmatch(ext) else None,
        filesize=_int(f.get(FILESIZE)),
        md5=md5,
    )
    return record, file_ref
