# Texas air pollution events

Research demo covering incidents that started on or after February 1, 2003, up to the newest in the data.

The page contains more than 100,000 reported incidents, including saved operator explanations and contaminant entries. Use Texas statewide for incident rankings and Facilities & refineries to find a facility. Quantities are operator estimates of mass, not health risk. Pollutant amounts that conflict in the filings are withheld; see review.json.

Data source: Greg Randall’s compilation of TCEQ incident filings: https://github.com/greg-randall/tceq-air-quality-events

Each build records the source revision, input hashes, coverage (date range and counts) and producing command in source-manifest.json, and the page's footer shows the revision. Source row references travel inside the page and its CSV exports. This period and the inclusion rules differ from the Environment Texas Research & Policy Center study.

## Rebuild and run

The build needs Python 3 and PyYAML (`python3 -m pip install -r requirements.txt`). Serving needs PHP 8 with the `sqlite3` extension.

```bash
python3 test_dashboard.py                    # unit tests
python3 test_dashboard.py --source-root .    # checks against the saved inputs
python3 fetch_sources.py                    # pull the newest public data and record its commit
python3 build_dashboard.py                   # writes build/ (index.html, api.php, incidents.db, manifests)
python3 build_dashboard.py --page-only        # after editing only dashboard.html or api.php; skips the database (seconds)
python3 build_dashboard.py --start 2024-01-01 --end 2024-12-31   # a narrower window (default: all data)
php -S localhost:8000 -t build               # then open http://localhost:8000/
```

`build/incidents.db` holds one row per incident in the build window, and the build does the heavy work so the server and the browser have little to do. `--start` defaults to `earliest` and `--end` to `latest`, so the build covers all the data and a fresh fetch extends it. The page opens on the latest three years; its From and To inputs widen that, within what was built. The known-incident checks in `validate()` were reviewed for Sep 2023 to Aug 2026 at revision d7ce996 and only run for exactly that window and revision; anything else gets generic checks, and the revision actually used is recorded in `source-manifest.json`.

### What the build writes and how the page loads

- **The boot block.** `index.html` carries a `<script type="application/json" id="boot">` block (every `</` is written `<\/`) holding the version `v`, the snapshot facts the page shows (window, counts, source revision, coverage), the county titles, the listed pollutants' counts and the opening view's first page of 30 incidents. The first view therefore makes no `api.php` request. The block is read from the finished database, so a full build and `--page-only` agree.
- **Versioned files.** `v` is the first 8 hex characters of sha256 of `<data version>:<sha256 of api.php>`; the builder and `api.php` work it out the same way. The pollutant list is `pollutants-<v>.json` (`[[label, incidents], ...]`, fetched the first time the pollutant search box is focused or typed in); every older `pollutants-*.json` is removed when it is written. `v` changes whenever the data or `api.php` changes (a full build with new data, or `--page-only` after editing `api.php`), so these files and every `api.php?v=...` response can be cached for a year.
- **Display text** (proper-cased names, locations, counties, areas) is computed at build by `display_text.py`, which keeps acronyms such as LNG and TX capitalised. The county list holds titles only ("Van Zandt"); the page sends the title and `api.php` looks it up in the `counties` table, ignoring letter case. The build fails if a title does not uppercase back to its county, or is not letters and spaces. A small `counties` table holds the titles, so `--page-only` does not scan the incidents.
- **Pounds** are stored as integer micro-pounds beside the text, so SQL sums and sorts them exactly. Searches use `instr()` on a lowercase `search_text` column (facility, operator, owner, RN, incident ID), so `%` and `_` are plain characters. A search made of words also searches the operator's explanation through the `cause_words` FTS5 index: each word must start a word there, so `fatal` finds `fatality`. PHP's SQLite needs FTS5.

### Endpoints

`api.php` is read-only and answers GET only.

**`v` is the version of the build, and every request needs it.** It is 8 characters, such as `c79ed931`, made from the data and from `api.php`, so it changes when either one does. The page has the current value built into it. It is there to keep caching correct: browsers cache responses for a year, and because `v` is in every request URL, a new build or a changed `api.php` gives new URLs, so the browser fetches fresh data instead of using its saved copy.

| Status | When |
| --- | --- |
| 200 | Sent with `Cache-Control: public, max-age=31536000` and a `Server-Timing: db;dur=` header |
| 400 | `v` is missing, a value is bad, or a parameter is not one listed below |
| 409 | `v` is out of date: `{"error":"data updated","reload":true}`, and the page reloads once |
| 503 | The database is missing or cannot be read |

A missing `v` or an unknown parameter is refused before the database is opened, with `Cache-Control: no-store`. This includes the retired `?id=`, `?meta=1` and `?pollutants=1`. Dates must be real days from 1900 to 2999.

**List incidents**

```
api.php?v=V
  &start= &end= &county= &facility= &q= &pollutant= &left_out=
  &sort=date|pounds &order=asc|desc &offset= &limit=
```

One page of incidents (`limit` 1 to 200, default 30) as `{incidents, total, base, held, facility, suggestions}`. Each incident is its full record plus `weight`, the amount for the chosen pollutant (or the incident total). `base` is the whole selection, `total` the incidents that have an amount, `held` those whose amount is under review.

**List facilities**

```
api.php?v=V&view=facilities
  &...the same filters
  &sort=count|pounds &order= &offset= &limit=
```

The same selection grouped by facility (`limit` up to 10000) as `{facilities: [{rn, name, counties, incidents, pounds, unknown}], total, held}`.

**Download CSV**

```
api.php?v=V&format=csv
  &...the same filters
  &view=facilities   (optional)
```

Every row of the selection as a CSV download, unpaged.

`start` and `end` default to the data's window, `county` is a county name as the dropdown shows it ("Van Zandt"), in any letter case; any other spelling is a 400, `facility` is an RN, `left_out=1` shows the filings left out of the main list, and `pollutant` is a label from the pollutant list. Everything runs through one function, `selection_sql()`, so the list, the facilities and the CSV always agree.

`build_dashboard.py`, `dashboard.html` and `api.php` hash to the values in `source-manifest.json`. The builder derives each incident's all-pollutant pounds and chemical list from the contaminant entries, so no separate export file is needed. Each filed amount is rounded to two decimals (half up) once, and totals are exact sums of the rounded amounts; an amount above zero that rounds to 0.00 shows as `<0.01`. As-filed pound quantities and pound emission limits in the saved entries and chemical list are also stored with two decimals, after the checks that compare the exact filed values; other units stay as filed. `source-manifest.json` records under `rounding` how many amounts and totals rounding changed.

`pollutants.json` lists the pollutants the page can rank and the exact spellings that count toward each, matched case-insensitively. An initial-only incident counts as final once 14 days have passed since its event ended, measured against the newest date in the data, because TCEQ treats an initial report as the final one when none is filed; recent initial filings stay out of the default list. Other substances stay in each incident's saved entries. Their spelling variants are merged using the public compilation's conservative alias list (`contaminant_aliases_conservative.yaml`), fetched at the same commit as the data and checked against the manifest; the builder reads it with PyYAML. The listed pollutants never take spellings from that list: any it files under one of them that `pollutants.json` does not count are printed by the build and recorded in `source-manifest.json` for a decision. Each build writes `build/pollutant-report.json` showing what every spelling contributed and every unranked pollutant by incidents and pounds, and prints the top ten unranked, so a pollutant left out is visible. To rank another pollutant, add it to the file.

`build_dashboard.py` runs `fetch_sources.py` first on every build (skip it with `--no-fetch`; `--page-only` never fetches). It resolves the head of the public compilation's main branch to a commit and, for each of these four files (three data ZIPs and the alias list), compares the saved copy with the remote one by git blob hash. Unchanged files are kept and only re-pointed at the new commit; changed ones are downloaded. The commit, size and sha256 go in the manifest. If GitHub cannot be reached the build stops and tells you; `--no-fetch` builds from the saved files. The builder refuses to run if the files differ from the manifest or come from different commits. Inputs, as last fetched:

| File | Origin |
| --- | --- |
| `research/greg-incidents.zip` | `output/incidents.csv.zip` |
| `research/greg-master-index.zip` | `output/eer_master_all.csv.zip` |
| `research/greg-incident-contaminants.zip` | `output/incident_contaminants.csv.zip` |
| `research/greg-contaminants-manifest.jsonl` | URL, size, sha256 and retrieval time of each downloaded file |
