# skywiki-peaks-data

Names of peaks, volcanoes, forts, hills, passes, saddles, ridges, glaciers, mountain ranges, caves, springs, waterfalls, lakes, viewpoints, shelters and villages from OpenStreetMap, split into one small TSV file per 1°×1° cell. The SkyWiki Android app uses them for its "Peaks & terrain" layer, offline once downloaded.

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
| `kind` | See "Kinds" below. |
| `lat`, `lon` | 5 decimals. Nodes: the node. Ways and relations: a representative point, see "Centre points". |
| `ele_m` | Integer metres from the `ele` tag (any kind; mostly peaks, forts, viewpoints, villages). Accepts `8848`, `8848 m`, `8,848`, `8848.86`, `29032 ft`, `29032'`. Empty if missing, unparseable, ambiguous (`8.848`) or outside -500..9000. |
| `name` | `name` tag. Features without a name are not included. |
| `name_en` | `name:en`, empty if equal to `name`. |
| `alt_names` | `alt_name`, `official_name`, `int_name` joined with `;`, deduplicated, without `name`/`name_en`. |
| `wikidata` | Q-id only, e.g. `Q513`. |
| `wikipedia` | `lang:Title`, e.g. `en:Mount Everest`. |
| `prominence_m` | Integer metres from the `prominence` tag, else empty. |
| `range` | Name (`name:en` if present) of the mountain range the feature lies in (inside a closed range polygon, smallest wins) or within 10 km of (nearest range line wins). Empty when unknown, and always empty for `kind=range`. |

Values never contain tabs or newlines (replaced by a space, then trimmed). Only named features are included.

### Kinds

| `kind` | OSM tags (all need a `name`) |
|---|---|
| `peak` | `natural=peak` |
| `volcano` | `natural=volcano` |
| `fort` | `historic=fort` or `historic=castle` (any `castle_type`). Wins over `natural=peak`/`hill` when both are present (many Sahyadri summits are forts). |
| `hill` | `natural=hill` |
| `pass` | `mountain_pass=yes`. Wins over `natural=saddle`; a `natural` value of peak/hill/etc. wins over `mountain_pass`. |
| `saddle` | `natural=saddle` |
| `ridge` | `natural=ridge` |
| `glacier` | `natural=glacier` |
| `range` | `natural=mountain_range` |
| `cave` | `natural=cave_entrance` |
| `spring` | `natural=spring` |
| `waterfall` | `waterway=waterfall` or `natural=waterfall` |
| `lake` | `natural=water` with `water=lake`, `reservoir` or `pond`; or `landuse=reservoir`. Nodes, ways and relations. |
| `shelter` | `amenity=shelter`, `tourism=alpine_hut`, `tourism=wilderness_hut` |
| `viewpoint` | `tourism=viewpoint` |
| `village` | `place=village` or `place=hamlet`, nodes only (towns and cities are not included) |

If an element has tags for several kinds, the precedence is: `fort` (over peak/hill), `pass` (over saddle or no `natural`), the other `natural` kinds, `waterfall`, `lake`, `shelter`, `viewpoint`, `village`.

### Row order

Rows are in four groups, in this order:

1. Summits (`peak`, `volcano`, `fort`, `hill`) in one list, by elevation descending (no elevation last), then kind, then name.
2. `pass`, by elevation descending, then name.
3. Landforms and features: `saddle`, `ridge`, `glacier`, `range`, `cave`, `spring`, `waterfall`, `lake`, `viewpoint`, in this kind order, each by elevation descending, then name.
4. Places: `shelter`, then `village`, each by elevation descending, then name.

### Centre points

Nodes use their own position. For ways and relations the PBF build (osmium GeoJSON geometry) uses:

- closed ways and multipolygons (lakes, ranges, glaciers, forts): the centre of the bounding box if it lies inside the polygon, otherwise the middle of the widest inside stretch of the horizontal line through that centre. For multipolygons the part with the largest bounding box is used. Holes are respected.
- lines (ridges, range lines, waterfalls): the point halfway along the line, so it lies on the line.

This is a cheap "point inside", not a true pole of inaccessibility. The Overpass mode (small `--bbox` fixes) uses Overpass `center`, the bounding box centre, which can lie outside a curved lake or range.

### Cell size limit

A cell file larger than 1,000,000 bytes (uncompressed) is written without its hamlets (`place=hamlet`). Villages and all other kinds stay. This is applied when a cell is written, so a cell is either complete or has no hamlets at all. The build log prints `cell N45/E007.tsv was ... bytes: dropped ... hamlets` for each case. If a cell is still above the limit without hamlets it is written as it is.

`index.json`:

```json
{"schema":1,"version":2026112803,"built":"2026-11-28T10:00:00Z","cells":0,"features":0,"bytes":0,"counts":{"peak":0}}
```

`version` is `YYYYMMDD * 100 + build number of that day` (`2026112803` is the third build on 2026-11-28), so a rebuild on the same day is still higher and phones refresh. The script takes the `index.json` already in the `--out` directory, and uses `max(today*100 + 1, previous version + 1)`. `--version N` forces a value. When building into a fresh directory, copy the live `index.json` there first (the GitHub Action does this). `bytes` is the total size of all tile files (uncompressed). There is no per-cell list.

## Building

Python 3.9, standard library only. The PBF source also needs [osmium-tool](https://osmcode.org/osmium-tool/) (`brew install osmium-tool`).

```sh
python3 scripts/test_build_tiles.py                       # unit tests

# From Geofabrik extracts (large areas; reliable)
python3 scripts/build_tiles.py --geofabrik-world          # all continents, in the background: see below
python3 scripts/build_tiles.py --geofabrik europe/alps    # one extract (any Geofabrik path)
python3 scripts/build_tiles.py --pbf my.osm.pbf           # a local file
python3 scripts/build_tiles.py --merge-pbf --bbox 26,84,29,89 --out site   # merge finished extracts, only these cells

# From Overpass (small areas, bug fixes)
python3 scripts/build_tiles.py --bbox 26,84,29,89         # region (S,W,N,E, whole degrees, repeatable)

python3 scripts/build_tiles.py --index-only               # rewrite index.json from tiles on disk
```

### PBF mode

Data comes from the [Geofabrik](https://download.geofabrik.de/) extracts of OpenStreetMap (updated daily). `--geofabrik-world` processes `asia`, `europe`, `russia`, `north-america`, `south-america`, `africa`, `australia-oceania`, `central-america`, `antarctica`, one at a time. Russia is its own top-level extract on Geofabrik and is in neither `asia` nor `europe`.

For each extract (`build/pbf/<name>/`):

1. Download `<region>-latest.osm.pbf` to `source.osm.pbf` (resumable with HTTP Range; the dated file behind `latest` is pinned for the resume; md5 checked against Geofabrik's `.md5`).
2. `osmium tags-filter -R` with the expressions in `FILTER_EXPRESSIONS` (one pass), a second `tags-filter -R ... nwr/name` (named only), then `osmium getid -r -t -I` to pull those objects with their member ways and nodes from the source. Result: `filtered.osm.pbf`. The source `.pbf` is deleted. Peak disk use is about the size of the biggest download (`europe` is 35.6 GB, `north-america` 19.6 GB, `asia` 16.5 GB).
3. `osmium export -f geojsonseq --add-unique-id=type_id` is read as a stream (one feature at a time). Each feature gets a kind, a centre point and a row; ranges are also kept as polygons/lines for the range assignment (all ranges of the extract are in memory, not the features). Rows go to `spool/<10°-block>.tsv` (the 12 tile columns plus a 0/1 hamlet flag), then `DONE.json` marks the extract finished.

An extract with `DONE.json` is skipped when the command runs again; one with only `filtered.osm.pbf` resumes at step 3; an interrupted download resumes where it stopped.

The merge step reads the finished extracts' spools one 10° block at a time, keeps each `osm_id` once (extracts are processed in `--geofabrik-world` order, and a row with a `range` beats one without), applies the cell size limit, and writes the tiles and `index.json`. `--merge-pbf` can run while another process is still downloading, because it only reads finished extracts. With `--bbox`, only cells inside the boxes are rewritten, and cells in the boxes without features are removed, so it can be pointed at a copy of the published site.

Limits:

- Features near an extract's border can appear in two extracts (de-duplicated by `osm_id`) and can be clipped differently. Merging a regional extract into a published cell that reaches into a neighbouring country gives an incomplete cell. Build whole continents, or all extracts a cell touches.
- The range of a feature comes from ranges inside the same extract only.
- Relations that are not multipolygon/boundary (for example `type=site`) have no polygon in `osmium export`, so a `natural=mountain_range` relation of such a type is neither a `range` row nor used for range assignment. Ways and multipolygon/boundary relations are.
- `lake` needs a `water=lake|reservoir|pond` tag (or `landuse=reservoir`); lakes tagged only `natural=water` are not included.

Options: `--pbf-dir build/pbf`, `--keep-pbf`, `--no-merge`, `--min-free-gb 15` (extra free disk required on top of the download), `--out site`, `--version N`.

### Overpass mode

Used when only `--bbox` is given. Options: `--raw build/raw` (checkpoints), `--resume` (reuse existing checkpoints), `--pause 2` (seconds between requests), `--max-seconds N` (stop starting new chunks after N seconds, exit code 3), `--endpoint URL` (repeatable).

The area is processed in 10°×10° chunks. For each chunk the script runs two Overpass queries (features with `out tags center`, then mountain ranges with `out geom`), one at a time, and stores the result in `build/raw/<S>_<W>_<N>_<E>.json`. With `--resume`, chunks that already have a checkpoint are not fetched again. On a timeout or out-of-memory answer the box is split into 4 sub-boxes, recursively. On 429/502/503 it backs off 30 s, 60 s, 120 s ... and alternates between the endpoints. Each chunk owns the points inside `[S,N) × [W,E)`, so chunks never duplicate rows. Exit codes: 0 ok, 2 some chunk failed, 3 stopped by `--max-seconds`. The public Overpass servers are often overloaded; the PBF mode does not depend on them.

## Publishing

`scripts/publish.sh` copies `site/` into a temporary directory, creates an orphan `gh-pages` branch with one commit, and force-pushes only that branch to the repo. `main` holds code only; `site/v1/` and `site/index.json` are git-ignored.

```sh
scripts/publish.sh
```

Pages must be enabled once with source branch `gh-pages`, path `/`.

To update only some regions of the live site: clone `gh-pages`, copy it without `.git` to a work directory (it needs `index.html`), run the build with `--out <work dir> --bbox ...` (the existing `index.json` there sets the next version), then `scripts/publish.sh <work dir>`. Cells outside the boxes keep their old content.

## GitHub Action

`.github/workflows/build.yml` runs on the first day of every third month and on demand. It builds 12 longitude bands of 30° as a matrix (2 at a time, one request at a time per job) with the **Overpass** mode, then merges them, writes `index.json` (above the live version) and publishes `gh-pages`.

- Each band job stops starting new chunks after 17000 s (4 h 43 min) so that it finishes inside the 6 h job limit. Raw checkpoints are cached per quarter and band (`actions/cache`), so "Re-run failed jobs" continues where it stopped. The publish job only runs when all 12 bands succeed.
- The Overpass public servers are shared. If they are at capacity the job waits and retries.
- Raw checkpoints are kept for the current quarter only, because the cache key contains the quarter.

Follow-up: the Action still uses Overpass. A PBF build per continent does not fit a hosted runner (about 14 GB free disk; `europe` alone is 35.6 GB), so the world build runs on a machine with more disk (`--geofabrik-world`) and is published with `scripts/publish.sh`. Smaller regions (`africa` 8 GB, `south-america` 4 GB, `australia-oceania`, `central-america`, `russia`) would fit and could be moved to a PBF matrix job later.

## Attribution and licence

Data source: [Geofabrik](https://download.geofabrik.de/) extracts of OpenStreetMap (also available via the Overpass API). Contains information from OpenStreetMap, © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). The tiles are a derived database under ODbL 1.0. The scripts are MIT. See [LICENSE](LICENSE).
