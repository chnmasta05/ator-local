"""Command line: ator-local {serve,index,plan,survey}."""

from __future__ import annotations

import argparse
import collections
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__, reader, torrents
from .config import Settings


def cmd_serve(args, settings: Settings) -> None:
    from .server import serve
    serve(settings)


def cmd_index(args, settings: Settings) -> None:
    from .indexer import Indexer
    indexer = Indexer(settings)
    if args.once:
        indexer.cycle()
    else:
        indexer.run()


def cmd_plan(args, settings: Settings) -> None:
    """Show which metadata torrents would be fetched, by priority wave."""
    listed = torrents.fetch_list(settings.torrent_list_url)
    wanted = torrents.plan(listed, settings.torrent_policy, settings.torrent_exclude)
    for i, wave in enumerate(torrents.waves(wanted), 1):
        print(f"wave {i}: {len(wave)} torrents, {sum(t.size for t in wave) / 1e9:,.1f} GB")
        for t in wave:
            flag = "old" if t.obsolete else "   "
            print(f"   {flag} {t.seeders:>4} seeders {t.size / 1e9:>8.1f} GB  {t.name}")
    print(f"total: {len(wanted)} torrents, {sum(t.size for t in wanted) / 1e12:.2f} TB "
          f"(policy={settings.torrent_policy}; list has {len(listed)} metadata torrents)")


def cmd_survey(args, settings: Settings) -> None:
    """Key paths and extracted fields for the first records of a file, to tune extraction."""
    from .extract import collection_of, extract
    path = Path(args.file)
    collection = collection_of(path.name)
    keys: collections.Counter = collections.Counter()
    samples = []
    n = 0
    for fallback, obj in reader.iter_records(path):
        n += 1
        stack = [("", obj)]
        while stack:
            prefix, v = stack.pop()
            if isinstance(v, dict):
                for k, x in v.items():
                    stack.append((f"{prefix}.{k}" if prefix else k, x))
            else:
                keys[prefix] += 1
        if len(samples) < args.samples:
            rec, ref = extract(obj, collection, fallback)
            samples.append({"raw": obj, "record": rec and asdict(rec), "file": ref and asdict(ref)})
        if n >= args.records:
            break
    print(f"{path.name}: collection={collection}, {n} records sampled\n")
    for k, c in keys.most_common(60):
        print(f"{c:>8}  {k}")
    for s in samples:
        print("\n" + json.dumps(s, ensure_ascii=False, indent=1, default=str)[:3000])


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="ator-local", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="serve the ATor site with search")
    s = sub.add_parser("index", help="fetch metadata torrents via qBittorrent and index finished files")
    s.add_argument("--once", action="store_true", help="run one cycle and exit")
    sub.add_parser("plan", help="list the metadata torrents that would be fetched")
    s = sub.add_parser("survey", help="show how a metadata file's records are shaped")
    s.add_argument("file")
    s.add_argument("--records", type=int, default=2000)
    s.add_argument("--samples", type=int, default=3)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    {"serve": cmd_serve, "index": cmd_index, "plan": cmd_plan, "survey": cmd_survey}[args.command](args, settings)


if __name__ == "__main__":
    main()
