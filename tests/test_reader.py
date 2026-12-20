import gzip
import io
import json
import tarfile

from ator_local import reader

from conftest import AAC, write_seekable


def test_multi_frame_seekable_reads_every_frame(tmp_path):
    p = write_seekable(tmp_path / f"{AAC}x_records__a--b.jsonl.seekable.zst", [{"aacid": str(i)} for i in range(2300)])
    assert reader.kind(p) == "jsonl"
    assert [obj["aacid"] for _, obj in reader.iter_records(p)] == [str(i) for i in range(2300)]
    assert not reader.looks_truncated(p)


def test_missing_seek_table_is_flagged(tmp_path):
    p = write_seekable(tmp_path / "x.jsonl.seekable.zst", [{"a": 1}], footer=False)
    assert reader.looks_truncated(p)


def test_gzip_jsonl_skips_bad_lines(tmp_path):
    p = tmp_path / "isbndb.jsonl.gz"
    with gzip.open(p, "wt") as f:
        f.write('{"title": "A"}\nnot json\n\n{"title": "B"}\n')
    assert [o["title"] for _, o in reader.iter_records(p)] == ["A", "B"]


def test_tar_gz_of_json_files(tmp_path):
    p = tmp_path / "ia-metadata-json.tar.gz"
    with tarfile.open(p, "w:gz") as tar:
        for name in ("a.json", "b.json", "notes.txt"):
            data = json.dumps({"metadata": {"title": name}}).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    keys = [k for k, _ in reader.iter_records(p)]
    assert keys == ["ia-metadata-json.tar.gz:a.json", "ia-metadata-json.tar.gz:b.json"]


def test_unsupported_formats():
    from pathlib import Path
    assert reader.kind(Path("pilimi-zlib2-index-2022-08-24-fixed.sql.gz")) is None
    assert reader.kind(Path("covers-2022-12.tar.part")) is None
