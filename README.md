# ator-local

Self-hosted search over Anna's Archive metadata torrents, using the
[ATor](https://github.com/Project-ELYX/ATor) dashboard as the UI.

It runs as one image with two commands:

- **`index`** works with your existing qBittorrent. It reads ATor's live torrent list,
  adds the metadata torrents to qBittorrent in priority waves (zlib first), and indexes
  each one into SQLite full-text search as soon as qBittorrent reports it finished.
- **`serve`** serves the ATor site with working Book Search, plus a status panel that
  shows what the indexer and downloads are actually doing.

```
ATor torrent list ──> indexer ──adds torrents──> qBittorrent ──writes──> /downloads
                         │  <──"finished?"────────────┘                      │
                         └──reads finished files (read-only) <───────────────┘
                         └──writes──> /data/index.db <──reads── search ──> browser
```

## What gets downloaded

`index` follows [ATor's data branch](https://github.com/Project-ELYX/ATor/tree/data), which
lists all 141 of Anna's metadata torrents with seeder counts refreshed every two hours.
Most collections are released as cumulative snapshots, and Anna marks older ones obsolete
when a newer one contains the same records. So the default policy (`ATOR_TORRENTS=current`)
takes:

- every current metadata torrent, and
- for each collection whose current snapshot has no seeders, the newest older snapshot that
  does have seeders.

That's about 56 torrents and 1.4 TB. Overlap between snapshots doesn't matter because records
are de-duplicated by `aacid`. Run `ator-local plan` to see the exact list.

Torrents are added in waves: **zlib**, then the **byte-offsets map**, then **other AAC
collections**, then **other dumps**, then **cover images**. The next wave starts when the
earlier ones have finished, or are at least an hour old with nothing still downloading, or
are a day old. Waves work even when qBittorrent's own queue is turned off.

## What gets indexed

Every finished metadata torrent in qBittorrent is indexed, including ones you added
yourself. Supported formats:

- `.jsonl`, `.jsonl.gz`, `.jsonl.zst` and `.jsonl.seekable.zst` (all of Anna's AAC collections)
- `.tar` and `.tar.gz` archives of JSON files

SQL dumps (`pilimi-zlib*-index`, `isbn-cerlalc`) and cover images are downloaded and seeded
but not indexed. They show up as "skipped" on the status panel.

Results show where to get the file when that's known:

- AAC `*_files` records give the data torrent (`data_folder`) and the file's path inside it.
  They're matched to catalogue records by md5, or by the collection id shared between the two
  (for example zlib's `zlibrary_id`).
- The byte-offsets collection fills in more locations by md5.

Catalogue-only sources (WorldCat, Goodreads and so on) describe books rather than files, so
most of their results have no torrent.

Fields are found by key name anywhere in a record, so new collections mostly just work. To see
how a file's records are shaped, run `ator-local survey FILE`.

## TrueNAS setup

These steps match the NAS this was written for: TrueNAS 25.04, with the `qbittorrent-safe`
app on host port 30024 and downloads in `/mnt/master/apps/qBittorrent/downloads`.

1. **Data folder.** In Datasets, select `apps` › Add Dataset, name it `ator`, choose the
   **Apps** preset, and save. This creates `/mnt/master/apps/ator`, writable by the apps user.

2. **Image.** Push this repo to GitHub. The workflow tests it and publishes
   `ghcr.io/<you>/ator-local`. Make that package public, or add GHCR credentials to TrueNAS.
   To use Docker Hub instead, see Publishing below.

3. **App.** Go to Apps › Discover Apps › ⋮ › Install via YAML and paste `compose.yaml`.
   Fill in your image name and qBittorrent password. To keep the password out of the app
   config, mount a file instead and set `ATOR_QBIT_PASSWORD_FILE`.

4. **Check it.** Open `http://<nas>:30090/search/`. Within a minute the panel should say
   that wave 1 has started, and the indexer log should say how many torrents it added. In
   qBittorrent the new torrents are in the `ator-metadata` category, saved to
   `/downloads/ator-metadata`.

To see what would be fetched before installing:

```sh
docker run --rm ghcr.io/<you>/ator-local plan
```

## Configuration

All settings are environment variables.

| Variable | Default | |
|---|---|---|
| `ATOR_QBIT_URL` | *(unset: folder mode)* | qBittorrent Web UI, e.g. `http://host.docker.internal:30024` |
| `ATOR_QBIT_USERNAME` / `ATOR_QBIT_PASSWORD` | | `ATOR_QBIT_PASSWORD_FILE` reads the password from a file |
| `ATOR_QBIT_SAVE_PATH` | `/downloads/ator-metadata` | where new torrents are saved, as qBittorrent sees it |
| `ATOR_QBIT_CATEGORY` | `ator-metadata` | |
| `ATOR_QBIT_PATH_MAP` | *(none)* | `/qbit/path:/local/path`, if downloads aren't mounted at the same path |
| `ATOR_TORRENTS` | `current` | `current`, `all` (adds obsolete snapshots too, about 2.7 TB) or `none` |
| `ATOR_TORRENTS_EXCLUDE` | | comma-separated name fragments, e.g. `covers,thumbs` |
| `ATOR_TORRENT_LIST_URL` | ATor data branch | also accepts Anna's `torrents.json` format |
| `ATOR_WAVE_MIN_WAIT` / `ATOR_WAVE_MAX_WAIT` | `1h` / `24h` | wave timing |
| `ATOR_LIST_REFRESH` / `ATOR_SCAN_INTERVAL` | `6h` / `5m` | |
| `ATOR_DATA_DIR` | `/data` | `index.db` and `status.json` |
| `ATOR_METADATA_DIR` / `ATOR_MIN_FILE_AGE` | `/metadata` / `5m` | folder mode only |
| `ATOR_SQLITE_CACHE_MB` | `1024` | |
| `ATOR_MERGE_BUDGET` | `10m` | per idle cycle, time spent merging the search index (fewer disk reads per search); `0` turns it off |
| `ATOR_PORT` / `ATOR_RATE_LIMIT_PER_MIN` | `8080` / `120` | `serve` |

**Folder mode.** Without `ATOR_QBIT_URL`, `index` indexes files in `ATOR_METADATA_DIR` once
they haven't changed for `ATOR_MIN_FILE_AGE`. Only use it if your client keeps unfinished
downloads elsewhere or names them `*.!qB`. Otherwise half-downloaded files would be read.

## API

- `GET /api/search?q=...&limit=20&offset=0`: every word must match. ISBN-10 and ISBN-13 work
  with or without hyphens, and CJK titles are searched character by character.
- `GET /api/status`: indexer and download progress.
- `GET /healthz`

## Publishing

`.github/workflows/image.yml` runs the tests, then builds the image and pushes it to
`ghcr.io/<owner>/<repo>` on pushes to `main` and on `v*` tags. To also push to Docker Hub, set:

- the repository variable `DOCKERHUB_IMAGE` (for example `yourname/ator-local`), and
- the secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`.

The ATor UI is pinned to a tested upstream commit with the `ATOR_REF` build argument.

## Updating

1. Upload the changed files to the GitHub repo (dragging the whole folder again replaces them).
2. On GitHub, go to Releases › Draft a new release, create a tag such as `v0.2.0`, and publish.
   The workflow builds `ghcr.io/<you>/ator-local:0.2.0`.
3. In TrueNAS, open Apps › ator › Edit, change both `image:` tags to the new version, and save.
   A new tag makes TrueNAS download the new image.

The database carries over. New versions add what they need on startup.

## How it stays fast on hard drives

- Each search runs a handful of batched queries (full-text, the records, then torrent
  locations), not several queries per result.
- The byte-offsets map (hundreds of millions of rows) is appended without an index, and the
  index is built once at the end. Keeping a random-order index up to date while loading
  costs a disk seek per row.
- When there's nothing to index, the indexer merges the full-text index's segments. Every
  search word is looked up once per segment, and bulk loading leaves dozens of them.
- Re-scraped copies of the same book (same zlib or IA id, or the same md5) are shown once.

## Development

```sh
pip install -e '.[test]'
pytest
ATOR_DATA_DIR=./data ATOR_SITE_DIR=../ATor/docs ator-local serve
```

The tests use a fake qBittorrent Web API and synthetic multi-frame `.seekable.zst` files.
They haven't yet been run against Anna's real metadata files. Running `ator-local survey`
on a real file is the quickest way to check field coverage for a collection.
