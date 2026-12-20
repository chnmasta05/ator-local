import json
import os
import time

import pytest

from ator_local import db
from ator_local.config import Settings
from ator_local.indexer import Indexer
from ator_local.server import Search

from conftest import AAC, write_seekable, zlib_file, zlib_record

ZLIB_REC = "a" * 40
ZLIB_FILES = "b" * 40
BYTEOFFSETS = "c" * 40
GOODREADS = "d" * 40
SQL_DUMP = "e" * 40


def triage_list(tmp_path):
    def row(btih, name, source="other_metadata", seeders=5):
        return {"btih": btih, "name": name, "source": source, "data_size_gb": 1, "is_metadata": True,
                "live_seeders": seeders, "obsolete": False, "magnet": f"magnet:?xt=urn:btih:{btih}&dn={name}"}
    rows = [
        row(ZLIB_REC, f"{AAC}zlib3_records__20240809T171652Z--20261118T180605Z.jsonl.seekable.zst.torrent", "zlib"),
        row(ZLIB_FILES, f"{AAC}zlib3_files__20230808T051503Z--20261118T165842Z.jsonl.seekable.zst.torrent", "zlib"),
        row(BYTEOFFSETS, f"{AAC}torrents_byteoffsets_records__20250712T225427Z--20250712T225427Z"
                         ".jsonl.seekable.zst.torrent"),
        row(GOODREADS, f"{AAC}goodreads_records__20240913T115838Z--20240913T115838Z.jsonl.seekable.zst.torrent"),
        row(SQL_DUMP, "pilimi-zlib2-index-2022-08-24-fixed.torrent", "zlib"),
        {"btih": "f" * 40, "name": "data.torrent", "is_metadata": False, "magnet": "magnet:?xt=urn:btih:" + "f" * 40},
    ]
    p = tmp_path / "swarm_triage.json"
    p.write_text(json.dumps({"rows": rows}))
    return p.as_uri()


@pytest.fixture
def setup(tmp_path, fake_qbit, site):
    downloads = tmp_path / "downloads"
    (downloads / "ator-metadata").mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / "data", site_dir=site, qbit_url=fake_qbit.url,
                        qbit_username="admin", qbit_password="secret",
                        qbit_save_path="/downloads/ator-metadata",
                        qbit_path_map=("/downloads", str(downloads)),
                        torrent_list_url=triage_list(tmp_path), scan_interval=0.01, wave_min_wait=0)
    return settings, downloads, fake_qbit


def test_full_cycle(setup):
    settings, downloads, qbit = setup
    ix = Indexer(settings)

    ix.cycle()  # wave 1: the three zlib torrents are added, nothing else yet
    assert set(qbit.torrents) == {ZLIB_REC, ZLIB_FILES, SQL_DUMP}
    assert qbit.categories == {"ator-metadata": "/downloads/ator-metadata"}

    meta = downloads / "ator-metadata"
    recs = [zlib_record(100 + i, f"Quantum Garden {i}") for i in range(1200)]
    recs.append(zlib_record(5000, "三体", isbns=["9787020002207"], author="刘慈欣"))
    write_seekable(meta / f"{AAC}zlib3_records__20240809T171652Z--20261118T180605Z.jsonl.seekable.zst", recs)
    write_seekable(meta / f"{AAC}zlib3_files__20230808T051503Z--20261118T165842Z.jsonl.seekable.zst",
                   [zlib_file(100 + i) for i in range(1200)])
    (meta / "pilimi-zlib2-index-2022-08-24-fixed").mkdir()
    (meta / "pilimi-zlib2-index-2022-08-24-fixed" / "dump.sql.gz").write_bytes(b"\x1f\x8b junk")
    qbit.finish(ZLIB_REC, "/downloads/ator-metadata/" + f"{AAC}zlib3_records__20240809T171652Z--20261118T180605Z"
                ".jsonl.seekable.zst")
    qbit.finish(ZLIB_FILES, "/downloads/ator-metadata/" + f"{AAC}zlib3_files__20230808T051503Z--20261118T165842Z"
                ".jsonl.seekable.zst")
    qbit.finish(SQL_DUMP, "/downloads/ator-metadata/pilimi-zlib2-index-2022-08-24-fixed")

    ix.cycle()  # indexes the finished zlib files; wave 1 is idle, so wave 2 (byte offsets) is added
    assert BYTEOFFSETS in qbit.torrents and GOODREADS not in qbit.torrents
    status = json.loads(settings.status_path.read_text())
    assert status["records"] == 1201 and status["sources"] == {"indexed": 2, "unsupported": 1}
    assert status["torrents"]["wanted"] == 5 and status["torrents"]["complete"] == 3

    search = Search(settings)
    code, body = search("quantum garden 7")
    assert code == 200 and body["results"][0]["title"] == "Quantum Garden 7"
    hit = body["results"][0]
    assert hit["torrent"].startswith("annas_archive_data__aacid__zlib3_files__")  # joined via zlibrary_id
    assert hit["file_path"].endswith("__107__f107") and hit["year"] == "2022" and hit["format"] == "epub"
    assert search("三体")[1]["results"][0]["author"] == "刘慈欣"
    assert search("978-7-02-000220-7")[1]["results"][0]["title"] == "三体"

    before = db.record_count(ix.conn)
    ix.cycle()  # nothing new: no re-indexing
    assert db.record_count(ix.conn) == before


def test_restart_reuses_saved_plan_when_list_unreachable(setup):
    settings, _, qbit = setup
    Indexer(settings).cycle()
    offline = Settings(**{**settings.__dict__, "torrent_list_url": "http://127.0.0.1:9/nope"})
    ix = Indexer(offline)
    ix.cycle()
    assert len(ix.plan) == 5
    assert json.loads(offline.status_path.read_text())["list_error"]


def test_folder_mode_without_qbittorrent(tmp_path, site):
    meta = tmp_path / "metadata"
    meta.mkdir()
    old = write_seekable(meta / f"{AAC}goodreads_records__a--b.jsonl.seekable.zst",
                         [{"aacid": f"g{i}", "metadata": {"title": f"Winter Light {i}"}} for i in range(10)])
    os.utime(old, (time.time() - 3600,) * 2)
    write_seekable(meta / f"{AAC}rgb_records__a--b.jsonl.seekable.zst", [{"aacid": "r", "metadata": {"title": "x"}}])
    (meta / "partial.jsonl.seekable.zst.!qB").write_bytes(b"")
    settings = Settings(data_dir=tmp_path / "data", metadata_dir=meta, site_dir=site, min_file_age=600)
    ix = Indexer(settings)
    ix.cycle()
    assert db.record_count(ix.conn) == 10  # the fresh file waits until it has settled


def test_bad_password_is_reported(setup):
    settings, _, _ = setup
    ix = Indexer(Settings(**{**settings.__dict__, "qbit_password": "wrong"}))
    with pytest.raises(Exception, match="rejected"):
        ix.cycle()
