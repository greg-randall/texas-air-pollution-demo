"""Regression checks; no network, browser or model calls."""
import copy
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import build_dashboard as builder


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


def integration(root):
    first, checks = builder.prepare(root)
    second, _ = builder.prepare(root)
    assert builder.encode(first) == builder.encode(second), "Incident data changed on repeat build"
    by_id = {r["incident_id"]: r for r in first["incidents"]}
    assert len(first["reviews"]) == 4
    for review in first["reviews"]:
        r = by_id[review["incident_id"]]
        assert r["pollutants"][review["pollutant"]]["pounds"] is None
        assert r["total_pounds"] is not None and r["cause"]
    row = by_id["423364"]
    assert row["county"] == "WINKLER" and row["region"] == "REGION 07 - MIDLAND"
    assert row["event_type"] == "AIR STARTUP"
    assert row["source_entries"] and all(r["source_rows"]["export"] for r in first["incidents"])
    print(json.dumps({"data_checks": checks, "repeat_data": "identical", "held_amounts": "excluded; incidents retained"}, indent=2))


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--source-root":
        integration(Path(sys.argv[2]))
    else:
        unittest.main()
