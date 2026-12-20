from ator_local import torrents
from ator_local.torrents import Torrent, advance, parse_list, plan, waves


def T(name, size=1, seeders=1, obsolete=False, group="other_metadata", btih=None):
    btih = btih or f"{abs(hash(name)) % 16**40:040x}"
    return Torrent(btih, name, group, size, seeders, obsolete, f"magnet:?xt=urn:btih:{btih}&dn={name}")


ZR = "annas_archive_meta__aacid__zlib3_records__"


def test_parse_both_list_formats():
    triage = {"rows": [{"btih": "A" * 40, "name": "m.torrent", "source": "zlib", "data_size_gb": 1.5,
                        "is_metadata": True, "live_seeders": 3, "obsolete": False,
                        "magnet": "magnet:?xt=urn:btih:" + "A" * 40},
                       {"btih": "b" * 40, "name": "data.torrent", "is_metadata": False, "magnet": "magnet:?x"}]}
    anna = [{"display_name": "m2.torrent", "group_name": "worldcat", "data_size": 10, "is_metadata": True,
             "seeders": 0, "obsolete": True, "magnet_link": "magnet:?xt=urn:btih:" + "c" * 40}]
    (a,) = parse_list(triage)
    assert (a.btih, a.size, a.seeders, a.group) == ("a" * 40, 1_500_000_000, 3, "zlib")
    (c,) = parse_list(anna)
    assert (c.btih, c.obsolete, c.name) == ("c" * 40, True, "m2.torrent")


def test_current_policy_adds_newest_seeded_snapshot_when_current_is_dead():
    snaps = [
        T(ZR + "20240809T171652Z--20251027T190001Z.jsonl.seekable.zst.torrent", seeders=9, obsolete=True),
        T(ZR + "20240809T171652Z--20260706T193143Z.jsonl.seekable.zst.torrent", seeders=4, obsolete=True),
        T(ZR + "20230808T014342Z--20240322T220922Z.jsonl.zst.torrent", seeders=2, obsolete=True),
        T(ZR + "20260913T213218Z--20261118T180605Z.jsonl.seekable.zst.torrent", seeders=0),
    ]
    chosen = [t.name for t in plan(snaps)]
    assert chosen == [snaps[1].name, snaps[3].name]
    assert len(plan(snaps, "all")) == 4 and plan(snaps, "none") == []


def test_live_current_snapshot_needs_no_fallback():
    snaps = [T("annas_archive_meta__aacid__goodreads_records__20240913T115838Z--20240913T115838Z.jsonl"
               ".seekable.zst.torrent", seeders=8),
             T("annas_archive_meta__aacid__goodreads_records__20230101T000000Z--20230101T000000Z.jsonl"
               ".seekable.zst.torrent", seeders=8, obsolete=True)]
    assert [t.name for t in plan(snaps)] == [snaps[0].name]


def test_priority_waves_and_exclude():
    ts = [T("covers-2022-12.torrent", size=300), T("isbndb_2022_09.torrent", size=4),
          T("annas_archive_meta__aacid__torrents_byteoffsets_records__a--b.jsonl.seekable.zst.torrent"),
          T("annas_archive_meta__aacid__worldcat__a--b.jsonl.seekable.zst.torrent", size=280),
          T("pilimi-zlib2-index-2022-08-24-fixed.torrent", group="zlib")]
    names = [[t.name.split("__")[2] if "__" in t.name else t.name for t in w] for w in waves(plan(ts))]
    assert names == [["pilimi-zlib2-index-2022-08-24-fixed.torrent"], ["torrents_byteoffsets_records"],
                     ["worldcat"], ["isbndb_2022_09.torrent"], ["covers-2022-12.torrent"]]
    assert all("covers" not in t.name for t in plan(ts, exclude=["covers"]))


class StubClient:
    def __init__(self):
        self.added = []

    def ensure_category(self, name, path):
        pass

    def add(self, magnets, save_path, category, tags):
        self.added.extend(magnets)


def test_waves_are_added_one_at_a_time():
    z, w = T("pilimi-zlib2-index.torrent", group="zlib"), T("worldcat_records.torrent")
    client, started, present = StubClient(), {}, {}
    go = dict(save_path="/d", category="c", started=started, min_wait=10, max_wait=100)
    assert advance(client, [z, w], present, now=0, **go) == [z]
    present[z.btih] = {"state": "metaDL"}  # still finding peers: too early to judge
    assert advance(client, [z, w], present, now=5, **go) == []
    present[z.btih] = {"state": "downloading"}
    assert advance(client, [z, w], present, now=50, **go) == []
    present[z.btih] = {"state": "stalledDL"}  # nothing moving in wave 1 any more
    assert advance(client, [z, w], present, now=60, **go) == [w]


def test_a_finished_wave_unblocks_immediately():
    z, w = T("pilimi-zlib2-index.torrent", group="zlib"), T("worldcat_records.torrent")
    client, started = StubClient(), {0: 0.0}
    present = {z.btih: {"state": "stalledUP", "progress": 1}}
    assert advance(client, [z, w], present, "/d", "c", started, now=1, min_wait=10, max_wait=100) == [w]


def test_a_busy_wave_stops_blocking_after_max_wait():
    z, w = T("pilimi-zlib2-index.torrent", group="zlib"), T("worldcat_records.torrent")
    client, started = StubClient(), {0: 0.0}
    present = {z.btih: {"state": "downloading"}}
    assert advance(client, [z, w], present, "/d", "c", started, now=101, min_wait=10, max_wait=100) == [w]


def test_completion_states():
    assert torrents.is_complete({"progress": 1, "state": "stoppedUP"})
    assert not torrents.is_complete({"progress": 1, "state": "checkingUP"})
    assert not torrents.is_complete({"progress": 0.5, "state": "downloading"})
