# Texas air pollution events

Static research demo covering incident start dates September 1, 2023 through August 31, 2026.

The page contains 5,865 reported incidents, including saved operator explanations and contaminant entries. Use Texas statewide for incident rankings and Facilities & refineries to find a facility. Quantities are operator estimates of mass, not health risk. Four conflicting pollutant amounts remain withheld; see review.json.

Data source: Greg Randall’s compilation of TCEQ incident filings, source revision d7ce9965c7d0a5039b139328898348cc55bd5db9: https://github.com/greg-randall/tceq-air-quality-events

Input hashes, source revision, coverage and producing command are recorded in source-manifest.json. Source row references travel inside the page and its CSV exports. This period and the inclusion rules differ from the Environment Texas Research & Policy Center study.

## Rebuild

The build needs Python 3 and nothing outside the standard library.

```bash
python3 test_dashboard.py                   # unit tests
python3 test_dashboard.py --source-root .   # checks against the saved inputs
python3 build_dashboard.py                  # writes build/index.html
```

The build reproduces the published `index.html`, `review.json` and `data-checks.json` byte for byte. `build_dashboard.py` and the `dashboard.html` template hash to the `builder_sha256` and `template_sha256` values in `source-manifest.json`. `validate()` in the builder checks expected counts and known incidents, and the build stops if any check fails, so a newer export needs those expectations updated first.

The builder reads these inputs:

| File | Origin |
| --- | --- |
| `research/greg-master-index.zip` | `output/eer_master_all.csv.zip` in Greg's repository at revision d7ce996 |
| `research/greg-incident-contaminants.zip` | `output/incident_contaminants.csv.zip` at the same revision |
| `research/greg-contaminants-manifest.jsonl` | URL, size, sha256 and retrieval time of each file downloaded from that revision on December 10, 2026 |
| `research/mail/texas_releases_2023-09_to_2026-08.csv` | Not included. Greg's export of the 5,865 incidents, sent by email on December 10, 2026, is not in his repository; ask him for it and save it at this path. Its sha256, `8ecabba16065e5b989d32b2661b7d86f134b2b3560518f6db0fec3c4c8a7fcc5`, is recorded in `source-manifest.json`. |
