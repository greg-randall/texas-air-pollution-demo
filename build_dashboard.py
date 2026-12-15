#!/usr/bin/env python3
"""Build the private Texas snapshot using only saved files and Python's stdlib."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import zipfile

WINDOW = {"start": "2023-09-01", "end": "2026-08-31"}
ALIASES = {"benzene": "Benzene", "sulfur dioxide": "Sulfur dioxide", "so2": "Sulfur dioxide",
           "carbon monoxide": "Carbon monoxide", "co": "Carbon monoxide"}
DISPLAY = {"RN102584026": "Valero Port Arthur refinery", "RN100209451": "Motiva Port Arthur refinery",
           "RN102457520": "TotalEnergies Port Arthur refinery"}
SOURCE_REVISION = "d7ce9965c7d0a5039b139328898348cc55bd5db9"
INPUTS = {"export": "research/mail/texas_releases_2023-09_to_2026-08.csv",
          "master": "research/greg-master-index.zip", "contaminants": "research/greg-incident-contaminants.zip"}
CONSUMER = "texas-air-pollution-dashboard"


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


def number(value):
    try:
        n = Decimal(str(value).strip().replace(",", ""))
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def decimal_text(value):
    return None if value is None else format(value, "f")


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


def detail_entries(text):
    result = defaultdict(list)
    for index, part in enumerate(text.split(";"), 1):
        if ":" not in part:
            continue
        name, quantity_unit = part.rsplit(":", 1)
        pollutant = ALIASES.get(name.strip().casefold())
        if not pollutant:
            continue
        m = re.fullmatch(r"\s*(\S+)\s+(.*?)\s*", quantity_unit)
        if m and m[2].upper() == "POUNDS":
            result[pollutant].append({"entry": index, "name": name.strip(), "quantity": m[1],
                                      "decimal": decimal_text(number(m[1]))})
    return result


def prepare(root):
    inputs = {k: {"filename": v, "sha256": sha(root / v), "bytes": (root / v).stat().st_size}
              for k, v in INPUTS.items()}
    manifest_path = root / "research/greg-contaminants-manifest.jsonl"
    supplier_manifest = [json.loads(line) for line in manifest_path.read_text().splitlines() if line.strip()]
    source = [r for r in supplier_manifest if r["path"] == "greg-incident-contaminants.zip"]
    require(len(source) == 1, "Supplier contaminant revision is ambiguous")
    require(source[0]["sha256"] == inputs["contaminants"]["sha256"], "Contaminant ZIP differs from saved supplier manifest")
    require(SOURCE_REVISION in source[0]["url"], "Supplier revision changed; review the new snapshot")
    inputs["contaminants"]["source_url"] = source[0]["url"]
    inputs["contaminants"]["retrieved"] = source[0].get("retrieved")

    with (root / INPUTS["export"]).open(encoding="utf-8-sig", newline="") as f:
        exported = list(enumerate(csv.DictReader(f), 2))
    require(len(exported) == 5865, "Expected revised 5,865-row export")
    by_id = {r["incident_id"]: (line, r) for line, r in exported}
    require(len(by_id) == len(exported), "Duplicate incident IDs in delivered export")
    master = defaultdict(list)
    for line, r in zip_rows(root / INPUTS["master"], "eer_master_all.csv"):
        if r["INCIDENT NO."] in by_id:
            master[r["INCIDENT NO."]].append((line, r))
    require(set(master) == set(by_id), "Some export incidents lack a master-index row")
    contaminants = defaultdict(list)
    for line, r in zip_rows(root / INPUTS["contaminants"], "incident_contaminants.csv"):
        if r["incident_id"] in by_id:
            contaminants[r["incident_id"]].append((line, r))

    incidents, reviews = [], []
    entry_fields = ["report_type", "report_date", "ep_name", "epn", "contaminant", "est_quantity", "units",
                    "emission_limit", "limit_units", "authorization"]
    for incident_id in sorted(by_id, key=int):
        line, raw = by_id[incident_id]
        joins = {(r["RN"], r["TCEQ REGION"]) for _, r in master[incident_id]}
        require(len(joins) == 1, f"{incident_id}: ambiguous RN or region")
        rn, region = next(iter(joins))
        require(bool(rn) and bool(region), f"{incident_id}: missing RN or region")
        iso = date(raw["event_start"])
        require(iso is not None and WINDOW["start"] <= iso[:10] <= WINDOW["end"], f"{incident_id}: start outside date window")
        total = number(raw["total_pounds"])
        require(total is None or total >= 0, f"{incident_id}: negative all-pollutant mass")
        all_entries = [{**{f: r[f] for f in entry_fields}, "source_row": n}
                       for n, r in contaminants[incident_id]]
        matching = [r for r in all_entries if r["report_type"] == raw["report_type"]]
        delivered = detail_entries(raw["chemicals_detail"])
        pollutants = {}
        for pollutant in sorted(set(ALIASES.values())):
            entries = [r for r in matching if ALIASES.get(r["contaminant"].strip().casefold()) == pollutant
                       and r["units"].strip().upper() == "POUNDS"]
            reported = delivered.get(pollutant, [])
            if not entries and not reported:
                continue
            reasons = []
            versions = {r["report_date"] for r in entries}
            if len(versions) > 1:
                reasons.append("More than one matching filing date")
            quantities = [number(r["est_quantity"]) for r in entries]
            if any(q is None for q in quantities) or any(r["decimal"] is None for r in reported):
                reasons.append("Missing or nonnumeric pound quantity")
            if any(q is not None and q < 0 for q in quantities):
                reasons.append("Negative pound quantity")
            # Compare multisets, not totals: equal sums can hide a missing or repeated entry.
            if Counter(quantities) != Counter(number(r["quantity"]) for r in reported):
                all_versions = [r for r in all_entries
                                if ALIASES.get(r["contaminant"].strip().casefold()) == pollutant
                                and r["units"].strip().upper() == "POUNDS"]
                if len({r["report_type"] for r in all_versions}) > 1 and Counter(number(r["est_quantity"]) for r in all_versions) == Counter(number(r["quantity"]) for r in reported):
                    reasons.append("Chemical list in Greg’s export combines INITIAL and FINAL filing rows")
                else:
                    reasons.append("Delivered chemical detail differs from matching filing-version entries")
            signatures = [tuple(r[f] for f in entry_fields) for r in entries]
            if len(set(signatures)) != len(signatures):
                reasons.append("Repeated identical entries at the same emission point")
            if not entries:
                reasons.append("No matching filing-version pound rows")
            amount = None if reasons else sum(quantities, Decimal(0))
            repeated_points = Counter((r["epn"], r["ep_name"], r["contaminant"].casefold()) for r in entries)
            measure = {"pounds": decimal_text(amount), "entry_count": len(entries),
                       "source_rows": [r["source_row"] for r in entries], "delivered_entries": reported,
                       "status": "review" if reasons else "reviewed", "reasons": reasons,
                       "matching_version": raw["report_type"],
                       "matching_version_pounds": decimal_text(sum(quantities, Decimal(0))) if quantities and all(q is not None for q in quantities) else None,
                       "delivered_pounds": decimal_text(sum((number(r["quantity"]) for r in reported), Decimal(0))) if reported and all(r["decimal"] is not None for r in reported) else None,
                       "repeated_points": [{"epn": k[0], "name": k[1], "contaminant": k[2], "count": n}
                                           for k, n in repeated_points.items() if n > 1]}
            pollutants[pollutant] = measure
            if reasons:
                reviews.append({"incident_id": incident_id, "facility_rn": rn, "pollutant": pollutant,
                                "reasons": reasons, "source_rows": measure["source_rows"],
                                "matching_version": measure["matching_version"],
                                "matching_version_pounds": measure["matching_version_pounds"],
                                "delivered_pounds": measure["delivered_pounds"],
                                "delivered_entries": reported, "tceq_url": raw["tceq_url"]})
        end = date(raw["event_end"])
        exclusions = []
        if raw["report_type"] != "FINAL": exclusions.append("Initial estimate" if raw["report_type"] == "INITIAL" else "Not a final filing")
        if not end: exclusions.append("Unknown event end")
        elif end[:10] > WINDOW["end"]: exclusions.append("Projected end after August 31, 2026")
        incidents.append({**raw, "iso": iso, "end_iso": end, "facility_rn": rn, "region": region,
                          "facility_name": DISPLAY.get(rn, raw["regulated_entity_name"]),
                          "total_pounds": decimal_text(total), "pollutants": pollutants,
                          "default_eligible": not exclusions, "filing_warnings": exclusions,
                          "source_rows": {"export": line, "master": [n for n, _ in master[incident_id]]},
                          "source_entries": all_entries})
    payload = {"schema_version": 1, "consumer": CONSUMER, "window": WINDOW, "source_revision": SOURCE_REVISION,
               "inputs": inputs, "incidents": incidents, "reviews": reviews,
               "row_reference": "1-based CSV record number including header; ZIP rows name the inner CSV"}
    checks = validate(payload)
    return payload, checks


def validate(payload):
    rows = payload["incidents"]
    by_id = {r["incident_id"]: r for r in rows}
    regions = Counter(r["region"] for r in rows)
    require(len(rows) == len(by_id) == 5865, "Snapshot must contain 5,865 distinct incidents")
    require(len({r["facility_rn"] for r in rows}) == 1158, "Expected 1,158 RNs")
    require(len(regions) == 16, "Expected 16 TCEQ regions")
    require(len({r["county"] for r in rows}) == 145, "Expected 145 counties as filed")
    for region, n in {"REGION 07 - MIDLAND": 2820, "REGION 10 - BEAUMONT": 333, "REGION 15 - HARLINGEN": 5}.items():
        require(regions[region] == n, f"Unexpected count in {region}")
    final = sorted((r for r in rows if r["default_eligible"] and r["total_pounds"] is not None), key=lambda r: Decimal(r["total_pounds"]), reverse=True)
    require(final[0]["incident_id"] == "423364" and Decimal(final[0]["total_pounds"]) == Decimal("1888431"), "Default statewide leader changed")
    require(max(rows, key=lambda r: Decimal(r["total_pounds"] or "-1"))["incident_id"] == "459905", "All-filings leader changed")
    require(by_id["459905"]["filing_warnings"], "Projected-end warning missing")
    for rn, count in {"RN102584026": 20, "RN100209451": 18, "RN102457520": 44}.items():
        require(sum(r["facility_rn"] == rn for r in rows) == count, f"Facility count changed: {rn}")
    valero = [r for r in rows if r["facility_rn"] == "RN102584026"]
    require(max(valero, key=lambda r: Decimal(r["total_pounds"]))["incident_id"] == "455167", "Valero largest incident changed")
    r = by_id["455167"]
    require(Decimal(r["total_pounds"]) == Decimal("157486.21"), "All-pollutant decimal lost")
    require(Decimal(r["pollutants"]["Sulfur dioxide"]["pounds"]) == Decimal("76170.30") and r["pollutants"]["Sulfur dioxide"]["entry_count"] == 24, "Sulfur dioxide check failed")
    require(Decimal(r["pollutants"]["Benzene"]["pounds"]) == Decimal("8.75") and r["pollutants"]["Benzene"]["entry_count"] == 2, "Benzene check failed")
    benzene = sorted((r for r in valero if r["pollutants"].get("Benzene", {}).get("pounds") is not None), key=lambda r: Decimal(r["pollutants"]["Benzene"]["pounds"]), reverse=True)
    require([r["incident_id"] for r in benzene] == ["455167", "433865", "412281", "429041", "448128"], "Valero benzene order failed")
    require([Decimal(r["pollutants"]["Benzene"]["pounds"]) for r in benzene] == list(map(Decimal, ["8.75", "8.07", "3.84", "3.07", "2.66"])), "Benzene masses failed")
    require(by_id["456921"]["report_type"] == "FINAL" and by_id["456921"]["incident_status"] == "OPEN", "Independent filing and incident labels failed")
    require(by_id["458089"]["report_type"] == "INITIAL", "Motiva initial label failed")
    require({"455708", "457831", "456805"}.issubset({r["incident_id"] for r in payload["reviews"]}), "Known version conflicts were not held")
    return {"result": "passed", "incidents": len(rows), "facilities": 1158, "regions": dict(sorted(regions.items())),
            "counties": 145, "default_incidents": len(final), "pollutant_amounts_held": len(payload["reviews"]),
            "default_first": "423364", "all_filings_first": "459905", "port_arthur_counts": [20, 18, 44],
            "benzene_ids": [r["incident_id"] for r in benzene]}


def atomic_write(path, content):
    temp = path.with_name(path.name + ".pending")
    temp.write_bytes(content)
    os.replace(temp, path)


def build(root, output):
    payload, checks = prepare(root)
    data = encode(payload)
    version = hashlib.sha256(data).hexdigest()
    template = Path(__file__).with_name("dashboard.html")
    require(template.is_file(), "dashboard.html must sit beside build_dashboard.py")
    manifest = {"consumer": CONSUMER, "data_version": version, "source_revision": SOURCE_REVISION,
                "built_at": datetime.now(timezone.utc).isoformat(), "command": "python3 build_dashboard.py",
                "invocation": sys.argv, "window": WINDOW, "inputs": payload["inputs"], "checks": checks,
                "builder_sha256": sha(Path(__file__)), "template_sha256": sha(template),
                "supplier_manifest_sha256": sha(root / "research/greg-contaminants-manifest.jsonl"),
                "provenance": {"carries": "ids", "how": "Every incident carries RN, incident ID, TCEQ URL, export and master record numbers; each saved contaminant entry carries its source record number. Input hashes identify the exact CSVs and ZIPs."}}
    # Escape the HTML script end delimiter in source text without changing decoded JSON.
    embedded = encode({**payload, "data_version": version}).decode().replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    html = template.read_text().replace("__DASHBOARD_DATA__", embedded)
    require("__DASHBOARD_DATA__" not in html, "Unresolved template marker")
    snapshot = output / "snapshots" / (version[:16] + "-" + sha(template)[:8])
    manifest["snapshot"] = str(snapshot.relative_to(output))
    snapshot.mkdir(parents=True, exist_ok=True)
    # A completed version is immutable; timestamps are deliberately outside incident data.
    for filename, content in [("incidents.json", data), ("source-manifest.json", encode(manifest)),
                              ("review.json", encode(payload["reviews"])), ("index.html", html.encode())]:
        atomic_write(snapshot / filename, content)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write(output / "source-manifest.json", encode(manifest))
    atomic_write(output / "data-checks.json", encode(checks))
    atomic_write(output / "review.json", encode(payload["reviews"]))
    atomic_write(output / "index.html", html.encode())
    print(json.dumps({"page": str(output / "index.html"), "data_version": version, "checks": checks}, indent=2))
    return payload, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    root = args.source_root.resolve()
    try:
        build(root, (args.output or root / "build").resolve())
    except (ValueError, OSError, KeyError, csv.Error, zipfile.BadZipFile) as exc:
        print(f"VALIDATION FAILED — previous dashboard preserved: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
