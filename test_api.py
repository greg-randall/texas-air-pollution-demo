"""api.php list endpoint against a small fixture database, served by php -S on a free local port."""
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

import build_dashboard as builder

HERE = Path(__file__).resolve().parent
VERSION = "ab12cd34" + "0" * 56
V = "ab12cd34"


def record(n, rn, name, county, iso, eligible, total, benzene=None):
    """benzene: None for no Benzene entries, "review" for a withheld amount, else the pound text."""
    pollutants = {}
    if benzene == "review":
        pollutants["Benzene"] = {"pounds": None, "status": "review", "entry_count": 1, "reasons": ["why"],
                                 "source_rows": [9], "delivered_entries": [], "repeated_points": []}
    elif benzene is not None:
        pollutants["Benzene"] = {"pounds": benzene, "status": "reviewed", "entry_count": 1, "reasons": [],
                                 "source_rows": [8], "delivered_entries": [], "repeated_points": []}
    return {"incident_id": str(n), "iso": iso, "facility_rn": rn, "county": county, "facility_name": name,
            "facility_title": name, "county_title": county.title(), "area_title": "Area " + county[0],
            "location_title": "Somewhere", "regulated_entity_name": name.upper(), "owner_name": "Owner Co",
            "total_pounds": total, "default_eligible": eligible, "chemicals_detail": "x", "source_entries": [],
            "pollutants": pollutants}


ACME, BETA = "RN100000001", "RN200000002"
INCIDENTS = [
    record(101, ACME, "Acme Plant", "BEXAR", "2024-01-01T08:00:00", True, "10.5", "2"),
    record(102, ACME, "Acme Plant", "BEXAR", "2024-01-15T23:59:00", True, "100", "review"),
    record(103, BETA, "Beta 100% Works_Co", "ZAVALA", "2024-01-10T12:00:00", True, None),
    record(104, BETA, "Beta 100% Works_Co", "ZAVALA", "2024-01-12T12:00:00", False, "50"),
    record(105, ACME, "Acme Plant", "BEXAR", "2024-01-20T06:00:00", True, "0.25", "0.5"),
]


def payload():
    return {"schema_version": 1, "consumer": "c", "window": {"start": "2024-01-01", "end": "2024-12-31"},
            "source_revision": "r", "inputs": {}, "reviews": [], "row_reference": "x", "pollutants": ["Benzene"],
            "incidents": INCIDENTS,
            "measures": [("toluene", 101, "3.5", "reviewed", 1, "[]", "[4]"),
                         ("toluene", 103, "1.25", "reviewed", 2, "[]", "[5,6]")],
            "pollutant_index": [{"key": "Benzene", "label": "Benzene", "incidents": 3, "listed": True},
                                {"key": "toluene", "label": "Toluene", "incidents": 2, "listed": False}]}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ListEndpointTests(unittest.TestCase):
    def setUp(self):
        Path(HERE / "scratch").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=HERE / "scratch")
        folder = Path(self.temp.name)
        builder.write_db(folder / "incidents.db", payload(), VERSION, {"result": "passed"})
        shutil.copyfile(HERE / "api.php", folder / "api.php")
        self.port = free_port()
        self.server = subprocess.Popen(["php", "-S", f"127.0.0.1:{self.port}", "-t", str(folder)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def tearDown(self):
        self.server.terminate()
        self.server.wait(timeout=10)
        self.temp.cleanup()

    def request(self, **params):
        """(status, headers, decoded JSON body) for api.php with these query parameters."""
        url = f"http://127.0.0.1:{self.port}/api.php?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=10) as res:
                return res.status, res.headers, json.loads(res.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, json.loads(e.read())

    def listing(self, **params):
        status, _, body = self.request(v=V, **params)
        self.assertEqual(status, 200, body)
        return body

    @staticmethod
    def ids(body):
        return [r["incident_id"] for r in body["incidents"]]

    def test_default_sort_is_largest_first(self):
        body = self.listing()
        self.assertEqual(self.ids(body), ["102", "101", "105", "103"])  # unknown total sorts as smallest
        self.assertEqual([r["weight"] for r in body["incidents"]], ["100", "10.5", "0.25", None])
        self.assertEqual((body["total"], body["base"], body["held"]), (4, 4, 0))
        self.assertIsNone(body["facility"])
        self.assertEqual(body["suggestions"], [])
        first = body["incidents"][0]
        self.assertEqual(first["facility_title"], "Acme Plant")
        self.assertIn("source_entries", first)  # the full record
        ascending = self.listing(order="asc")
        self.assertEqual(self.ids(ascending), ["103", "105", "101", "102"])  # unknown first when ascending

    def test_date_range_includes_the_whole_end_day(self):
        body = self.listing(start="2024-01-01", end="2024-01-15", sort="date", order="asc")
        self.assertEqual(self.ids(body), ["101", "103", "102"])  # 102 starts at 23:59 on the end day
        self.assertEqual(self.ids(self.listing(start="2024-01-16", end="2024-01-20", sort="date")), ["105"])

    def test_search_matches_percent_and_underscore_literally(self):
        for q in ("0%", "_", "  100% WORKS_CO "):
            body = self.listing(q=q)
            self.assertEqual(self.ids(body), ["103"], q)  # 104 matches too but is left out
            self.assertEqual(body["suggestions"], [{"rn": BETA, "name": "Beta 100% Works_Co"}], q)
        both = self.listing(q="co")
        self.assertEqual(both["suggestions"], [{"rn": ACME, "name": "Acme Plant"},
                                               {"rn": BETA, "name": "Beta 100% Works_Co"}])
        self.assertEqual(self.listing(q="co", facility=ACME)["suggestions"], [])

    def test_incident_id_search_finds_left_out_incident_only_by_exact_match(self):
        self.assertEqual(self.ids(self.listing(q="104")), ["104"])
        self.assertEqual(self.ids(self.listing(q="10")), ["102", "101", "105", "103"])  # 104 is not an exact match
        self.assertEqual(self.ids(self.listing(q="0104")), [])

    def test_left_out_shows_only_ineligible(self):
        body = self.listing(left_out="1")
        self.assertEqual(self.ids(body), ["104"])
        self.assertEqual((body["total"], body["base"]), (1, 1))
        self.assertEqual(self.ids(self.listing(left_out="1", q="103")), [])

    def test_pollutant_counts_total_base_and_held(self):
        body = self.listing(pollutant="Benzene")
        self.assertEqual(self.ids(body), ["101", "105"])
        self.assertEqual([r["weight"] for r in body["incidents"]], ["2", "0.5"])
        self.assertEqual((body["total"], body["base"], body["held"]), (2, 4, 1))
        county = self.listing(pollutant="Benzene", county="ZAVALA")
        self.assertEqual((county["total"], county["base"], county["held"]), (0, 1, 0))
        status, _, error = self.request(v=V, pollutant="benzene")
        self.assertEqual(status, 400, error)

    def test_pollutant_outside_the_five_by_label(self):
        body = self.listing(pollutant="Toluene")
        self.assertEqual(self.ids(body), ["101", "103"])
        self.assertEqual([r["weight"] for r in body["incidents"]], ["3.5", "1.25"])
        self.assertEqual(body["incidents"][1]["pollutants"],
                         {"Toluene": {"pounds": "1.25", "status": "reviewed", "entry_count": 2, "reasons": [],
                                      "source_rows": [5, 6]}})
        self.assertEqual(set(body["incidents"][0]["pollutants"]), {"Benzene", "Toluene"})
        self.assertEqual((body["total"], body["base"], body["held"]), (2, 4, 0))
        status, _, _ = self.request(v=V, pollutant="toluene")  # the key is not a label
        self.assertEqual(status, 400)

    def test_empty_range_is_total_zero(self):
        body = self.listing(start="2024-02-01", end="2024-02-29")
        self.assertEqual((body["incidents"], body["total"], body["base"], body["held"]), ([], 0, 0, 0))

    def test_wrong_version_is_409_and_missing_is_400(self):
        status, _, body = self.request(v="deadbeef")
        self.assertEqual((status, body), (409, {"error": "data updated", "reload": True}))
        self.assertEqual(self.request(v="")[0], 400)
        self.assertEqual(self.request(sort="date")[0], 400)  # a list parameter without v
        for bad in ({"start": "2024-02-30"}, {"start": "2024-03-01", "end": "2024-02-01"}, {"sort": "mass"},
                    {"order": "up"}, {"limit": "0"}, {"limit": "201"}, {"limit": "x"}, {"offset": "-1"},
                    {"left_out": "yes"}):
            self.assertEqual(self.request(v=V, **bad)[0], 400, bad)
        # The old endpoints still answer without v.
        status, _, old = self.request(start="2024-01-01", end="2024-01-31")
        self.assertEqual(status, 200)
        self.assertEqual([r["incident_id"] for r in old["incidents"]], ["101", "103", "104", "102", "105"])
        status, _, measures = self.request(pollutant="toluene")
        self.assertEqual((status, sorted(measures["measures"])), (200, ["101", "103"]))

    def test_cache_and_server_timing_headers(self):
        status, headers, _ = self.request(v=V, q="acme")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000")
        self.assertRegex(headers["Server-Timing"], r"^db;dur=\d+(\.\d+)?$")
        status, headers, _ = self.request(v="deadbeef")
        self.assertNotIn("max-age=31536000", headers.get("Cache-Control", ""))

    def test_paging_offset_and_limit(self):
        body = self.listing(sort="date", order="asc", offset="1", limit="2")
        self.assertEqual(self.ids(body), ["103", "102"])
        self.assertEqual(body["total"], 4)
        self.assertEqual(self.ids(self.listing(sort="date", offset="4")), [])
        self.assertEqual(len(self.listing(limit="200")["incidents"]), 4)

    def test_facility_holds_its_titles(self):
        body = self.listing(facility=BETA, left_out="1")
        self.assertEqual(body["facility"], {"rn": BETA, "facility_title": "Beta 100% Works_Co",
                                            "county_title": "Zavala", "area_title": "Area Z"})
        self.assertEqual(self.ids(body), ["104"])
        self.assertIsNone(self.listing(facility="RN999")["facility"])


if __name__ == "__main__":
    unittest.main()
