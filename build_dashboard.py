#!/usr/bin/env python3
"""Build the Texas air pollution database and page from the saved public files, using only Python's stdlib."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import zipfile

import fetch_sources
from display_text import area_name, county_name, proper_case

DEFAULT_WINDOW = {"start": "2023-09-01", "end": "2026-08-31"}
DETAIL_URL = "https://www2.tceq.texas.gov/oce/eer/index.cfm?fuseaction=main.getDetails&target="
# Incident columns carried into every record, plus the cause narrative.
INCIDENT_FIELDS = ["incident_id", "owner_name", "regulated_entity_name", "county", "event_type", "event_start",
                   "event_end", "event_duration", "incident_status", "report_type",
                   "latitude", "longitude", "geocode_source", "physical_location", "cause"]
# Left out of the all-pollutant pound total (still listed in the chemical list and saved entries).
NOT_COUNTED = {"carbon dioxide", "nitrogen", "water", "water (h2o)"}
DISPLAY = {"RN102584026": "Valero Port Arthur refinery", "RN100209451": "Motiva Port Arthur refinery",
           "RN102457520": "TotalEnergies Port Arthur refinery"}
# The revision test_dashboard.py's known-answer checks were reviewed against.
REVIEWED_REVISION = "d7ce9965c7d0a5039b139328898348cc55bd5db9"
INPUTS = {"incidents": "research/greg-incidents.zip",
          "master": "research/greg-master-index.zip", "contaminants": "research/greg-incident-contaminants.zip",
          "aliases": "research/greg-contaminant-aliases-conservative.yaml"}
CONSUMER = "texas-air-pollution-dashboard"
# TCEQ: a final report is due two weeks after an event ends, and if none is filed the initial report stands as the final one
# (Form 10360 instructions). An initial-only incident is treated as final once that deadline has passed.
FINAL_REPORT_DAYS = 14


def load_pollutants(path):
    """Pollutants the page can rank, from pollutants.json: {casefolded spelling: name}. A spelling may count once."""
    aliases = {}
    for entry in json.loads(path.read_text()):
        for spelling in entry["spellings"] + [entry["name"]]:
            key = spelling.strip().casefold()
            require(aliases.get(key, entry["name"]) == entry["name"], f"'{spelling}' is listed under two pollutants")
            aliases[key] = entry["name"]
    return aliases


def long_date(iso_day):
    d = datetime.strptime(iso_day, "%Y-%m-%d")
    return f"{d:%B} {d.day}, {d.year}"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


POLLUTANT_FILE = Path(__file__).with_name("pollutants.json")
ALIASES = load_pollutants(POLLUTANT_FILE)
LISTED = set(ALIASES.values())
# Other pollutants: {casefolded spelling: casefolded canonical name} and {casefolded canonical name: canonical name},
# filled by load_merges() from the compilation's conservative alias list.
MERGES, MERGE_LABELS = {}, {}


def load_merges(path):
    """Fill MERGES and MERGE_LABELS from the compilation's conservative alias list (canonical name -> filed spellings).

    The listed pollutants keep the spellings in pollutants.json. A spelling the list files under one of them that
    pollutants.json does not count is not merged; it is returned as (listed pollutant, spelling) so the build can show it.
    """
    import yaml
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    require(isinstance(raw, dict), f"{path.name} is not a list of canonical names with their spellings")
    MERGES.clear()
    MERGE_LABELS.clear()
    owner, not_counted = {}, []
    for canonical, spellings in raw.items():
        require(isinstance(spellings, list) and all(isinstance(s, str) for s in spellings),
                f"{path.name}: '{canonical}' must have a list of text spellings")
        key = canonical.strip().casefold()
        for spelling in [canonical] + spellings:
            folded = spelling.strip().casefold()
            require(owner.setdefault(folded, canonical) == canonical,
                    f"{path.name}: '{spelling}' is listed under both '{owner[folded]}' and '{canonical}'")
            if folded in ALIASES:
                continue
            if key in ALIASES:
                not_counted.append((ALIASES[key], spelling))
            else:
                MERGES[folded] = key
        if key not in ALIASES:
            MERGE_LABELS[key] = canonical
    return not_counted


def pollutant_key(name):
    """Listed pollutants use their listed name; others use the alias list's canonical name, else the casefolded spelling."""
    folded = name.strip().casefold()
    return ALIASES.get(folded) or MERGES.get(folded, folded)


def text(value):
    return encode(value).decode().rstrip("\n")


def number(value):
    try:
        n = Decimal(str(value).strip().replace(",", ""))
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def decimal_text(value):
    return None if value is None else format(value, "f")


# Pound amounts are kept to two decimals. A filed amount above zero that rounds to 0.00 is shown as this text, never
# as 0.00; it sorts and sums as zero.
BELOW_HUNDREDTH = "<0.01"


def round_pounds(value):
    """A filed amount rounded once, half up, to two decimals; one with two decimals or fewer keeps its filed text."""
    if value is None or value.as_tuple().exponent >= -2:
        return value
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


def pounds_text(exact, rounded):
    """The text of an amount, or of a sum of rounded amounts: "<0.01" when it is 0.00 only because of rounding."""
    if rounded is None:
        return None
    return BELOW_HUNDREDTH if rounded == 0 and exact > 0 else decimal_text(rounded)


def filed_pounds(text):
    """An as-filed pound quantity as stored and shown: exactly two decimals, half up, "<0.01" for an amount above zero
    that rounds to 0.00; text that is not a number stays as filed. Used only after every check has read the filed text."""
    exact = number(text)
    if exact is None:
        return text
    rounded = exact.quantize(Decimal("0.01"), ROUND_HALF_UP)
    return BELOW_HUNDREDTH if rounded == 0 and exact > 0 else format(rounded, "f")


def round_detail(text):
    """A chemical list with each pound quantity as filed_pounds gives it, read the way detail_entries reads it; every
    other entry and all spacing stay as they are."""
    if text is None:
        return None
    parts = text.split(";")
    for index, part in enumerate(parts):
        if ":" not in part:
            continue
        name, quantity_unit = part.rsplit(":", 1)
        m = re.fullmatch(r"(\s*)(\S+)(\s+)(.*?)(\s*)", quantity_unit)
        if m and m[4].upper() == "POUNDS":
            parts[index] = f"{name}:{m[1]}{filed_pounds(m[2])}{m[3]}{m[4]}{m[5]}"
    return ";".join(parts)


def pounds_value(value):
    """An amount's text as a Decimal; "<0.01" is zero, as it sorts and sums."""
    if value is None:
        return None
    return Decimal(0) if value == BELOW_HUNDREDTH else Decimal(value)


def date(value):
    if not value.strip():
        return None
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y %I:%M %p").isoformat()
    except ValueError:
        return None


def zip_rows(path, expected):
    with zipfile.ZipFile(path) as z:
        require(z.namelist() == [expected], f"Unexpected ZIP members in {path.name}")
        with io.TextIOWrapper(z.open(expected), encoding="utf-8-sig", newline="") as f:
            yield from enumerate(csv.DictReader(f), 2)


def pm_size(name):
    """Which particulate measure a contaminant name is, or None. PM10 and PM2.5 are subsets of total PM."""
    n = name.lower()
    if n in ("pm2.5", "hpv particulate matter < 2.5 um"):
        return "2.5"
    if n in ("pm10", "hpv particulate matter < 10 um"):
        return "10"
    return "total" if n == "particulate matter" else None


def total_text(exact, rounded):
    """An incident total as text: "<0.01" when it is 0.00 only because of rounding, else at least one decimal and no
    trailing zeros (the form the total had when it was a float, so totals that rounding did not change read the same)."""
    if rounded == 0 and exact > 0:
        return BELOW_HUNDREDTH
    plain = format(rounded.normalize(), "f")
    return plain if "." in plain else plain + ".0"


def pound_summary(rows):
    """All-pollutant pounds, the chemical list and the unrounded total for one incident's contaminant rows (CSV order
    matters).

    Sums every POUNDS row except carbon dioxide, nitrogen and water, counting each particulate measure once per
    emission point (the largest of PM, PM10, PM2.5). Each amount is rounded to two decimals first (round_pounds) and
    the total is the exact sum of the rounded amounts. The unrounded total is returned only to count what rounding
    changed. A row counts when float() reads its quantity, as when the total was a float sum; nan or infinity makes
    the total unknown (None), as it did then.
    """
    exact_total, total, particulates, chemicals, finite = Decimal(0), Decimal(0), {}, [], True
    for r in rows:
        name, units, raw = r["contaminant"].strip(), r["units"].strip(), r["est_quantity"].strip()
        try:
            qty = float(raw)
        except ValueError:
            qty = None
        chemicals.append((qty or 0.0, f"{name}: {raw or '(qty unknown)'} {units}".strip()))
        if units != "POUNDS" or qty is None:
            continue
        if name.lower() in NOT_COUNTED:
            continue
        exact = number(raw)
        if exact is None:
            finite = False
            continue
        size = pm_size(name)
        if size:
            sizes = particulates.setdefault((r["epn"], r["ep_name"]), {})
            before = sizes.get(size, (Decimal(0), Decimal(0)))
            sizes[size] = (before[0] + exact, before[1] + round_pounds(exact))
        else:
            exact_total += exact
            total += round_pounds(exact)
    for sizes in particulates.values():
        exact_total += max(e for e, _ in sizes.values())
        total += max(r for _, r in sizes.values())
    detail = "; ".join(text for _, text in sorted(chemicals, key=lambda c: -c[0]))
    if not finite:
        return None, detail, None
    return total_text(exact_total, total), detail, exact_total


def pollutant_report(contaminants):
    """Per-spelling and unranked pound-entry totals across every filing of the window's incidents."""
    ranked, unranked = defaultdict(dict), {}
    for incident_id, rows in contaminants.items():
        for _, r in rows:
            if r["units"].strip().upper() != "POUNDS":
                continue
            name = r["contaminant"].strip()
            pollutant = ALIASES.get(name.casefold())
            if pollutant:
                entry = ranked[pollutant].setdefault(name, {"incidents": set(), "pounds": Decimal(0)})
            else:
                entry = unranked.setdefault(name.casefold(), {"name": name, "incidents": set(), "pounds": Decimal(0)})
            entry["incidents"].add(incident_id)
            quantity = round_pounds(number(r["est_quantity"]))
            if quantity is not None:
                entry["pounds"] += quantity

    def flat(label, entry):
        return {label: entry.get(label), "incidents": len(entry["incidents"]), "pounds": decimal_text(entry["pounds"])}

    return {"scope": "Pound entries of every filing version of the window's incidents; the page ranks one version.",
            "ranked": {p: sorted((flat("spelling", {**e, "spelling": n}) for n, e in spellings.items()),
                                 key=lambda x: (-x["incidents"], x["spelling"]))
                       for p, spellings in sorted(ranked.items())},
            "unranked": sorted((flat("name", e) for e in unranked.values()), key=lambda x: (-x["incidents"], x["name"]))}


def load_incidents(path, window):
    """Incidents whose start date falls in the window, keyed by ID, with their CSV record numbers."""
    csv.field_size_limit(sys.maxsize)
    found, duplicates, unparseable = {}, [], []
    seen, days = set(), []
    for line, r in zip_rows(path, "incidents.csv"):
        iso = date(r["event_start"])
        if iso is None:
            unparseable.append(r["incident_id"])
        else:
            seen.add(r["incident_id"])
            days.append(iso[:10])
        if iso is not None and window["start"] <= iso[:10] <= window["end"]:
            if r["incident_id"] in found:
                duplicates.append(r["incident_id"])
            found[r["incident_id"]] = (line, r)
    coverage = {"incidents_in_file": len(seen), "earliest_start": min(days), "latest_start": max(days)}
    return found, duplicates, unparseable, coverage


def detail_entries(text, key=None):
    """Pound entries in a chemical list, by pollutant. Listed pollutants only unless a key function is given."""
    key = key or (lambda name: ALIASES.get(name.casefold()))
    result = defaultdict(list)
    for index, part in enumerate(text.split(";"), 1):
        if ":" not in part:
            continue
        name, quantity_unit = part.rsplit(":", 1)
        pollutant = key(name.strip())
        if not pollutant:
            continue
        m = re.fullmatch(r"\s*(\S+)\s+(.*?)\s*", quantity_unit)
        if m and m[2].upper() == "POUNDS":
            exact = number(m[1])
            result[pollutant].append({"entry": index, "name": name.strip(), "quantity": m[1],
                                      "decimal": pounds_text(exact, round_pounds(exact))})
    return result


def prepare(root, window=None):
    window = window or DEFAULT_WINDOW
    inputs = {k: {"filename": v, "sha256": sha(root / v), "bytes": (root / v).stat().st_size}
              for k, v in INPUTS.items()}
    manifest_path = root / "research/greg-contaminants-manifest.jsonl"
    supplier_manifest = [json.loads(line) for line in manifest_path.read_text().splitlines() if line.strip()]
    revisions = set()
    for key, saved_as in (("contaminants", "greg-incident-contaminants.zip"), ("incidents", "greg-incidents.zip"),
                          ("master", "greg-master-index.zip"), ("aliases", "greg-contaminant-aliases-conservative.yaml")):
        source = [r for r in supplier_manifest if r["path"] == saved_as]
        require(len(source) == 1, f"Supplier {key} revision is ambiguous")
        require(source[0]["sha256"] == inputs[key]["sha256"],
                f"{key} ZIP differs from the saved supplier manifest; run fetch_sources.py")
        found_revision = re.search(r"/tceq-air-quality-events/([0-9a-f]{40})/", source[0]["url"])
        require(found_revision, f"No commit hash in the {key} source URL")
        revisions.add(found_revision[1])
        inputs[key]["source_url"] = source[0]["url"]
        inputs[key]["retrieved"] = source[0].get("retrieved")
    require(len(revisions) == 1, "Input files come from different revisions; run fetch_sources.py")
    revision = revisions.pop()
    inputs["aliases"]["listed_pollutant_spellings_not_counted"] = [list(x) for x in load_merges(root / INPUTS["aliases"])]

    latest, earliest = window["end"] == "latest", window["start"] == "earliest"
    scan = {"start": "0000-01-01" if earliest else window["start"], "end": "9999-12-31" if latest else window["end"]}
    found, duplicates, unparseable, coverage = load_incidents(root / INPUTS["incidents"], scan)
    require(found, "No incidents start inside the window")
    if earliest:
        window = {"start": coverage["earliest_start"], "end": window["end"]}
    if latest:
        # The window ends at the newest incident start in the data, never later than today.
        starts = {i: date(r["event_start"])[:10] for i, (_, r) in found.items()}
        end = min(max(starts.values()), datetime.now().date().isoformat())
        inputs["incidents"]["start_after_today_excluded"] = sorted((i for i in found if starts[i] > end), key=int)
        found = {i: v for i, v in found.items() if starts[i] <= end}
        window = {"start": window["start"], "end": end}
    # What exists in the source file versus what this build carries, so the page can say so.
    inputs["incidents"]["source_coverage"] = {**coverage, "included_in_build": len(found)}
    # Surfaced, not dropped: starts that cannot be dated cannot be placed in any window.
    inputs["incidents"]["unparseable_start_incident_ids"] = sorted(unparseable, key=int)
    inputs["incidents"]["duplicate_ids_in_window"] = sorted(set(duplicates), key=int)
    master = defaultdict(list)
    for line, r in zip_rows(root / INPUTS["master"], "eer_master_all.csv"):
        if r["INCIDENT NO."] in found:
            master[r["INCIDENT NO."]].append((line, r))
    require(set(master) == set(found), "Some incidents lack a master-index row")
    contaminants = defaultdict(list)
    for line, r in zip_rows(root / INPUTS["contaminants"], "incident_contaminants.csv"):
        if r["incident_id"] in found:
            contaminants[r["incident_id"]].append((line, r))
    by_id = {}
    for incident_id, (line, source_row) in found.items():
        total, chemicals_detail, exact_total = pound_summary([r for _, r in contaminants[incident_id]])
        by_id[incident_id] = (line, {**{k: source_row[k] for k in INCIDENT_FIELDS}, "total_pounds": total,
                                     "chemicals_detail": chemicals_detail, "tceq_url": DETAIL_URL + incident_id},
                              exact_total)
    # What rounding to two decimals changed, for the build output and source-manifest.json.
    rounding = Counter()

    incidents, reviews, extras = [], [], []
    entry_fields = ["report_type", "report_date", "ep_name", "epn", "contaminant", "est_quantity", "units",
                    "emission_limit", "limit_units", "authorization"]
    for incident_id in sorted(by_id, key=int):
        line, raw, exact_total = by_id[incident_id]
        joins = {(r["RN"], r["TCEQ REGION"]) for _, r in master[incident_id]}
        require(len(joins) == 1, f"{incident_id}: ambiguous RN or region")
        rn, region = next(iter(joins))
        require(bool(rn) and bool(region), f"{incident_id}: missing RN or region")
        iso = date(raw["event_start"])
        require(iso is not None and window["start"] <= iso[:10] <= window["end"], f"{incident_id}: start outside date window")
        total = pounds_value(raw["total_pounds"])
        require(total is None or total >= 0, f"{incident_id}: negative all-pollutant mass")
        if total is not None:
            rounding["incident_totals"] += 1
            rounding["incident_totals_changed"] += total != exact_total
            rounding["incident_totals_under_hundredth"] += raw["total_pounds"] == BELOW_HUNDREDTH
        all_entries = [{**{f: r[f] for f in entry_fields}, "source_row": n}
                       for n, r in contaminants[incident_id]]
        matching = [r for r in all_entries if r["report_type"] == raw["report_type"]]
        delivered = detail_entries(raw["chemicals_detail"], pollutant_key)
        present = {pollutant_key(r["contaminant"]) for r in all_entries if r["units"].strip().upper() == "POUNDS"}
        pollutants = {}
        for pollutant in sorted(present | set(delivered)):
            entries = [r for r in matching if pollutant_key(r["contaminant"]) == pollutant
                       and r["units"].strip().upper() == "POUNDS"]
            reported = delivered.get(pollutant, [])
            if not entries and not reported:
                continue
            reasons = []
            versions = {r["report_date"] for r in entries}
            if len(versions) > 1:
                reasons.append("More than one matching filing date")
            # Exact amounts decide every check below; only the stored amounts are rounded.
            quantities = [number(r["est_quantity"]) for r in entries]
            rounded = [round_pounds(q) for q in quantities]
            if any(q is None for q in quantities) or any(r["decimal"] is None for r in reported):
                reasons.append("Missing or nonnumeric pound quantity")
            if any(q is not None and q < 0 for q in quantities):
                reasons.append("Negative pound quantity")
            # Compare multisets, not totals: equal sums can hide a missing or repeated entry.
            if Counter(quantities) != Counter(number(r["quantity"]) for r in reported):
                all_versions = [r for r in all_entries
                                if pollutant_key(r["contaminant"]) == pollutant
                                and r["units"].strip().upper() == "POUNDS"]
                if len({r["report_type"] for r in all_versions}) > 1 and Counter(number(r["est_quantity"]) for r in all_versions) == Counter(number(r["quantity"]) for r in reported):
                    reasons.append("Chemical list combines INITIAL and FINAL filing rows")
                else:
                    reasons.append("Chemical list differs from matching filing-version entries")
            signatures = [tuple(r[f] for f in entry_fields) for r in entries]
            if len(set(signatures)) != len(signatures):
                reasons.append("Repeated identical entries at the same emission point")
            if not entries:
                reasons.append("No matching filing-version pound rows")
            exact = None if reasons else sum(quantities, Decimal(0))
            amount = None if reasons else sum(rounded, Decimal(0))
            if amount is not None:
                rounding["measure_amounts"] += 1
                rounding["measure_amounts_changed"] += amount != exact
                rounding["measure_amounts_under_hundredth"] += amount == 0 and exact > 0
            repeated_points = Counter((r["epn"], r["ep_name"], r["contaminant"].casefold()) for r in entries)
            listed_quantities = [number(r["quantity"]) for r in reported]
            measure = {"pounds": pounds_text(exact, amount), "under_hundredth": amount == 0 and exact > 0,
                       "entry_count": len(entries),
                       "source_rows": [r["source_row"] for r in entries], "delivered_entries": reported,
                       "status": "review" if reasons else "reviewed", "reasons": reasons,
                       "matching_version": raw["report_type"],
                       "matching_version_pounds": pounds_text(sum(quantities, Decimal(0)), sum(rounded, Decimal(0)))
                       if quantities and all(q is not None for q in quantities) else None,
                       "delivered_pounds": pounds_text(sum(listed_quantities, Decimal(0)),
                                                       sum(map(round_pounds, listed_quantities), Decimal(0)))
                       if reported and all(q is not None for q in listed_quantities) else None,
                       "repeated_points": [{"epn": k[0], "name": k[1], "contaminant": k[2], "count": n}
                                           for k, n in repeated_points.items() if n > 1]}
            if pollutant not in LISTED:
                # Any other pollutant is kept in the database for search, not in the incident record.
                extras.append((pollutant, int(incident_id), measure["pounds"], measure["status"], measure["entry_count"],
                               text(measure["reasons"]), text(measure["source_rows"])))
                continue
            pollutants[pollutant] = measure
            if reasons:
                reviews.append({"incident_id": incident_id, "facility_rn": rn, "pollutant": pollutant,
                                "reasons": reasons, "source_rows": measure["source_rows"],
                                "matching_version": measure["matching_version"],
                                "matching_version_pounds": measure["matching_version_pounds"],
                                "delivered_pounds": measure["delivered_pounds"],
                                "delivered_entries": reported, "tceq_url": raw["tceq_url"]})
        # Every check above has used the filed text; what is stored and shown has pound amounts to two decimals.
        for entry in all_entries:
            if entry["units"].strip().upper() == "POUNDS":
                entry["est_quantity"] = filed_pounds(entry["est_quantity"])
            if entry["limit_units"].strip().upper() == "POUNDS":
                entry["emission_limit"] = filed_pounds(entry["emission_limit"])
        for listed_entries in delivered.values():  # detail_entries keeps only pound entries
            for entry in listed_entries:
                entry["quantity"] = filed_pounds(entry["quantity"])
        end = date(raw["event_end"])
        exclusions = []
        initial_stands = (raw["report_type"] == "INITIAL" and bool(end) and end[:10] <= window["end"]
                          and (datetime.strptime(end[:10], "%Y-%m-%d") + timedelta(days=FINAL_REPORT_DAYS)).strftime("%Y-%m-%d")
                          <= window["end"])
        if raw["report_type"] != "FINAL" and not initial_stands:
            exclusions.append("Initial estimate" if raw["report_type"] == "INITIAL" else "Not a final filing")
        if not end: exclusions.append("Unknown event end")
        elif end[:10] > window["end"]: exclusions.append(f"Projected end after {long_date(window['end'])}")
        incidents.append({**raw, "iso": iso, "end_iso": end, "facility_rn": rn, "region": region,
                          "facility_name": DISPLAY.get(rn, raw["regulated_entity_name"]),
                          "facility_title": proper_case(DISPLAY.get(rn, raw["regulated_entity_name"])),
                          "location_title": proper_case(raw["physical_location"] or "No location filed"),
                          "county_title": county_name(raw["county"]), "area_title": area_name(region),
                          "total_pounds": raw["total_pounds"], "chemicals_detail": round_detail(raw["chemicals_detail"]),
                          "total_under_hundredth": raw["total_pounds"] == BELOW_HUNDREDTH, "pollutants": pollutants,
                          "default_eligible": not exclusions, "filing_warnings": exclusions, "initial_stands_as_final": initial_stands,
                          "source_rows": {"incidents": line, "master": [n for n, _ in master[incident_id]]},
                          "source_entries": all_entries})
    spellings = defaultdict(Counter)
    for rows in contaminants.values():
        for _, r in rows:
            if r["units"].strip().upper() == "POUNDS":
                spellings[pollutant_key(r["contaminant"])][r["contaminant"].strip()] += 1
    counts = Counter(key for key, *_ in extras)
    for r in incidents:
        counts.update(r["pollutants"].keys())
    def label(key):
        # Names containing a semicolon split in the chemical list; those fragments have no filed spelling.
        if key in LISTED:
            return key
        if key in MERGE_LABELS:
            return MERGE_LABELS[key]
        if not spellings[key]:
            return key
        return min(spellings[key], key=lambda n: (-spellings[key][n], n))

    pollutant_index = [{"key": key, "label": label(key), "incidents": n, "listed": key in LISTED}
                       for key, n in sorted(counts.items())]
    payload = {"window": window, "source_revision": revision,
               "measures": sorted(extras), "pollutant_index": pollutant_index,
               "inputs": inputs, "incidents": incidents, "reviews": reviews,
               "pollutants": list(dict.fromkeys(ALIASES.values())),
               "pollutant_report": pollutant_report(contaminants), "rounding": dict(sorted(rounding.items())),
               "row_reference": "1-based CSV record number including header; ZIP rows name the inner CSV"}
    checks = validate(payload)
    return payload, checks


def validate(payload):
    """Checks that hold for any data; known-answer checks for a reviewed snapshot live in test_dashboard.py."""
    rows = payload["incidents"]
    by_id = {r["incident_id"]: r for r in rows}
    require(len(rows) == len(by_id), "Duplicate incident IDs in snapshot")
    held = 0
    for r in rows:
        total = pounds_value(r["total_pounds"])
        require(bool(r["facility_rn"]) and bool(r["region"]) and bool(r["county"]), f"{r['incident_id']}: missing place")
        # The page writes the RN into HTML and api.php accepts only this form, so anything else stops the build.
        require(re.fullmatch(r"RN[0-9]{9}", r["facility_rn"]) is not None,
                f"{r['incident_id']}: facility RN {r['facility_rn']!r} is not an RN and nine digits")
        for name, m in r["pollutants"].items():
            held += m["status"] == "review"
            require((m["status"] == "review") == bool(m["reasons"]), f"{r['incident_id']} {name}: status and reasons disagree")
            require((m["pounds"] is None) == (m["status"] == "review"), f"{r['incident_id']} {name}: amount and status disagree")
            # A pollutant's matching entries are a subset of the rows the all-pollutant total sums.
            if m["pounds"] is not None and total is not None:
                require(pounds_value(m["pounds"]) <= total + Decimal("0.01"),
                        f"{r['incident_id']} {name}: exceeds incident total")
    require(held == len(payload["reviews"]), "Withheld amounts and review list disagree")
    regions = Counter(r["region"] for r in rows)
    return {"result": "passed", "incidents": len(rows), "facilities": len({r["facility_rn"] for r in rows}),
            "regions": dict(sorted(regions.items())), "counties": len({r["county"] for r in rows}),
            "default_incidents": sum(r["default_eligible"] for r in rows), "pollutant_amounts_held": held}


def atomic_write(path, content):
    temp = path.with_name(path.name + ".pending")
    temp.write_bytes(content)
    os.replace(temp, path)


SCHEMA = """
CREATE TABLE incidents (
    incident_id INTEGER PRIMARY KEY,
    iso TEXT NOT NULL,
    facility_rn TEXT NOT NULL,
    county TEXT NOT NULL,
    facility_name TEXT NOT NULL,  -- as the record's facility_name, for suggestions sorted by name
    eligible INTEGER NOT NULL,  -- 1 when the record is in the default view
    total_micro INTEGER,        -- all-pollutant pounds x 10^6 (whole hundredths, so a multiple of 10^4); NULL when unknown
    total_under_hundredth INTEGER NOT NULL DEFAULT 0,  -- 1 when the total is "<0.01": filed above zero, 0 here
    search_text TEXT NOT NULL,  -- lowercase names, RN and ID joined with newlines
    record TEXT NOT NULL        -- JSON record with detail, as the list endpoint sends it
);
-- api.php lists, counts and sorts from these covering indexes and reads the record only for the rows on the page:
-- reading table rows to test iso or eligible was 30 s for one month on the local drive (see the Task 4 commit).
-- incidents_search is partial so that only queries that say "search_text IS NOT NULL" (every search) can use it;
-- the others keep to the narrower incidents_list, which is about a third of the size to scan.
CREATE INDEX incidents_list ON incidents (eligible, iso, total_micro, county, facility_rn, total_under_hundredth);
CREATE INDEX incidents_search ON incidents (eligible, iso, total_micro, county, facility_rn, search_text, facility_name,
    total_under_hundredth) WHERE search_text IS NOT NULL;
CREATE INDEX incidents_rn ON incidents (facility_rn, eligible, iso, total_micro, total_under_hundredth);
CREATE INDEX incidents_county ON incidents (county, eligible, iso, total_micro, total_under_hundredth);
CREATE VIRTUAL TABLE cause_words USING fts5(cause, content='');  -- words of the explanation; rowid = incident_id
CREATE TABLE counties (county TEXT PRIMARY KEY, title TEXT NOT NULL);  -- as filed, and the title the page shows and sends
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- JSON values
CREATE TABLE measures (  -- one row per incident and pollutant, the listed five included
    pollutant TEXT NOT NULL, incident_id INTEGER NOT NULL, pounds TEXT, micro INTEGER,
    under_hundredth INTEGER NOT NULL DEFAULT 0,  -- 1 when pounds is "<0.01" (micro is then 0)
    status TEXT NOT NULL,
    entry_count INTEGER NOT NULL, reasons TEXT NOT NULL, source_rows TEXT NOT NULL,
    PRIMARY KEY (pollutant, incident_id)
) WITHOUT ROWID;
CREATE INDEX measures_pollutant_micro ON measures (pollutant, micro);
CREATE TABLE pollutant_index (key TEXT PRIMARY KEY, label TEXT NOT NULL, incidents INTEGER NOT NULL, listed INTEGER NOT NULL);
"""


def to_micro(value):
    """Pound text as an exact integer number of micro-pounds; None stays None; "<0.01" is 0; more than 2 decimals fails."""
    if value is None:
        return None
    micro = pounds_value(value) * 1000000
    require(micro % 10000 == 0, f"Amount {value} has more than 2 decimals")
    return int(micro)


def search_text(record):
    fields = ("facility_name", "regulated_entity_name", "owner_name", "facility_rn", "incident_id")
    return "\n".join(str(record[f]) for f in fields).lower()


def county_titles(counties):
    """[(county as filed, title)] in title order. The page sends the title and api.php looks it up ignoring letter case,
    so every title must be letters and spaces that uppercase back to the stored county; anything else fails the build."""
    rows = []
    for county in sorted(set(counties)):
        title = county_name(county)
        require(re.fullmatch(r"[A-Za-z ]+", title) is not None, f"County title {title!r} is not letters and spaces")
        require(title.upper() == county, f"County title {title!r} does not uppercase back to {county!r}")
        rows.append((county, title))
    return sorted(rows, key=lambda row: (row[1], row[0]))


def write_db(path, payload, version, checks):
    """Write the SQLite file beside its final name and swap it in, so a failed build leaves the old one and no
    half-written file."""
    temp = path.with_name(path.name + ".pending")
    temp.unlink(missing_ok=True)
    try:
        _write_db(temp, payload, version, checks)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _write_db(temp, payload, version, checks):
    db = sqlite3.connect(temp)
    try:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO incidents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ((int(r["incident_id"]), r["iso"], r["facility_rn"], r["county"], r["facility_name"],
                         int(bool(r["default_eligible"])), to_micro(r["total_pounds"]),
                         int(r["total_pounds"] == BELOW_HUNDREDTH), search_text(r), text(r))
                        for r in payload["incidents"]))
        db.executemany("INSERT INTO counties VALUES (?, ?)", county_titles(r["county"] for r in payload["incidents"]))
        db.executemany("INSERT INTO cause_words (rowid, cause) VALUES (?, ?)",
                       ((int(r["incident_id"]), r.get("cause") or "") for r in payload["incidents"]))
        db.execute("INSERT INTO cause_words (cause_words) VALUES ('optimize')")
        listed = ((name, int(r["incident_id"]), m["pounds"], m["status"], m["entry_count"], text(m["reasons"]),
                   text(m["source_rows"])) for r in payload["incidents"] for name, m in r["pollutants"].items())
        db.executemany("INSERT INTO measures VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ((p, i, pounds, to_micro(pounds), int(pounds == BELOW_HUNDREDTH), *rest)
                        for p, i, pounds, *rest in (*listed, *payload["measures"])))
        db.executemany("INSERT INTO pollutant_index VALUES (?, ?, ?, ?)",
                       ((e["key"], e["label"], e["incidents"], int(e["listed"])) for e in payload["pollutant_index"]))
        meta = {"window": payload["window"], "source_revision": payload["source_revision"],
                "data_version": version, "inputs": payload["inputs"], "checks": checks,
                "reviews": payload["reviews"], "row_reference": payload["row_reference"],
                "pollutants": payload["pollutants"]}
        db.executemany("INSERT INTO meta VALUES (?, ?)", [(k, text(v)) for k, v in sorted(meta.items())])
        db.commit()
    finally:
        db.close()


def short_version(data_version, api_sha256):
    """v, the name of the pollutant file and the v= parameter: the first 8 hex characters of
    sha256("<data version>:<sha256 of api.php>"). api.php works out the same from its meta and its own file, so v changes
    when the data or api.php changes, and a response cached for a year under one v is never stale."""
    return hashlib.sha256(f"{data_version}:{api_sha256}".encode()).hexdigest()[:8]


def json_for_html(obj):
    """JSON safe inside a <script> element: every '</' becomes '<\\/' (still valid JSON, same value)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


FIRST_PAGE_ROWS = 30


def opening_window(window):
    """The dates the page opens on: the data's last three years, end minus three years plus one day, never before its start.

    Computed as the page's Date.UTC(year - 3, month - 1, day + 1) does, so a day that does not exist rolls forward.
    """
    year, month, day = map(int, window["end"].split("-"))
    start = (datetime(year - 3, month, 1) + timedelta(days=day)).strftime("%Y-%m-%d")
    return {"start": max(start, window["start"]), "end": window["end"]}


def first_page(payload, window):
    """What api.php returns for the page's opening view (opening_window, sort=pounds, order=desc, limit=30): the listed
    incidents, largest total first (unknown totals last, then the larger incident ID), each with its total as "weight"."""
    opening = opening_window(window)
    before = (datetime.strptime(opening["end"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    rows = [r for r in payload["incidents"] if r["default_eligible"] and opening["start"] <= r["iso"] < before]
    rows.sort(key=lambda r: (r["total_pounds"] is not None, to_micro(r["total_pounds"]) or 0, int(r["incident_id"])),
              reverse=True)
    return {"incidents": [{**r, "weight": r["total_pounds"]} for r in rows[:FIRST_PAGE_ROWS]], "total": len(rows),
            "base": len(rows), "held": 0, "facility": None, "suggestions": []}


def boot_block(db_path, version, v):
    """What the page needs at load, read from the finished database so a full build and --page-only agree."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta = {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM meta")}
        counties = [title for (title,) in db.execute("SELECT title FROM counties ORDER BY title")]
        listed_counts = dict(db.execute("SELECT label, incidents FROM pollutant_index WHERE listed = 1"))
        # The opening view's candidates, listed incidents from its first day on (incidents_list serves this); first_page
        # applies the whole rule itself.
        recent = [json.loads(record) for (record,) in db.execute(
            "SELECT record FROM incidents WHERE eligible = 1 AND iso >= ?", (opening_window(meta["window"])["start"],))]
    finally:
        db.close()
    require(meta["data_version"] == version, "The database was built for a different data version")
    coverage = meta["inputs"]["incidents"]["source_coverage"]
    return {"v": v,
            "meta": {"window": meta["window"],
                     "checks": {k: meta["checks"][k] for k in ("incidents", "default_incidents")},
                     "pollutants": meta["pollutants"], "source_revision": meta["source_revision"],
                     "inputs": {"incidents": {"source_coverage": {k: coverage[k]
                                                                  for k in ("incidents_in_file", "included_in_build")}}}},
            "counties": counties,
            "listed_counts": {name: listed_counts[name] for name in meta["pollutants"]},
            "first": first_page({"incidents": recent}, meta["window"])}


def write_pollutant_file(output, db_path, v):
    """pollutants-<v>.json: [[label, incidents], ...], read from the finished database so a full build and --page-only
    agree; every older pollutants-*.json in output is removed."""
    path = output / f"pollutants-{v}.json"
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = sorted(([label, n] for label, n in db.execute("SELECT label, incidents FROM pollutant_index")),
                      key=lambda x: (-x[1], x[0]))
    finally:
        db.close()
    atomic_write(path, json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode())
    for old in output.glob("pollutants-*.json"):
        if old != path:
            old.unlink()
    return path


BOOT_PLACEHOLDER = '<script type="application/json" id="boot">null</script>'


def stamp_page(template, destination, boot):
    page = template.read_text(encoding="utf-8")
    require(page.count(BOOT_PLACEHOLDER) == 1, "dashboard.html must hold the boot placeholder once")
    atomic_write(destination, page.replace(
        BOOT_PLACEHOLDER, '<script type="application/json" id="boot">' + json_for_html(boot) + "</script>").encode())


def progress(message):
    print(f"[{datetime.now():%H:%M:%S}] {message}", file=sys.stderr, flush=True)


def build(root, output, window=None):
    window = window or DEFAULT_WINDOW
    progress("Reading the saved ZIPs; this takes a while on the E: drive...")
    payload, checks = prepare(root, window)
    window = payload["window"]  # resolves --end latest
    progress(f"Prepared {len(payload['incidents'])} incidents; writing the database...")
    digest = hashlib.sha256(encode({k: v for k, v in payload.items() if k != "measures"}))
    for row in payload["measures"]:
        digest.update(text(row).encode())
    version = digest.hexdigest()
    here = Path(__file__).resolve().parent
    template, api = here / "dashboard.html", here / "api.php"
    require(template.is_file() and api.is_file(), "dashboard.html and api.php must sit beside build_dashboard.py")
    output.mkdir(parents=True, exist_ok=True)
    write_db(output / "incidents.db", payload, version, checks)
    v = short_version(version, sha(api))
    boot = boot_block(output / "incidents.db", version, v)
    write_pollutant_file(output, output / "incidents.db", v)
    manifest = {"consumer": CONSUMER, "data_version": version, "source_revision": payload["source_revision"],
                "built_at": datetime.now(timezone.utc).isoformat(), "command": "python3 build_dashboard.py",
                "invocation": sys.argv, "window": window, "inputs": payload["inputs"], "checks": checks,
                "rounding": payload["rounding"], "builder_sha256": sha(Path(__file__)), "template_sha256": sha(template), "api_sha256": sha(api),
                "pollutants_sha256": sha(POLLUTANT_FILE),
                "database_sha256": sha(output / "incidents.db"),
                "supplier_manifest_sha256": sha(root / "research/greg-contaminants-manifest.jsonl"),
                "provenance": {"carries": "ids", "how": "Every incident carries RN, incident ID, TCEQ URL, incident-file and master record numbers; each saved contaminant entry carries its source record number. Input hashes identify the exact CSVs and ZIPs."}}
    for name, content in [("source-manifest.json", encode(manifest)), ("data-checks.json", encode(checks)),
                          ("review.json", encode(payload["reviews"])),
                          ("pollutant-report.json", encode(payload["pollutant_report"]))]:
        atomic_write(output / name, content)
    r = payload["rounding"]
    print(f"Rounding pound amounts to two decimals: {r.get('measure_amounts_changed', 0):,} of"
          f" {r.get('measure_amounts', 0):,} stored pollutant amounts changed,"
          f" {r.get('measure_amounts_under_hundredth', 0):,} of them filed above zero and now <0.01;"
          f" {r.get('incident_totals_changed', 0):,} of {r.get('incident_totals', 0):,} incident totals changed,"
          f" {r.get('incident_totals_under_hundredth', 0):,} of them now <0.01.", file=sys.stderr)
    report = payload["pollutant_report"]
    print("Spellings counted as each ranked pollutant (all filings): incidents, pounds", file=sys.stderr)
    for pollutant, spellings in report["ranked"].items():
        print(f"  {pollutant}: " + "; ".join(f"{x['spelling']} {x['incidents']}/{x['pounds']}" for x in spellings),
              file=sys.stderr)
    skipped = payload["inputs"]["aliases"]["listed_pollutant_spellings_not_counted"]
    print(f"Alias list spellings filed under a listed pollutant that pollutants.json does not count ({len(skipped)}):",
          file=sys.stderr)
    for listed, spelling in skipped:
        print(f"  {listed}: {spelling}", file=sys.stderr)
    print(f"Most common pollutants not ranked ({len(report['unranked'])} names in all; see pollutant-report.json):",
          file=sys.stderr)
    for x in report["unranked"][:10]:
        print(f"  {x['incidents']:>5} incidents  {x['pounds']:>14} lb  {x['name']}", file=sys.stderr)
    stamp_page(template, output / "index.html", boot)
    shutil.copyfile(api, output / "api.php")
    shutil.copyfile(api.with_name("preview.png"), output / "preview.png")
    print(json.dumps({"page": str(output / "index.html"), "database": str(output / "incidents.db"),
                      "data_version": version, "checks": checks}, indent=2))
    return payload, manifest


def refresh_page(output):
    """Copy the current page and API into an existing build and record their hashes; the database is untouched."""
    here = Path(__file__).resolve().parent
    template, api = here / "dashboard.html", here / "api.php"
    manifest_path = output / "source-manifest.json"
    require(manifest_path.is_file() and (output / "incidents.db").is_file(), "No build to refresh; run a full build first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # v covers api.php too, so a changed api.php gets a new v: the page, the pollutant file and api.php move together.
    v = short_version(manifest["data_version"], sha(api))
    write_pollutant_file(output, output / "incidents.db", v)
    stamp_page(template, output / "index.html", boot_block(output / "incidents.db", manifest["data_version"], v))
    shutil.copyfile(api, output / "api.php")
    shutil.copyfile(api.with_name("preview.png"), output / "preview.png")
    manifest.update({"template_sha256": sha(template), "api_sha256": sha(api),
                     "page_refreshed_at": datetime.now(timezone.utc).isoformat()})
    atomic_write(manifest_path, encode(manifest))
    print(json.dumps({"page_refreshed": str(output / "index.html"), "template_sha256": manifest["template_sha256"],
                      "note": "builder_sha256 is the builder that wrote incidents.db"}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--no-fetch", action="store_true",
                        help="build from the files already in research/ without checking for newer data")
    parser.add_argument("--page-only", action="store_true",
                        help="refresh index.html and api.php in the existing build without rebuilding the database")
    parser.add_argument("--start", default="earliest",
                        help="first incident start date, YYYY-MM-DD, or 'earliest' for the oldest start in the data")
    parser.add_argument("--end", default="latest",
                        help="last incident start date, YYYY-MM-DD, or 'latest' for the newest start in the data")
    args = parser.parse_args()
    root = args.source_root.resolve()
    try:
        if args.page_only:
            refresh_page((args.output or root / "build").resolve())
            return 0
        window = {"start": args.start, "end": args.end}
        for day in (v for v in window.values() if v not in ("earliest", "latest")):
            datetime.strptime(day, "%Y-%m-%d")
        require("earliest" in window.values() or "latest" in window.values() or window["start"] <= window["end"],
                "--start must not be after --end")
        if not args.no_fetch:
            require(fetch_sources.fetch(root / "research") == 0,
                    "could not check for newer data; rerun, or use --no-fetch to build from the saved files")
        build(root, (args.output or root / "build").resolve(), window)
    except (ValueError, OSError, KeyError, csv.Error, zipfile.BadZipFile, sqlite3.Error) as exc:
        print(f"BUILD FAILED; previous output preserved: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
