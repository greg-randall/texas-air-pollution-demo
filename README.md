# Texas air pollution events

Static research demo covering incident start dates September 1, 2023 through August 31, 2026.

The page contains 5,865 reported incidents, including saved operator explanations and contaminant entries. Use Texas statewide for incident rankings and Facilities & refineries to find a facility. Quantities are operator estimates of mass, not health risk. Four conflicting pollutant amounts remain withheld; see review.json.

Data source: Greg Randall’s compilation of TCEQ incident filings, source revision d7ce9965c7d0a5039b139328898348cc55bd5db9: https://github.com/greg-randall/tceq-air-quality-events

Input hashes, source revision, coverage and producing command are recorded in source-manifest.json. Source row references travel inside the page and its CSV exports. This period and the inclusion rules differ from the Environment Texas Research & Policy Center study.

## Rebuild and run

The build needs Python 3 and nothing outside the standard library. Serving needs PHP 8 with the `sqlite3` extension.

```bash
python3 test_dashboard.py                    # unit tests
python3 test_dashboard.py --source-root .    # checks against the saved inputs
python3 fetch_sources.py                    # pull the newest public data and record its commit
python3 build_dashboard.py                   # writes build/ (index.html, api.php, incidents.db, manifests)
python3 build_dashboard.py --page-only        # after editing only dashboard.html or api.php; skips the database (seconds)
python3 build_dashboard.py --start 2024-01-01 --end 2024-12-31   # a narrower window (default: all data)
php -S localhost:8000 -t build               # then open http://localhost:8000/
```

`build/incidents.db` holds one row per incident in the build window. `api.php` serves it: `?meta=1` for snapshot metadata, `?start=&end=` for the incident list, `?id=` for one incident with every saved contaminant entry. The page fetches from it, and its From and To dates narrow the window within what was built. `--start` defaults to `earliest` and `--end` to `latest`, so the build covers all the data and a fresh fetch extends it. The page opens on the latest three years; its From and To inputs widen that. The known-incident checks in `validate()` were reviewed for Sep 2023 to Aug 2026 at revision d7ce996 and only run for exactly that window and revision; anything else gets generic checks, and the revision actually used is recorded in `source-manifest.json`.

`build_dashboard.py`, `dashboard.html` and `api.php` hash to the values in `source-manifest.json`. The builder derives each incident's all-pollutant pounds and chemical list from the contaminant entries, so no separate export file is needed. Each filed amount is rounded to two decimals (half up) once, and totals are exact sums of the rounded amounts; an amount above zero that rounds to 0.00 shows as `<0.01`. As-filed pound quantities and pound emission limits in the saved entries and chemical list are also stored with two decimals, after the checks that compare the exact filed values; other units stay as filed. `source-manifest.json` records under `rounding` how many amounts and totals rounding changed.

`pollutants.json` lists the pollutants the page can rank and the exact spellings that count toward each, matched case-insensitively. An initial-only incident counts as final once 14 days have passed since its event ended, measured against the newest date in the data, because TCEQ treats an initial report as the final one when none is filed; recent initial filings stay out of the default list. Other substances stay in each incident's saved entries. Their spelling variants are merged using the public compilation's conservative alias list (`contaminant_aliases_conservative.yaml`), fetched at the same commit as the data and checked against the manifest; the builder reads it with PyYAML. The listed pollutants never take spellings from that list: any it files under one of them that `pollutants.json` does not count are printed by the build and recorded in `source-manifest.json` for a decision. Each build writes `build/pollutant-report.json` showing what every spelling contributed and every unranked pollutant by incidents and pounds, and prints the top ten unranked, so a pollutant left out is visible. To rank another pollutant, add it to the file.

`build_dashboard.py` runs `fetch_sources.py` first on every build (skip it with `--no-fetch`; `--page-only` never fetches). It resolves the head of the public compilation's main branch to a commit and, for each of these four files (three data ZIPs and the alias list), compares the saved copy with the remote one by git blob hash. Unchanged files are kept and only re-pointed at the new commit; changed ones are downloaded. The commit, size and sha256 go in the manifest. If GitHub cannot be reached the build stops and tells you; `--no-fetch` builds from the saved files. The builder refuses to run if the files differ from the manifest or come from different commits. Inputs, as last fetched:

| File | Origin |
| --- | --- |
| `research/greg-incidents.zip` | `output/incidents.csv.zip` |
| `research/greg-master-index.zip` | `output/eer_master_all.csv.zip` |
| `research/greg-incident-contaminants.zip` | `output/incident_contaminants.csv.zip` |
| `research/greg-contaminants-manifest.jsonl` | URL, size, sha256 and retrieval time of each downloaded file |
