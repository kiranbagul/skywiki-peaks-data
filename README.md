# skywiki-peaks-data

Names of peaks, volcanoes, hills, passes, saddles, ridges, glaciers and mountain ranges from OpenStreetMap, split into one small TSV file per 1°×1° cell. The SkyWiki Android app uses them for its "Peaks & terrain" layer, offline once downloaded.

Published on GitHub Pages: <https://kiranbagul.github.io/skywiki-peaks-data/>. The account's user site has the custom domain `www.kiranbagul.com`, so this URL answers with a 301 to <https://www.kiranbagul.com/skywiki-peaks-data/>. Clients must follow redirects (or use the second URL).

```
index.json                      build version and totals
v1/tiles/N27/E086.tsv           features with floor(lat)=27, floor(lon)=86
```

A missing cell file (HTTP 404) means "no named features in that cell".

## Cell paths

`<N|S><2-digit |floor(lat)|>/<E|W><3-digit |floor(lon)|>.tsv`. South and west use the floor: lat -2.3 is `S03`, lon -70.2 is `W071`. Lat 0..1 is `N00`, lon 0..1 is `E000`. The cell is computed from the 5-decimal lat/lon written in the file.

## TSV format

UTF-8, `\n` line endings, tab-separated, header line first, exactly these 12 columns:

```
osm_id	kind	lat	lon	ele_m	name	name_en	alt_names	wikidata	wikipedia	prominence_m	range
```

| Column | Meaning |
|---|---|
| `osm_id` | One integer: `OSM id * 4 + type code` (node 0, way 1, relation 2). Decode with `id = osm_id >> 2`, `type = osm_id & 3`. |
| `kind` | `peak`, `volcano`, `hill`, `saddle`, `ridge`, `range` (`natural=mountain_range`), `glacier`, `pass` (`mountain_pass=yes`; wins over `natural=saddle`; a `natural` value of peak/hill/etc. wins over `mountain_pass`). |
| `lat`, `lon` | 5 decimals. Nodes: the node. Ways and relations: the Overpass `center` (centre of the bounding box). |
| `ele_m` | Integer metres from the `ele` tag. Accepts `8848`, `8848 m`, `8,848`, `8848.86`, `29032 ft`, `29032'`. Empty if missing, unparseable, ambiguous (`8.848`) or outside -500..9000. |
| `name` | `name` tag. Features without a name are not included. |
| `name_en` | `name:en`, empty if equal to `name`. |
| `alt_names` | `alt_name`, `official_name`, `int_name` joined with `;`, deduplicated, without `name`/`name_en`. |
| `wikidata` | Q-id only, e.g. `Q513`. |
| `wikipedia` | `lang:Title`, e.g. `en:Mount Everest`. |
| `prominence_m` | Integer metres from the `prominence` tag, else empty. |
| `range` | Name (`name:en` if present) of the mountain range the feature lies in (inside a closed range polygon, smallest wins) or within 10 km of (nearest range line wins). Empty when unknown, and always empty for `kind=range`. |

Values never contain tabs or newlines (replaced by a space, then trimmed). Rows are sorted by kind (`peak`, `volcano`, `pass`, `saddle`, `hill`, `ridge`, `glacier`, `range`), then elevation descending (no elevation last), then name.

`index.json`:

```json
{"schema":1,"version":20261128,"built":"2026-11-28T10:00:00Z","cells":0,"features":0,"bytes":0,"counts":{"peak":0}}
```

`version` is the build date as YYYYMMDD. `bytes` is the total size of all tile files (uncompressed). There is no per-cell list.

## Building

Python 3.9, standard library only.

```sh
python3 scripts/test_build_tiles.py                       # unit tests
python3 scripts/build_tiles.py --bbox 26,84,29,89         # region (S,W,N,E, whole degrees)
python3 scripts/build_tiles.py --resume                   # whole world, lat -60..84, resumable
python3 scripts/build_tiles.py --index-only               # rewrite site/index.json from tiles on disk
```

Options: `--out site` (output), `--raw build/raw` (checkpoints), `--resume` (reuse existing checkpoints), `--pause 2` (seconds between requests), `--max-seconds N` (stop starting new chunks after N seconds, exit code 3), `--endpoint URL` (repeatable).

The world is processed in 10°×10° chunks. For each chunk the script runs two Overpass queries (features with `out tags center`, then mountain ranges with `out geom`), one at a time, and stores the result in `build/raw/<S>_<W>_<N>_<E>.json`. With `--resume`, chunks that already have a checkpoint are not fetched again. On a timeout or out-of-memory answer the box is split into 4 sub-boxes, recursively. On 429/502/503 it backs off 30 s, 60 s, 120 s ... and alternates between `overpass-api.de` and `overpass.private.coffee`. Each chunk owns the points inside `[S,N) × [W,E)`, so chunks never duplicate rows. Exit codes: 0 ok, 2 some chunk failed, 3 stopped by `--max-seconds`.

## Publishing

`scripts/publish.sh` copies `site/` into a temporary directory, creates an orphan `gh-pages` branch with one commit, and force-pushes only that branch to the repo. `main` holds code only; `site/v1/` and `site/index.json` are git-ignored.

```sh
scripts/publish.sh
```

Pages must be enabled once with source branch `gh-pages`, path `/`.

## GitHub Action

`.github/workflows/build.yml` runs on the first day of every third month and on demand. It builds 12 longitude bands of 30° as a matrix (2 at a time, one request at a time per job), then merges them, writes `index.json` and publishes `gh-pages`.

- Each band job stops starting new chunks after 17000 s (4 h 43 min) so that it finishes inside the 6 h job limit. Raw checkpoints are cached per quarter and band (`actions/cache`), so "Re-run failed jobs" continues where it stopped. The publish job only runs when all 12 bands succeed.
- The Overpass public servers are shared. If they are at capacity the job waits and retries.
- Raw checkpoints are kept for the current quarter only, because the cache key contains the quarter.

## Attribution and licence

Contains information from OpenStreetMap, © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). The tiles are a derived database under ODbL 1.0. The scripts are MIT. See [LICENSE](LICENSE).
