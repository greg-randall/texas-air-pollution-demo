"""Regression checks; no network, browser or model calls."""
from collections import Counter
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import build_dashboard as builder
import fetch_sources


class ParsingTests(unittest.TestCase):
    def test_exact_aliases_units_unknown_and_zero(self):
        parsed = builder.detail_entries("Ethylbenzene: 99 POUNDS; Benzene, methyl-: 40 POUNDS; BENZENE: 0 POUNDS; Benzene: unknown POUNDS; SO2: 7 LBS/HR; CO: 8 POUNDS")
        self.assertEqual(set(parsed), {"Benzene", "Carbon monoxide"})
        self.assertEqual([x["decimal"] for x in parsed["Benzene"]], ["0", None])
        self.assertEqual(builder.number("0.00"), Decimal(0))
        self.assertIsNone(builder.number("nan"))

    def test_validation_failure_preserves_previous_page_and_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "index.html").write_text("last working page")
            (root / "source-manifest.json").write_text("last manifest")
            with patch.object(builder, "prepare", side_effect=ValueError("conflicting RN")):
                with self.assertRaisesRegex(ValueError, "conflicting RN"):
                    builder.build(root, root)
            self.assertEqual((root / "index.html").read_text(), "last working page")
            self.assertEqual((root / "source-manifest.json").read_text(), "last manifest")


class BootTests(unittest.TestCase):
    VERSION = "ab12cd34" + "0" * 56

    def make_db(self, folder):
        path = folder / "incidents.db"
        db = sqlite3.connect(path)
        db.executescript(builder.SCHEMA)
        for i, (county, title) in enumerate([("ZAVALA", "Zavala"), ("BEXAR", "Bexar"), ("BEXAR", "Bexar")]):
            record = {"county_title": title, "incident_id": str(i), "iso": "2024-01-01", "total_pounds": str(i),
                      "default_eligible": True}
            db.execute("INSERT INTO incidents (incident_id, iso, facility_rn, county, facility_name, eligible, search_text,"
                       " record) VALUES (?, ?, ?, ?, 'A', 1, '', ?)",
                       (i, "2024-01-01", "RN1", county, json.dumps(record)))
        db.executemany("INSERT INTO counties VALUES (?, ?)", [("ZAVALA", "Zavala"), ("BEXAR", "Bexar")])
        db.executemany("INSERT INTO pollutant_index VALUES (?, ?, ?, ?)",
                       [("Benzene", "Benzene", 7, 1), ("toluene", "Toluene", 9, 0), ("xylene", "Xylene", 9, 0)])
        coverage = {"included_in_build": 3, "incidents_in_file": 4, "earliest_start": "2003-02-01", "latest_start": "2026-08-31"}
        meta = {"window": {"start": "2003-02-01", "end": "2026-08-31"}, "checks": {"incidents": 3, "default_incidents": 2, "x": 1},
                "pollutants": ["Benzene"], "source_revision": "rev", "data_version": self.VERSION,
                "inputs": {"incidents": {"source_coverage": coverage, "other": 1}}, "reviews": []}
        db.executemany("INSERT INTO meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])
        db.commit()
        db.close()
        return path

    def test_short_version_and_json_for_html(self):
        api = "f" * 64
        expected = hashlib.sha256((self.VERSION + ":" + api).encode()).hexdigest()[:8]
        self.assertEqual(builder.short_version(self.VERSION, api), expected)
        self.assertNotEqual(builder.short_version(self.VERSION, "e" * 64), expected)  # api.php changed
        self.assertNotEqual(builder.short_version("cd" + self.VERSION[2:], api), expected)  # the data changed
        text = builder.json_for_html({"a": "x</script><b>"})
        self.assertNotIn("</", text)
        self.assertIn("<\\/script>", text)
        self.assertEqual(json.loads(text.replace("<\\/", "</")), {"a": "x</script><b>"})

    def test_boot_block_holds_only_what_the_page_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            boot = builder.boot_block(self.make_db(Path(temp)), self.VERSION, "1234abcd")
        self.assertEqual(boot["v"], "1234abcd")
        self.assertEqual(boot["counties"], ["Bexar", "Zavala"])
        self.assertEqual(boot["listed_counts"], {"Benzene": 7})
        self.assertEqual(boot["meta"]["checks"], {"incidents": 3, "default_incidents": 2})
        coverage = {"incidents_in_file": 4, "included_in_build": 3}
        self.assertEqual(boot["meta"]["inputs"], {"incidents": {"source_coverage": coverage}})
        self.assertEqual(set(boot["meta"]), {"window", "checks", "pollutants", "source_revision", "inputs"})
        # The opening view, read from the finished database's records.
        self.assertEqual([r["incident_id"] for r in boot["first"]["incidents"]], ["2", "1", "0"])
        self.assertEqual(boot["first"]["total"], 3)

    def test_first_page_is_the_opening_view(self):
        def record(n, iso, total, eligible=True):
            return {"incident_id": str(n), "iso": iso, "total_pounds": total, "default_eligible": eligible}
        window = {"start": "2003-02-01", "end": "2026-08-31"}
        self.assertEqual(builder.opening_window(window), {"start": "2023-09-01", "end": "2026-08-31"})
        # Three years back from a leap day rolls over the way the page's Date.UTC does: 2021-02-29 is March 1, plus one.
        self.assertEqual(builder.opening_window({"start": "2003-02-01", "end": "2024-02-29"})["start"], "2021-03-02")
        # Never before the data's first day.
        self.assertEqual(builder.opening_window({"start": "2024-06-01", "end": "2026-08-31"})["start"], "2024-06-01")
        rows = [record(1000 + i, f"2025-01-{1 + i % 28:02d}T10:00:00", f"{i}.5") for i in range(35)]
        rows += [record(1, "2023-08-31T23:59:00", "99999"),       # the day before the opening view
                 record(2, "2023-09-01T00:00:00", "5000.25"),     # its first minute
                 record(3, "2026-08-31T23:59:00", "6000"),        # the last minute of its last day
                 record(4, "2025-05-05T05:00:00", "77777", False),  # left out
                 record(5, "2025-05-06T05:00:00", None)]           # unknown total: counted, sorted last
        first = builder.first_page({"incidents": rows}, window)
        self.assertEqual(set(first), {"incidents", "total", "base", "held", "facility", "suggestions"})
        self.assertEqual((first["total"], first["base"], first["held"], first["facility"], first["suggestions"]),
                         (38, 38, 0, None, []))
        ids = [r["incident_id"] for r in first["incidents"]]
        self.assertEqual(len(ids), 30)
        self.assertEqual(ids[:4], ["3", "2", "1034", "1033"])  # largest first; 1 and 4 are not in it
        self.assertNotIn("5", ids)
        self.assertTrue(all(r["default_eligible"] for r in first["incidents"]))
        self.assertEqual([r["weight"] for r in first["incidents"][:3]], ["6000", "5000.25", "34.5"])
        # Equal amounts: the larger incident ID first, as the API orders them.
        tie = builder.first_page({"incidents": [record(7, "2025-01-01T00:00:00", "1.0"), record(8, "2025-01-01T00:00:00", "1")]},
                                 window)
        self.assertEqual([r["incident_id"] for r in tie["incidents"]], ["8", "7"])

    def test_pollutant_file_is_sorted_versioned_and_replaces_older_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            (out / "pollutants-deadbeef.json").write_text("[]")
            path = builder.write_pollutant_file(out, self.make_db(out), "1234abcd")
            self.assertEqual(path.name, "pollutants-1234abcd.json")
            self.assertEqual(json.loads(path.read_text()), [["Toluene", 9], ["Xylene", 9], ["Benzene", 7]])
            self.assertEqual([p.name for p in out.glob("pollutants-*.json")], ["pollutants-1234abcd.json"])

    def test_page_only_refresh_gives_the_page_and_pollutant_file_the_v_api_php_computes(self):
        here = Path(builder.__file__).resolve().parent
        v = builder.short_version(self.VERSION, builder.sha(here / "api.php"))
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            self.make_db(out)
            (out / "source-manifest.json").write_text(json.dumps({"data_version": self.VERSION}))
            (out / "pollutants-ab12cd34.json").write_text("[]")  # named for an older v
            with patch("builtins.print"):
                builder.refresh_page(out)
            page = (out / "index.html").read_text(encoding="utf-8")
            boot = json.loads(page.split('<script type="application/json" id="boot">')[1].split("</script>")[0])
            self.assertEqual(boot["v"], v)
            self.assertEqual([p.name for p in out.glob("pollutants-*.json")], [f"pollutants-{v}.json"])
            self.assertEqual((out / "api.php").read_bytes(), (here / "api.php").read_bytes())

    def test_a_facility_rn_that_is_not_rn_and_nine_digits_fails_the_build(self):
        def payload(rn):
            return {"reviews": [], "incidents": [{"incident_id": "1", "facility_rn": rn, "region": "R", "county": "BEXAR",
                                                  "total_pounds": "1", "pollutants": {}, "default_eligible": True}]}
        self.assertEqual(builder.validate(payload("RN100000001"))["facilities"], 1)
        for bad in ("RN1", "RN1000000010", "rn100000001", "RN10000000A", "RN100000001\n", " RN100000001"):
            with self.assertRaisesRegex(ValueError, "not an RN", msg=bad):
                builder.validate(payload(bad))


class ExportColumnTests(unittest.TestCase):
    @staticmethod
    def row(name, quantity, units="POUNDS", epn="1", ep_name="Stack"):
        return {"contaminant": name, "est_quantity": quantity, "units": units, "epn": epn, "ep_name": ep_name}

    def test_particulates_count_once_per_emission_point_and_chemical_list_is_largest_first(self):
        rows = [self.row("PM10", "5"), self.row("Particulate Matter", "8"), self.row("PM2.5", "2"),
                self.row("PM10", "4", epn="2"), self.row("Benzene", "1.5"), self.row("Water", "10"),
                self.row("Opacity", "90", units="% OPACITY"), self.row("Toluene", "", units="POUNDS")]
        total, detail, _ = builder.pound_summary(rows)
        self.assertEqual(total, "13.5")  # 8 + 4 particulates and 1.5 benzene; water is not counted
        # Every row is listed, whatever its units, largest quantity first.
        self.assertTrue(detail.startswith("Opacity: 90 % OPACITY; Water: 10 POUNDS; Particulate Matter: 8 POUNDS; "))
        self.assertIn("Toluene: (qty unknown) POUNDS", detail)

    def test_no_pound_rows_gives_zero(self):
        self.assertEqual(builder.pound_summary([])[0], "0.0")


class RoundingTests(unittest.TestCase):
    row = staticmethod(ExportColumnTests.row)

    def test_each_filed_amount_rounds_half_up_to_two_decimals(self):
        self.assertEqual(builder.round_pounds(Decimal("0.005")), Decimal("0.01"))
        self.assertEqual(builder.round_pounds(Decimal("0.0049")), Decimal("0"))
        self.assertEqual(str(builder.round_pounds(Decimal("13299.1729"))), "13299.17")
        self.assertEqual(str(builder.round_pounds(Decimal("2.675"))), "2.68")
        # Two decimals or fewer keep their filed text.
        for filed in ("1.5", "1.50", "100", "0", "0.01"):
            self.assertEqual(str(builder.round_pounds(Decimal(filed))), filed)
        self.assertIsNone(builder.round_pounds(None))

    def test_above_zero_but_rounding_to_zero_is_flagged_and_exact_zero_is_not(self):
        self.assertEqual(builder.pounds_text(Decimal("0.0049"), Decimal("0.00")), "<0.01")
        self.assertEqual(builder.pounds_text(Decimal("0.00001"), Decimal("0.00")), "<0.01")
        self.assertEqual(builder.pounds_text(Decimal("0"), Decimal("0")), "0")
        self.assertEqual(builder.pounds_text(Decimal("0.005"), Decimal("0.01")), "0.01")
        self.assertIsNone(builder.pounds_text(None, None))
        self.assertEqual(builder.pounds_value("<0.01"), Decimal(0))  # sorts and sums as zero
        self.assertEqual(builder.pounds_value("2.5"), Decimal("2.5"))
        self.assertIsNone(builder.pounds_value(None))

    def test_incident_total_is_the_exact_sum_of_rounded_amounts(self):
        total, _, exact = builder.pound_summary([self.row("Benzene", "13299.1729")])
        self.assertEqual((total, exact), ("13299.17", Decimal("13299.1729")))
        # 1.005 + 1.005 is 2.01 rounded once at the end, but each amount rounds to 1.01 first: 2.02.
        total, _, exact = builder.pound_summary([self.row("Benzene", "1.005"), self.row("Toluene", "1.005")])
        self.assertEqual((total, exact), ("2.02", Decimal("2.010")))
        self.assertNotEqual(builder.round_pounds(exact), Decimal(total))
        # Whole and one-decimal totals keep the text they had: at least one decimal, no trailing zeros.
        self.assertEqual(builder.pound_summary([self.row("Benzene", "100"), self.row("Toluene", "1.10")])[0], "101.1")
        self.assertEqual(builder.pound_summary([self.row("Benzene", "100.00")])[0], "100.0")

    def test_incident_total_of_only_tiny_amounts_is_flagged(self):
        self.assertEqual(builder.pound_summary([self.row("Benzene", "0.0049"), self.row("Toluene", "0.004")])[0], "<0.01")
        self.assertEqual(builder.pound_summary([self.row("PM10", "0.004"), self.row("Particulate Matter", "0.003")])[0],
                         "<0.01")
        self.assertEqual(builder.pound_summary([self.row("Benzene", "0")])[0], "0.0")  # filed as zero: not flagged
        self.assertEqual(builder.pound_summary([self.row("Benzene", "0.0049"), self.row("Toluene", "1")])[0], "1.0")

    def test_as_filed_pound_text_has_exactly_two_decimals(self):
        for filed, shown in (("741315.0212", "741315.02"), ("0.001", "<0.01"), ("0.00001", "<0.01"), ("0", "0.00"),
                             ("0.0", "0.00"), ("100", "100.00"), ("0.005", "0.01"), ("1.5", "1.50"), ("", ""),
                             ("unknown", "unknown")):
            self.assertEqual(builder.filed_pounds(filed), shown, filed)
        detail = ("Sulfur dioxide: 741315.0212 POUNDS; CO: 0.001 POUNDS; Opacity: 100.0 % OPACITY; SO2: 7.1234 LBS/HR; "
                  "Benzene: 0 POUNDS; Toluene: (qty unknown) POUNDS; Odd: name: 2.345 pounds")
        self.assertEqual(builder.round_detail(detail),
                         "Sulfur dioxide: 741315.02 POUNDS; CO: <0.01 POUNDS; Opacity: 100.0 % OPACITY; SO2: 7.1234 LBS/HR; "
                         "Benzene: 0.00 POUNDS; Toluene: (qty unknown) POUNDS; Odd: name: 2.35 pounds")
        self.assertIsNone(builder.round_detail(None))

    def test_chemical_list_decimal_is_rounded_but_the_filed_text_is_kept(self):
        parsed = builder.detail_entries("Benzene: 0.0049 POUNDS; Benzene: 13299.1729 POUNDS")
        self.assertEqual([(x["quantity"], x["decimal"]) for x in parsed["Benzene"]],
                         [("0.0049", "<0.01"), ("13299.1729", "13299.17")])

    def test_pollutant_report_sums_rounded_amounts(self):
        report = builder.pollutant_report({"1": [(2, {"contaminant": "Propane", "est_quantity": "1.005", "units": "POUNDS"})],
                                           "2": [(3, {"contaminant": "Propane", "est_quantity": "1.005", "units": "POUNDS"})]})
        self.assertEqual(report["unranked"], [{"name": "Propane", "incidents": 2, "pounds": "2.02"}])

    def test_flagged_total_sorts_as_zero_on_the_first_page(self):
        def record(n, total):
            return {"incident_id": str(n), "iso": "2025-01-01T00:00:00", "total_pounds": total, "default_eligible": True}
        first = builder.first_page({"incidents": [record(1, "<0.01"), record(2, "0.0"), record(3, "0.01")]},
                                   builder.DEFAULT_WINDOW)
        # Ties with the exact zero, so the larger incident ID comes first.
        self.assertEqual([r["incident_id"] for r in first["incidents"]], ["3", "2", "1"])
        self.assertEqual([r["weight"] for r in first["incidents"]], ["0.01", "0.0", "<0.01"])


class PrepareTests(unittest.TestCase):
    """prepare() on a tiny set of saved files: each pollutant's amount is the sum of its rounded entries."""
    INCIDENTS = ["incident_id", "incident_status", "report_type", "report_date", "owner_name", "cn", "regulated_entity_name",
                 "rn", "physical_location", "county", "event_type", "event_start", "event_end", "event_duration",
                 "notification_date", "notification_method", "notification_jurisdictions", "publication_status", "cause",
                 "actions", "basis", "latitude", "longitude", "geocode_source"]
    CONTAMINANTS = ["incident_id", "incident_status", "report_type", "report_date", "owner_name", "regulated_entity_name",
                    "county", "event_type", "event_start", "event_end", "ep_name", "epn", "contaminant", "est_quantity", "units",
                    "emission_limit", "limit_units", "authorization", "latitude", "longitude", "geocode_source"]
    MASTER = ["INCIDENT NO.", "RN", "RE NAME", "START DATE/TIME", "END DATE/TIME", "REPORT TYPE", "REPORT DATE", "EVENT TYPE",
              "ASSOCIATED CUSTOMER", "COUNTY", "TCEQ REGION", "source_month"]

    @staticmethod
    def write_zip(path, member, header, rows):
        import csv
        import io
        import zipfile
        text = io.StringIO()
        writer = csv.DictWriter(text, header, restval="")
        writer.writeheader()
        writer.writerows(rows)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(member, text.getvalue())

    def make_root(self, folder):
        research = folder / "research"
        research.mkdir()
        incident = {"incident_status": "CLOSED", "report_type": "FINAL", "owner_name": "Owner Co", "rn": "RN100000001",
                    "regulated_entity_name": "ACME PLANT", "physical_location": "SOMEWHERE", "county": "HARRIS",
                    "event_type": "EMISSIONS EVENT", "event_start": "01/02/2024 10:00 AM", "event_end": "01/02/2024 11:00 AM",
                    "cause": "A leak"}
        self.write_zip(research / "greg-incidents.zip", "incidents.csv", self.INCIDENTS,
                       [{**incident, "incident_id": i} for i in ("1", "2", "3")])
        self.write_zip(research / "greg-master-index.zip", "eer_master_all.csv", self.MASTER,
                       [{"INCIDENT NO.": i, "RN": "RN100000001", "TCEQ REGION": "REGION 12 - HOUSTON"} for i in ("1", "2", "3")])
        pounds = {"units": "POUNDS", "report_type": "FINAL", "report_date": "01/03/2024"}
        entries = [("1", "Benzene", "0.0049", "A", {"emission_limit": "0.594", "limit_units": "POUNDS"}),
                   ("1", "H2S", "13299.1729", "A", {"emission_limit": "12.474", "limit_units": "LBS/HR"}),
                   ("1", "Propane", "0", "A", {}), ("1", "Toluene", "1.005", "A", {}), ("1", "Toluene", "1.005", "B", {}),
                   ("1", "Sulfur dioxide", "7.1234", "A", {"units": "LBS/HR"}),
                   ("1", "Opacity", "20.125", "A", {"units": "% OPACITY"}),
                   ("2", "Benzene", "0.004", "A", {}),
                   # 3 is a final filing whose chemical list also holds the initial filing's row: the two differ only
                   # past the second decimal, and the amount is withheld on the exact values.
                   ("3", "Benzene", "1.004", "A", {}),
                   ("3", "Benzene", "1.003", "A", {"report_type": "INITIAL", "report_date": "01/02/2024"})]
        self.write_zip(research / "greg-incident-contaminants.zip", "incident_contaminants.csv", self.CONTAMINANTS,
                       [{"incident_id": i, "ep_name": "Stack " + epn, "epn": epn, "contaminant": name,
                         "est_quantity": quantity, **pounds, **extra}
                        for i, name, quantity, epn, extra in entries])
        (research / "greg-contaminant-aliases-conservative.yaml").write_text("Propane:\n- PROPANE\n")
        revision = "a" * 40
        lines = [json.dumps({"url": f"https://example.org/x/tceq-air-quality-events/{revision}/{name}", "path": name,
                             "sha256": builder.sha(research / name), "retrieved": "2026-12-16"})
                 for name in ("greg-incidents.zip", "greg-master-index.zip", "greg-incident-contaminants.zip",
                              "greg-contaminant-aliases-conservative.yaml")]
        (research / "greg-contaminants-manifest.jsonl").write_text("\n".join(lines) + "\n")

    def test_every_pollutant_amount_is_the_sum_of_rounded_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            self.make_root(Path(temp))
            try:
                payload, checks = builder.prepare(Path(temp), {"start": "2024-01-01", "end": "2024-12-31"})
            finally:
                builder.MERGES.clear()
                builder.MERGE_LABELS.clear()
        by_id = {r["incident_id"]: r for r in payload["incidents"]}
        one = by_id["1"]
        self.assertEqual({p: (m["pounds"], m["under_hundredth"]) for p, m in one["pollutants"].items()},
                         {"Benzene": ("<0.01", True), "Hydrogen sulfide": ("13299.17", False)})
        self.assertEqual({m[0]: m[2] for m in payload["measures"] if m[1] == 1}, {"propane": "0", "toluene": "2.02"})
        # 0.00 + 13299.17 + 0 + 1.01 + 1.01: the exact sum of the rounded amounts.
        self.assertEqual((one["total_pounds"], one["total_under_hundredth"]), ("13301.19", False))
        self.assertEqual((by_id["2"]["total_pounds"], by_id["2"]["total_under_hundredth"]), ("<0.01", True))
        self.assertEqual(by_id["2"]["pollutants"]["Benzene"]["pounds"], "<0.01")
        self.assertEqual(payload["rounding"], {"incident_totals": 3, "incident_totals_changed": 3,
                                               "incident_totals_under_hundredth": 1, "measure_amounts": 5,
                                               "measure_amounts_changed": 4, "measure_amounts_under_hundredth": 2})
        self.assertEqual((checks["incidents"], checks["pollutant_amounts_held"]), (3, 1))
        # As-filed pound text is stored with two decimals once every check has run; other units stay as filed.
        self.assertEqual([(e["contaminant"], e["est_quantity"], e["units"], e["emission_limit"], e["limit_units"])
                          for e in one["source_entries"]],
                         [("Benzene", "<0.01", "POUNDS", "0.59", "POUNDS"), ("H2S", "13299.17", "POUNDS", "12.474", "LBS/HR"),
                          ("Propane", "0.00", "POUNDS", "", ""), ("Toluene", "1.01", "POUNDS", "", ""),
                          ("Toluene", "1.01", "POUNDS", "", ""), ("Sulfur dioxide", "7.1234", "LBS/HR", "", ""),
                          ("Opacity", "20.125", "% OPACITY", "", "")])
        self.assertEqual(one["chemicals_detail"],
                         "H2S: 13299.17 POUNDS; Opacity: 20.125 % OPACITY; Sulfur dioxide: 7.1234 LBS/HR; "
                         "Toluene: 1.01 POUNDS; Toluene: 1.01 POUNDS; Benzene: <0.01 POUNDS; Propane: 0.00 POUNDS")
        three = by_id["3"]["pollutants"]["Benzene"]
        self.assertEqual((three["pounds"], three["status"], three["reasons"]),
                         (None, "review", ["Chemical list combines INITIAL and FINAL filing rows"]))
        self.assertEqual([e["quantity"] for e in three["delivered_entries"]], ["1.00", "1.00"])
        self.assertEqual([e["est_quantity"] for e in by_id["3"]["source_entries"]], ["1.00", "1.00"])
        self.assertEqual(by_id["3"]["chemicals_detail"], "Benzene: 1.00 POUNDS; Benzene: 1.00 POUNDS")
        self.assertEqual([e["quantity"] for e in payload["reviews"][0]["delivered_entries"]], ["1.00", "1.00"])


class PollutantTests(unittest.TestCase):
    def test_spellings_match_case_insensitively_and_lookalikes_do_not(self):
        for spelling in ("Hydrogen Sulfide", "h2s", "ANHYDROUS AMMONIA", "SULFER DIOXIDE", "co (startup/shutdown)"):
            self.assertIn(spelling.casefold(), builder.ALIASES)
        for lookalike in ("Ethylbenzene", "SOx", "TRS", "Chlorobenzene", "Ammonium nitrate"):
            self.assertNotIn(lookalike.casefold(), builder.ALIASES)

    def test_unlisted_pollutants_are_matched_by_casefolded_spelling(self):
        self.assertEqual(builder.pollutant_key("  Toluene "), "toluene")
        self.assertEqual(builder.pollutant_key("TOLUENE"), builder.pollutant_key("toluene"))
        self.assertEqual(builder.pollutant_key("H2S"), "Hydrogen sulfide")
        # With no alias list loaded, spellings are not merged.
        self.assertNotEqual(builder.pollutant_key("Nitrogen Oxides (NOx)"), builder.pollutant_key("NOX"))

    def test_local_file_hashes_match_what_git_and_sha256_report(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "f.txt"
            path.write_bytes(b"hello\n")
            blob, plain, size = fetch_sources.local_hashes(path)
            self.assertEqual(blob, "ce013625030ba8dba906f756967f9e9ca394464a")
            self.assertEqual(plain, "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03")
            self.assertEqual(size, 6)

    def test_alias_list_merges_other_spellings_but_never_the_listed_pollutants(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aliases.yaml"
            path.write_text("Nitrogen Oxides (NOx):\n- NOX\n- Nirogen Oxides\nHydrogen Sulfide:\n- H2S\n- Dihydrogen Sulfide\n")
            try:
                not_counted = builder.load_merges(path)
                self.assertEqual(builder.pollutant_key("NOX"), "nitrogen oxides (nox)")
                self.assertEqual(builder.pollutant_key("nirogen oxides"), builder.pollutant_key("Nitrogen Oxides (NOx)"))
                self.assertEqual(builder.MERGE_LABELS["nitrogen oxides (nox)"], "Nitrogen Oxides (NOx)")
                self.assertEqual(builder.pollutant_key("H2S"), "Hydrogen sulfide")
                self.assertEqual(builder.pollutant_key("Dihydrogen Sulfide"), "dihydrogen sulfide")
                self.assertEqual(not_counted, [("Hydrogen sulfide", "Dihydrogen Sulfide")])
                path.write_text("A:\n- x\nB:\n- X\n")
                with self.assertRaisesRegex(ValueError, "listed under both"):
                    builder.load_merges(path)
            finally:
                builder.MERGES.clear()
                builder.MERGE_LABELS.clear()

    def test_chemical_list_can_be_read_for_any_pollutant(self):
        text = "Toluene: 5 POUNDS; TOLUENE: 2 POUNDS; Benzene: 1 POUNDS; Toluene: 9 LBS/HR"
        self.assertEqual(set(builder.detail_entries(text)), {"Benzene"})
        every = builder.detail_entries(text, builder.pollutant_key)
        self.assertEqual({k: [e["quantity"] for e in v] for k, v in every.items()},
                         {"toluene": ["5", "2"], "Benzene": ["1"]})

    def test_a_spelling_cannot_belong_to_two_pollutants(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pollutants.json"
            path.write_text(json.dumps([{"name": "A", "spellings": ["x"]}, {"name": "B", "spellings": ["X"]}]))
            with self.assertRaisesRegex(ValueError, "two pollutants"):
                builder.load_pollutants(path)

    def test_report_counts_each_spelling_and_lists_what_is_unranked(self):
        def row(name, quantity, units="POUNDS"):
            return (2, {"contaminant": name, "est_quantity": quantity, "units": units})
        report = builder.pollutant_report({"1": [row("H2S", "2"), row("Hydrogen Sulfide", "3"), row("Opacity", "9", "% OPACITY"),
                                                 row("Propane", "5")],
                                           "2": [row("H2S", "1.5"), row("PROPANE", "1")]})
        self.assertEqual(report["ranked"]["Hydrogen sulfide"],
                         [{"spelling": "H2S", "incidents": 2, "pounds": "3.5"},
                          {"spelling": "Hydrogen Sulfide", "incidents": 1, "pounds": "3"}])
        self.assertEqual(report["unranked"], [{"name": "Propane", "incidents": 2, "pounds": "6"}])


class DatabaseTests(unittest.TestCase):
    def test_to_micro_is_exact_and_rejects_more_than_two_decimals(self):
        self.assertEqual(builder.to_micro("1888431.00"), 1888431000000)
        self.assertEqual(builder.to_micro("0.01"), 10000)
        self.assertEqual(builder.to_micro("5"), 5000000)
        self.assertEqual(builder.to_micro("<0.01"), 0)  # filed above zero, rounded to 0.00: sorts and sums as zero
        self.assertIsNone(builder.to_micro(None))
        for bad in ("0.001", "0.000001"):
            with self.assertRaises(ValueError):
                builder.to_micro(bad)

    def test_columns_and_one_measures_table_hold_exact_integers(self):
        def record(n, rn, total, eligible, benzene):
            return {"incident_id": str(n), "iso": f"2024-01-0{n}T03:04:00", "facility_rn": rn, "county": "BEXAR",
                    "facility_name": "Acme Plant", "regulated_entity_name": "ACME", "owner_name": "Owner CO",
                    "total_pounds": total, "default_eligible": eligible, "chemicals_detail": "x", "source_entries": [],
                    "pollutants": {"Benzene": {"pounds": benzene, "status": "reviewed" if benzene else "review",
                                               "entry_count": 2, "reasons": [] if benzene else ["why"],
                                               "source_rows": [3, 4], "delivered_entries": [], "repeated_points": []}}}
        payload = {"window": builder.DEFAULT_WINDOW, "source_revision": "r",
                   "inputs": {}, "reviews": [], "row_reference": "x", "pollutants": ["Benzene"],
                   "incidents": [record(1, "RN1", "10.25", True, "0.1"), record(2, "RN2", None, False, None)],
                   "measures": [("toluene", 1, "2.5", "reviewed", 1, "[]", "[4]"),
                                ("toluene", 2, None, "review", 0, '["x"]', "[]"),
                                ("xylene", 1, "<0.01", "reviewed", 1, "[]", "[5]"),
                                ("xylene", 2, "0", "reviewed", 1, "[]", "[6]")],
                   "pollutant_index": []}
        payload["incidents"].append(record(3, "RN3", "<0.01", True, "<0.01"))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "incidents.db"
            builder.write_db(path, payload, "v1", {"result": "passed"})
            db = sqlite3.connect(path)
            rows = db.execute("SELECT incident_id, county, eligible, total_micro, search_text, record"
                              " FROM incidents ORDER BY 1").fetchall()
            benzene = db.execute("SELECT incident_id, pounds, micro, status, entry_count, reasons, source_rows FROM measures"
                                 " WHERE pollutant = 'Benzene' ORDER BY 1").fetchall()
            total = db.execute("SELECT SUM(micro) FROM measures WHERE pollutant = 'toluene'").fetchone()[0]
            xylene = db.execute("SELECT incident_id, pounds, micro, under_hundredth FROM measures"
                                " WHERE pollutant = 'xylene' ORDER BY 1").fetchall()
            flagged = db.execute("SELECT incident_id, total_micro, total_under_hundredth FROM incidents ORDER BY 1").fetchall()
            benzene_tiny = db.execute("SELECT micro, under_hundredth FROM measures WHERE pollutant = 'Benzene'"
                                      " AND incident_id = 3").fetchone()
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertEqual(rows[0][1:5], ("BEXAR", 1, 10250000, "acme plant\nacme\nowner co\nrn1\n1"))
        self.assertEqual(rows[1][1:4], ("BEXAR", 0, None))
        self.assertIn("source_entries", json.loads(rows[0][5]))
        self.assertEqual(benzene, [(1, "0.1", 100000, "reviewed", 2, "[]", "[3,4]"),
                                   (2, None, None, "review", 2, '["why"]', "[3,4]"),
                                   (3, "<0.01", 0, "reviewed", 2, "[]", "[3,4]")])
        self.assertEqual(total, 2500000)  # exactly 2.5 pounds in micro-pounds
        # "<0.01" is stored as zero with its flag; an amount filed as exactly zero is not flagged.
        self.assertEqual(xylene, [(1, "<0.01", 0, 1), (2, "0", 0, 0)])
        self.assertEqual(flagged, [(1, 10250000, 0), (2, None, 0), (3, 0, 1)])
        self.assertEqual(benzene_tiny, (0, 1))
        self.assertTrue({"measures_pollutant_micro", "incidents_county", "incidents_rn"} <= indexes)

    def test_a_failed_database_write_leaves_no_pending_file(self):
        record = {"incident_id": "7", "iso": "2024-01-02T03:04:00", "facility_rn": "RN100000001", "county": "BEXAR",
                  "facility_name": "A", "regulated_entity_name": "A", "owner_name": "A", "total_pounds": "1.234",
                  "default_eligible": True, "pollutants": {}}
        payload = {"window": builder.DEFAULT_WINDOW, "source_revision": "r", "inputs": {}, "incidents": [record],
                   "reviews": [], "row_reference": "x", "pollutants": [], "measures": [], "pollutant_index": []}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "incidents.db"
            with self.assertRaisesRegex(ValueError, "more than 2 decimals"):
                builder.write_db(path, payload, "v1", {"result": "passed"})
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_retired_columns_indexes_and_meta_keys_are_gone(self):
        record = {"incident_id": "7", "iso": "2024-01-02T03:04:00", "facility_rn": "RN1", "chemicals_detail": "x", "county": "DEWITT",
                  "facility_name": "A", "regulated_entity_name": "A", "owner_name": "A", "total_pounds": None, "default_eligible": True,
                  "source_entries": [{"contaminant": "Benzene"}],
                  "pollutants": {"Benzene": {"pounds": "1", "delivered_entries": [1], "repeated_points": [],
                                             "source_rows": [3], "status": "reviewed", "entry_count": 1, "reasons": []}}}
        payload = {"window": builder.DEFAULT_WINDOW, "source_revision": "r",
                   "inputs": {}, "incidents": [record], "reviews": [], "row_reference": "x", "pollutants": ["Benzene"],
                   "measures": [("toluene", 7, "2.5", "reviewed", 1, "[]", "[4]")],
                   "pollutant_index": [{"key": "toluene", "label": "Toluene", "incidents": 1, "listed": False}]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "incidents.db"
            builder.write_db(path, payload, "v1", {"result": "passed"})
            db = sqlite3.connect(path)
            columns = [c[1] for c in db.execute("PRAGMA table_info(incidents)")]
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            keys = {r[0] for r in db.execute("SELECT key FROM meta")}
            record_json = json.loads(db.execute("SELECT record FROM incidents WHERE incident_id = 7").fetchone()[0])
            window = json.loads(db.execute("SELECT value FROM meta WHERE key = 'window'").fetchone()[0])
            measure = db.execute("SELECT pollutant, incident_id, pounds, status FROM measures").fetchall()
            index = db.execute("SELECT key, label, incidents, listed FROM pollutant_index").fetchall()
            counties = db.execute("SELECT county, title FROM counties").fetchall()
        self.assertNotIn("lean", columns)
        self.assertNotIn("full", columns)
        self.assertNotIn("incidents_iso", indexes)
        self.assertFalse({"schema_version", "consumer"} & keys)
        self.assertIn("source_entries", record_json)
        self.assertEqual(window, builder.DEFAULT_WINDOW)
        self.assertEqual(measure, [("Benzene", 7, "1", "reviewed"), ("toluene", 7, "2.5", "reviewed")])
        self.assertEqual(index, [("toluene", "Toluene", 1, 0)])
        self.assertEqual(counties, [("DEWITT", "DeWitt")])

    def test_county_titles_must_uppercase_back_to_the_stored_county(self):
        self.assertEqual(builder.county_titles(["VAN ZANDT", "DEWITT", "BEXAR"]),
                         [("BEXAR", "Bexar"), ("DEWITT", "DeWitt"), ("VAN ZANDT", "Van Zandt")])
        with patch.object(builder, "county_name", return_value="Wrong"):
            with self.assertRaisesRegex(ValueError, "does not uppercase back"):
                builder.county_titles(["BEXAR"])
        with self.assertRaisesRegex(ValueError, "letters and spaces"):
            builder.county_titles(["ST. CLAIR"])  # api.php refuses a county with anything else


def known_snapshot_checks(payload):
    """Known answers reviewed by hand for Sep 2023 to Aug 2026 at revision d7ce996. Not applicable to other data."""
    require = builder.require
    value = builder.pounds_value  # amount text as a Decimal; "<0.01" is zero
    rows = payload["incidents"]
    by_id = {r["incident_id"]: r for r in rows}
    regions = Counter(r["region"] for r in rows)
    require(len(rows) == 5865, "Snapshot must contain 5,865 distinct incidents")
    require(len({r["facility_rn"] for r in rows}) == 1158, "Expected 1,158 RNs")
    require(len(regions) == 16, "Expected 16 TCEQ regions")
    require(len({r["county"] for r in rows}) == 145, "Expected 145 counties as filed")
    for region, n in {"REGION 07 - MIDLAND": 2820, "REGION 10 - BEAUMONT": 333, "REGION 15 - HARLINGEN": 5}.items():
        require(regions[region] == n, f"Unexpected count in {region}")
    final = sorted((r for r in rows if r["default_eligible"] and r["total_pounds"] is not None), key=lambda r: value(r["total_pounds"]), reverse=True)
    require(final[0]["incident_id"] == "423364" and value(final[0]["total_pounds"]) == Decimal("1888431"), "Default statewide leader changed")
    require(max(rows, key=lambda r: value(r["total_pounds"] or "-1"))["incident_id"] == "459905", "All-filings leader changed")
    require(by_id["459905"]["filing_warnings"], "Projected-end warning missing")
    for rn, count in {"RN102584026": 20, "RN100209451": 18, "RN102457520": 44}.items():
        require(sum(r["facility_rn"] == rn for r in rows) == count, f"Facility count changed: {rn}")
    valero = [r for r in rows if r["facility_rn"] == "RN102584026"]
    require(max(valero, key=lambda r: value(r["total_pounds"]))["incident_id"] == "455167", "Valero largest incident changed")
    r = by_id["455167"]
    require(value(r["total_pounds"]) == Decimal("157486.21"), "All-pollutant decimal lost")
    require(value(r["pollutants"]["Sulfur dioxide"]["pounds"]) == Decimal("76170.30") and r["pollutants"]["Sulfur dioxide"]["entry_count"] == 24, "Sulfur dioxide check failed")
    require(value(r["pollutants"]["Benzene"]["pounds"]) == Decimal("8.75") and r["pollutants"]["Benzene"]["entry_count"] == 2, "Benzene check failed")
    benzene = sorted((r for r in valero if r["pollutants"].get("Benzene", {}).get("pounds") is not None), key=lambda r: value(r["pollutants"]["Benzene"]["pounds"]), reverse=True)
    require([r["incident_id"] for r in benzene] == ["455167", "433865", "412281", "429041", "448128"], "Valero benzene order failed")
    require([value(r["pollutants"]["Benzene"]["pounds"]) for r in benzene] == list(map(Decimal, ["8.75", "8.07", "3.84", "3.07", "2.66"])), "Benzene masses failed")
    require(by_id["456921"]["report_type"] == "FINAL" and by_id["456921"]["incident_status"] == "OPEN", "Independent filing and incident labels failed")
    require(by_id["458089"]["report_type"] == "INITIAL", "Motiva initial label failed")
    require({"455708", "457831", "456805"}.issubset({r["incident_id"] for r in payload["reviews"]}), "Known version conflicts were not held")


def integration(root):
    first, checks = builder.prepare(root)
    second, _ = builder.prepare(root)
    assert builder.encode(first) == builder.encode(second), "Incident data changed on repeat build"
    by_id = {r["incident_id"]: r for r in first["incidents"]}
    for review in first["reviews"]:
        r = by_id[review["incident_id"]]
        assert r["pollutants"][review["pollutant"]]["pounds"] is None
        assert r["total_pounds"] is not None and r["cause"]
    assert all(r["facility_title"] and r["location_title"] and r["county_title"] and r["area_title"] for r in first["incidents"])
    assert all(r["source_rows"]["incidents"] and r["source_entries"] is not None for r in first["incidents"])
    if first["window"] == builder.DEFAULT_WINDOW and first["source_revision"] == builder.REVIEWED_REVISION:
        known_snapshot_checks(first)
        assert len(first["reviews"]) == 4
        row = by_id["423364"]
        assert row["facility_title"] == "Brazos Amine Treater Facility" and row["county_title"] == "Winkler"
        assert row["area_title"] == "Midland area" and row["location_title"] != row["physical_location"]
        assert row["county"] == "WINKLER" and row["region"] == "REGION 07 - MIDLAND" and row["event_type"] == "AIR STARTUP"
        known = "passed"
    else:
        known = "skipped: the saved inputs are not the reviewed revision and window"
    print(json.dumps({"known_answers": known, "data_checks": checks, "repeat_data": "identical", "held_amounts": "excluded; incidents retained"}, indent=2))


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--source-root":
        integration(Path(sys.argv[2]))
    else:
        unittest.main()
