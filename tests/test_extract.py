from ator_local.extract import collection_of, extract, fts_text, normalize_isbns

from conftest import zlib_file, zlib_record


def test_collection_names():
    assert collection_of("annas_archive_meta__aacid__zlib3_records__20240809T171652Z--20261118T180605Z"
                         ".jsonl.seekable.zst") == "zlib3_records"
    assert collection_of("annas-archive-ia-2023-06-metadata-json.tar.gz") == "annas-archive-ia-2023-06-metadata-json"


def test_zlib_record():
    rec, ref = extract(zlib_record(22430000, "Els nens de la senyora Zlatin"), "zlib3_records", "f:1")
    assert ref is None
    assert rec.key.startswith("aacid__zlib3_records__")
    assert (rec.title, rec.author, rec.publisher, rec.year) == (
        "Els nens de la senyora Zlatin", "Hélène Gaudy", "Edicions de 1984", "2022")
    assert (rec.language, rec.isbn, rec.extension, rec.filesize) == ("catalan", "9788418858505", "epub", 483359)
    assert rec.md5 == f"{22430000:032x}" and rec.ident == "zlib:22430000"


def test_zlib_file_gives_location():
    rec, ref = extract(zlib_file(22430000), "zlib3_files", "f:1")
    assert rec is None
    assert ref.torrent == "annas_archive_data__aacid__zlib3_files__20230808T051503Z--20230809T223215Z.torrent"
    assert ref.path.endswith("/aacid__zlib3_files__20230808T051503Z__22430000__f22430000")
    assert ref.ident == "zlib:22430000"


def test_byteoffsets():
    rec, ref = extract({"aacid": "a", "metadata": {"md5": "A" * 32, "torrent_filename": "x.torrent",
                                                   "byte_start": 4096}}, "torrents_byteoffsets_records", "f:1")
    assert rec is None and (ref.md5, ref.torrent, ref.byte_start) == ("a" * 32, "x.torrent", 4096)


def test_nested_google_books_shape():
    obj = {"aacid": "g1", "metadata": {"id": "x", "volumeInfo": {
        "title": "Dune", "authors": ["Frank Herbert"], "publishedDate": "1990-09-01",
        "industryIdentifiers": [{"type": "ISBN_10", "identifier": "0306406152"}], "language": "en"}}}
    rec, _ = extract(obj, "gbooks_records", "f:1")
    assert (rec.title, rec.author, rec.year, rec.isbn, rec.language) == (
        "Dune", "Frank Herbert", "1990", "9780306406157", "en")


def test_plain_json_dump_uses_fallback_key():
    obj = {"metadata": {"title": "Odyssey", "creator": ["Homer", "E. V. Rieu"], "date": "c. 1946"}}
    rec, _ = extract(obj, "ia", "dump.tar.gz:item.json")
    assert rec.key == "dump.tar.gz:item.json" and rec.author == "Homer; E. V. Rieu" and rec.year == "1946"


def test_records_without_title_or_isbn_and_junk_are_skipped():
    assert extract({"aacid": "x", "metadata": {"zlibrary_id": 5}}, "zlib3_records", "f") == (None, None)
    assert extract({"aacid": "x", "metadata": ["not", "a", "dict"]}, "c", "f") == (None, None)
    assert extract("just a string", "c", "f") == (None, None)


def test_isbns_are_validated_and_normalised():
    assert normalize_isbns(["978-0-14-044913-6", "0140449132", "9780140449130", "garbage"]) == ["9780140449136"]


def test_cjk_is_spaced_for_the_tokenizer():
    assert fts_text("三体 Trilogy").split() == ["三", "体", "Trilogy"]
