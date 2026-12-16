"""api.php list endpoint against a small fixture database, served by php -S on a free local port."""
import csv
import io
import json
from pathlib import Path
import shutil
import socket
import sqlite3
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
V = builder.short_version(VERSION, builder.sha(HERE / "api.php"))  # the page's v: the data version and api.php together


def record(n, rn, name, county, iso, eligible, total, benzene=None, **extra):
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
            "pollutants": pollutants, **extra}


ACME, BETA = "RN100000001", "RN200000002"
INCIDENTS = [
    record(101, ACME, "Acme Plant", "BEXAR", "2024-01-01T08:00:00", True, "10.5", "2"),
    record(102, ACME, "Acme Plant", "BEXAR", "2024-01-15T23:59:00", True, "100", "review"),
    record(103, BETA, "Beta 100% Works_Co", "ZAVALA", "2024-01-10T12:00:00", True, None),
    record(104, BETA, "Beta 100% Works_Co", "ZAVALA", "2024-01-12T12:00:00", False, "50"),
    record(105, ACME, "Acme Plant", "BEXAR", "2024-01-20T06:00:00", True, "0.25", "0.5",
           cause="An explosion at tank 7 led to a fatality."),
    # Outside the window the other tests use; its text cells begin like spreadsheet formulas.
    record(106, "RN300000003", "=SUM(A1)", "KARNES", "2023-06-05T10:00:00", True, "1.50", None, owner_name="-cmd",
           cause="+cause", region="-12", event_type="@x", event_start="\tTab", event_end='say "hi"',
           source_rows={"incidents": 7, "master": [3, 4]}, filing_warnings=["a", "b"]),
    # One facility with a known and an unknown total, in the 2023 window.
    record(107, "RN400000004", "Mixed Works", "KARNES", "2023-07-01T10:00:00", True, "0.5"),
    record(108, "RN400000004", "Mixed Works", "KARNES", "2023-07-02T10:00:00", True, None),
    # One facility whose only amounts are a total filed above zero that rounds to 0.00 and a total filed as zero.
    record(109, "RN500000005", "Tiny Works", "KARNES", "2023-08-01T10:00:00", True, "<0.01", total_under_hundredth=True),
    record(110, "RN500000005", "Tiny Works", "KARNES", "2023-08-02T10:00:00", True, "0.0"),
]


def payload():
    return {"window": {"start": "2024-01-01", "end": "2024-12-31"},
            "source_revision": "r", "inputs": {}, "reviews": [], "row_reference": "x", "pollutants": ["Benzene"],
            "incidents": INCIDENTS,
            "measures": [("toluene", 101, "3.5", "reviewed", 1, "[]", "[4]"),
                         ("toluene", 103, "1.25", "reviewed", 2, "[]", "[5,6]"),
                         # Xylene: 105 filed above zero but under 0.005 lb, 101 filed as zero.
                         ("xylene", 101, "0", "reviewed", 1, "[]", "[10]"),
                         ("xylene", 103, "0.02", "reviewed", 1, "[]", "[11]"),
                         ("xylene", 105, "<0.01", "reviewed", 1, "[]", "[12]")],
            "pollutant_index": [{"key": "Benzene", "label": "Benzene", "incidents": 3, "listed": True},
                                {"key": "toluene", "label": "Toluene", "incidents": 2, "listed": False},
                                {"key": "xylene", "label": "Xylene", "incidents": 3, "listed": False},
                                {"key": "carbon monoxide", "label": "Carbon monoxide", "incidents": 0, "listed": False}]}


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

    def test_search_finds_words_in_the_explanation(self):
        # The start of a word matches, any case, every word needed, in any order.
        for q in ("explosion", "FATAL", "tank explos", "fatality, explosion."):
            body = self.listing(q=q)
            self.assertEqual((self.ids(body), body["total"]), (["105"], 1), q)
            self.assertEqual(body["suggestions"], [], q)  # suggestions are for facility and operator names only
        for q in ("plosion", "explosion wombat", "explosion%", "\"explosion\" OR"):
            self.assertEqual(self.ids(self.listing(q=q)), [], q)
        # A name match still suggests its facility, and the facilities view and the CSV search the same way.
        self.assertEqual([x["rn"] for x in self.listing(q="acme")["suggestions"]], [ACME])
        self.assertEqual([x["rn"] for x in self.facilities(q="explosion")["facilities"]], [ACME])
        url = f"http://127.0.0.1:{self.port}/api.php?" + urllib.parse.urlencode({"v": V, "format": "csv", "q": "fatality"})
        with urllib.request.urlopen(url, timeout=10) as res:
            self.assertEqual(res.read().decode("utf-8-sig").count("tank 7"), 1)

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
        county = self.listing(pollutant="Benzene", county="Zavala")
        self.assertEqual((county["total"], county["base"], county["held"]), (0, 1, 0))
        status, _, error = self.request(v=V, pollutant="benzene")
        self.assertEqual(status, 400, error)

    def test_pollutant_outside_the_five_by_label(self):
        body = self.listing(pollutant="Toluene")
        self.assertEqual(self.ids(body), ["101", "103"])
        self.assertEqual([r["weight"] for r in body["incidents"]], ["3.5", "1.25"])
        self.assertEqual(body["incidents"][1]["pollutants"],
                         {"Toluene": {"pounds": "1.25", "under_hundredth": False, "status": "reviewed", "entry_count": 2,
                                      "reasons": [],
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
        # The old endpoints are gone: a request with no recognised parameter, or only a retired one, is a 400 that loads no data.
        for retired in ({}, {"id": "101"}, {"meta": "1"}, {"pollutants": "1"}, {"junk": "x"}):
            status, headers, body = self.request(**retired)
            self.assertEqual((status, list(body)), (400, ["error"]), retired)
            self.assertEqual(headers["Cache-Control"], "no-store", retired)
        # A start/end range or a pollutant without v is the old list (or a typo): also 400, not data.
        self.assertEqual(self.request(start="2024-01-01", end="2024-01-31")[0], 400)
        self.assertEqual(self.request(pollutant="toluene")[0], 400)

    def test_county_matches_its_title_in_any_letter_case(self):
        self.assertEqual(self.listing(county="Zavala")["total"], 1)
        self.assertEqual(self.listing(county="Zavala")["base"], 1)
        same = self.listing(county="Zavala")
        for casing in ("zavala", "zAvAlA", "ZAVALA"):
            self.assertEqual(self.listing(county=casing), same, casing)
            self.assertEqual(self.facilities(county=casing)["total"], 1, casing)
            _, _, _, rows = self.download(county=casing)
            self.assertEqual([r[6] for r in rows[1:]], ["103"], casing)
            self.assertIn('"county":"Zavala"', rows[1][18], casing)  # the canonical title, whatever was sent
        for refused in ("Záv", "Zavala1", "Zav ala", "Nowhere"):
            self.assertEqual(self.request(v=V, county=refused)[0], 400, refused)
            self.assertEqual(self.request(v=V, county=refused, view="facilities")[0], 400, refused)
            self.assertEqual(self.request(v=V, county=refused, format="csv")[0], 400, refused)
        self.assertEqual(self.listing(county="Bexar", pollutant="Benzene")["base"], 3)
        self.assertEqual(self.facilities(county="Zavala")["total"], 1)
        self.assertEqual(self.request(v=V, county="Nowhere")[0], 400)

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
        self.assertIsNone(self.listing(facility="RN999999999")["facility"])

    def facilities(self, **params):
        status, _, body = self.request(v=V, view="facilities", **params)
        self.assertEqual(status, 200, body)
        return body

    @staticmethod
    def names(body):
        return [f["name"] for f in body["facilities"]]

    def test_facilities_group_exact_sums_and_unknowns(self):
        body = self.facilities()
        self.assertEqual(body, {"facilities": [
            {"rn": ACME, "name": "Acme Plant", "counties": ["Bexar"], "incidents": 3, "pounds": "110.75", "unknown": 0},
            {"rn": BETA, "name": "Beta 100% Works_Co", "counties": ["Zavala"], "incidents": 1, "pounds": None,
             "unknown": 1}], "total": 2, "held": 0})  # 104 is left out; 103's unknown amount is not summed
        body = self.facilities(pollutant="Benzene")
        self.assertEqual(body["facilities"], [{"rn": ACME, "name": "Acme Plant", "counties": ["Bexar"], "incidents": 2,
                                               "pounds": "2.5", "unknown": 0}])  # "2" + "0.5"; 102 is withheld
        self.assertEqual((body["total"], body["held"]), (1, 1))
        body = self.facilities(pollutant="Toluene", q="works")
        self.assertEqual([(f["name"], f["pounds"]) for f in body["facilities"]], [("Beta 100% Works_Co", "1.25")])
        self.assertEqual(self.facilities(left_out="1")["facilities"][0]["incidents"], 1)
        self.assertEqual(self.facilities(county="Zavala", pollutant="Benzene"),
                         {"facilities": [], "total": 0, "held": 0})
        window = self.facilities(start="2023-01-01", end="2023-12-31")
        self.assertEqual(window["facilities"][0]["pounds"], "1.5")  # an all-pollutant sum shows only the decimals it needs

    def test_facilities_sort_by_count_and_pounds(self):
        self.assertEqual(self.names(self.facilities(sort="count")), ["Acme Plant", "Beta 100% Works_Co"])
        self.assertEqual(self.names(self.facilities(sort="count", order="asc")), ["Beta 100% Works_Co", "Acme Plant"])
        # Unknown pounds sort last in either direction.
        self.assertEqual(self.names(self.facilities(order="asc")), ["Acme Plant", "Beta 100% Works_Co"])
        self.assertEqual(self.names(self.facilities(order="desc")), ["Acme Plant", "Beta 100% Works_Co"])
        # Toluene: one incident each, so the count ties and the pounds decide.
        self.assertEqual(self.names(self.facilities(pollutant="Toluene", sort="count")), ["Acme Plant", "Beta 100% Works_Co"])
        self.assertEqual(self.names(self.facilities(pollutant="Toluene", sort="count", order="asc")),
                         ["Beta 100% Works_Co", "Acme Plant"])
        self.assertEqual(self.names(self.facilities(pollutant="Toluene", order="asc")), ["Beta 100% Works_Co", "Acme Plant"])
        page = self.facilities(offset="1", limit="1")
        self.assertEqual((self.names(page), page["total"]), (["Beta 100% Works_Co"], 2))
        for bad in ({"sort": "date"}, {"order": "up"}, {"limit": "0"}, {"limit": "10001"}, {"offset": "x"}):
            self.assertEqual(self.request(v=V, view="facilities", **bad)[0], 400, bad)
        self.assertEqual(self.request(v="deadbeef", view="facilities")[0], 409)
        self.assertEqual(self.request(view="facilities")[0], 400)
        status, headers, _ = self.request(v=V, view="facilities")
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000")
        self.assertRegex(headers["Server-Timing"], r"^db;dur=\d+(\.\d+)?$")

    def download(self, **params):
        """(status, headers, text, parsed rows) for a CSV request; the text keeps its byte-order mark."""
        url = f"http://127.0.0.1:{self.port}/api.php?" + urllib.parse.urlencode({"v": V, "format": "csv", **params})
        try:
            with urllib.request.urlopen(url, timeout=10) as res:
                status, headers, raw = res.status, res.headers, res.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read().decode(), []
        text = raw.decode("utf-8")
        return status, headers, text, list(csv.reader(io.StringIO(text.lstrip("\ufeff"), newline="")))

    def test_csv_has_bom_header_and_all_rows(self):
        status, headers, text, rows = self.download()
        self.assertEqual(status, 200)
        self.assertTrue(text.startswith("\ufeff\"selected_estimated_lb\",\"facility_rn\""))
        self.assertEqual(headers["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000")
        self.assertEqual(rows[0], ["selected_estimated_lb", "facility_rn", "regulated_entity_name", "owner_name", "region",
                                   "county", "incident_id", "event_start", "event_end", "event_type", "report_type",
                                   "incident_status", "cause", "total_pounds", "tceq_url", "selected_pollutant", "window_start",
                                   "window_end", "active_filters", "source_revision", "data_version",
                                   "incident_file_source_record", "master_source_records", "pollutant_source_records",
                                   "filing_warnings"])
        self.assertEqual([r[6] for r in rows[1:]], ["102", "101", "105", "103"])  # the list's order, nothing paged away
        self.assertEqual([r[0] for r in rows[1:]], ["100", "10.5", "0.25", ""])
        self.assertEqual(rows[1][15:21], ["All pollutants", "2024-01-01", "2024-12-31",
                                          '{"county":"","facility_rn":"","left_out":false,"pollutant":"","order":"mass",'
                                          '"search":"","view":"incidents"}', "r", VERSION])
        self.assertTrue(all(len(r) == len(rows[0]) for r in rows))
        _, _, _, small = self.download(limit="1", offset="2", sort="date", order="asc", pollutant="Benzene", county="Bexar",
                                       start="2024-01-01", end="2024-01-31", q=" Acme ")
        self.assertEqual([r[6] for r in small[1:]], ["101", "105"])  # paging parameters are ignored; amounts only
        self.assertEqual(small[1][15:19], ["Benzene", "2024-01-01", "2024-01-31",
                                           '{"county":"Bexar","facility_rn":"","left_out":false,"pollutant":"Benzene",'
                                           '"order":"date_asc","search":" Acme ","view":"incidents"}'])
        self.assertEqual([r[0] for r in small[1:]], ["2", "0.5"])
        self.assertEqual(small[1][23], "8")  # the pollutant's source row
        status, _, text, rows = self.download(view="facilities", sort="count")
        self.assertEqual([r[:9] for r in rows], [
            ["facility_rn", "facility_name", "counties", "distinct_incident_count", "selected_estimated_lb",
             "all_pollutant_pounds", "contributing_incident_ids", "unknown_amounts_omitted", "review_amounts_omitted"],
            [ACME, "Acme Plant", "BEXAR", "3", "110.75", "110.75", "101;102;105", "0", "0"],
            [BETA, "Beta 100% Works_Co", "ZAVALA", "1", "", "", "103", "1", "0"]])
        self.assertIn('"order":"count"', rows[1][12])
        _, _, _, held = self.download(view="facilities", pollutant="Benzene")
        self.assertEqual(held[1][:9], [ACME, "Acme Plant", "BEXAR", "2", "2.5", "10.75", "101;105", "0", "1"])
        self.assertEqual(self.download(view="facilities", sort="date")[0], 400)
        self.assertEqual(self.download(sort="count")[0], 400)

    def test_csv_prefixes_formula_cells(self):
        _, _, text, rows = self.download(start="2023-01-01", end="2023-12-31")
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual((row["regulated_entity_name"], row["owner_name"], row["cause"], row["event_type"]),
                         ("'=SUM(A1)", "'-cmd", "'+cause", "'@x"))
        self.assertEqual((row["event_start"], row["event_end"], row["region"]), ("'\tTab", 'say "hi"', "-12"))
        self.assertIn('"say ""hi"""', text)
        self.assertEqual((row["incident_file_source_record"], row["master_source_records"], row["filing_warnings"]),
                         ("7", "3;4", "a; b"))
        self.assertEqual(row["selected_estimated_lb"], "1.50")

    def test_csv_filename_names_facility_view_and_pollutant(self):
        def name(**params):
            status, headers, _, _ = self.download(**params)
            self.assertEqual(status, 200)
            return headers["Content-Disposition"]
        self.assertEqual(name(), 'attachment; filename="Texas-statewide-incidents-all-pollutants.csv"')
        self.assertEqual(name(facility=ACME, pollutant="Benzene"),
                         f'attachment; filename="Texas-{ACME}-incidents-Benzene.csv"')
        self.assertEqual(name(view="facilities", pollutant="Carbon monoxide"),
                         'attachment; filename="Texas-statewide-facilities-Carbon-monoxide.csv"')
        self.assertEqual(self.download(v="deadbeef")[0], 409)
        self.assertEqual(self.download(v="")[0], 400)

    def test_mixed_known_and_unknown_totals_keep_their_decimals(self):
        body = self.facilities(start="2023-01-01", end="2023-12-31", facility="RN400000004")
        self.assertEqual(body["facilities"][0]["pounds"], "0.5")
        self.assertEqual((body["facilities"][0]["incidents"], body["facilities"][0]["unknown"]), (2, 1))
        _, _, _, rows = self.download(view="facilities", start="2023-01-01", end="2023-12-31", facility="RN400000004")
        self.assertEqual(rows[1][4:6], ["0.5", "0.5"])

    def test_amounts_under_a_hundredth_show_as_less_than_and_sort_as_zero(self):
        body = self.listing(pollutant="Xylene")
        # The flagged 105 ties with 101's exact zero, so the larger ID comes first, as for any equal amounts.
        self.assertEqual(self.ids(body), ["103", "105", "101"])
        self.assertEqual([r["weight"] for r in body["incidents"]], ["0.02", "<0.01", "0"])
        self.assertEqual(body["incidents"][1]["pollutants"]["Xylene"]["under_hundredth"], True)
        self.assertEqual(body["incidents"][2]["pollutants"]["Xylene"]["under_hundredth"], False)
        self.assertEqual(self.ids(self.listing(pollutant="Xylene", order="asc")), ["101", "105", "103"])
        # A facility's sum that is zero only because of such amounts says so; Acme's is 0 + "<0.01".
        facilities = self.facilities(pollutant="Xylene")
        self.assertEqual([(f["name"], f["pounds"]) for f in facilities["facilities"]],
                         [("Beta 100% Works_Co", "0.02"), ("Acme Plant", "<0.01")])
        tiny = self.facilities(start="2023-01-01", end="2023-12-31", facility="RN500000005")
        self.assertEqual(tiny["facilities"][0]["pounds"], "<0.01")
        self.assertEqual(self.facilities(start="2023-08-02", end="2023-08-02")["facilities"][0]["pounds"], "0.0")
        incidents = self.listing(start="2023-08-01", end="2023-08-31")
        self.assertEqual([(r["incident_id"], r["weight"]) for r in incidents["incidents"]], [("110", "0.0"), ("109", "<0.01")])
        # The CSV cells are "<0.01" as is: "<" is not a formula character, so no quote is added.
        _, _, text, rows = self.download(view="facilities", pollutant="Xylene")
        self.assertEqual([r[4] for r in rows[1:]], ["0.02", "<0.01"])
        self.assertIn('"<0.01"', text)
        _, _, _, rows = self.download(view="facilities", start="2023-01-01", end="2023-12-31", facility="RN500000005")
        self.assertEqual(rows[1][4:6], ["<0.01", "<0.01"])
        _, _, _, rows = self.download(start="2023-08-01", end="2023-08-31")
        row = dict(zip(rows[0], rows[2]))
        self.assertEqual((row["incident_id"], row["selected_estimated_lb"], row["total_pounds"]), ("109", "<0.01", "<0.01"))
        _, _, _, rows = self.download(pollutant="Xylene")
        self.assertEqual([r[0] for r in rows[1:]], ["0.02", "<0.01", "0"])

    def test_first_page_matches_api_response(self):
        # A window whose opening three years start inside the data (2023-06-21: 106 is before it, 107 and 108 after),
        # and the fixture's own window, where three years back is before the data and the opening view starts with it.
        for window, start in (({"start": "2003-02-01", "end": "2026-06-20"}, "2023-06-21"),
                              (payload()["window"], "2024-01-01")):
            first = builder.first_page(payload(), window)
            api = self.listing(start=start, end=window["end"], sort="pounds", order="desc", limit="30")
            self.assertEqual(first, api, window)
        self.assertEqual(self.ids(first), ["102", "101", "105", "103"])

    def test_v_changes_when_api_php_changes(self):
        self.assertEqual(self.request(v=V)[0], 200)
        served = Path(self.temp.name) / "api.php"
        served.write_text(served.read_text(encoding="utf-8") + "// a later edit\n", encoding="utf-8")
        new = builder.short_version(VERSION, builder.sha(served))
        self.assertNotEqual(new, V)
        status, headers, body = self.request(v=V)
        self.assertEqual((status, body), (409, {"error": "data updated", "reload": True}))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.request(v=new)[0], 200)

    def test_unknown_parameters_are_400(self):
        for extra in ({}, {"view": "facilities"}, {"format": "csv"}):
            for unknown in ({"id": "101"}, {"meta": "1"}, {"Sort": "date"}, {"x.y": "1"}):
                status, headers, body = self.request(v=V, **extra, **unknown)
                self.assertEqual((status, list(body)), (400, ["error"]), (extra, unknown))
                self.assertEqual(headers["Cache-Control"], "no-store", (extra, unknown))

    def test_trailing_newline_in_paging_is_400(self):
        for extra in ({}, {"view": "facilities"}, {"format": "csv"}):
            for bad in ({"limit": "30\n"}, {"offset": "1\n"}):
                self.assertEqual(self.request(v=V, **extra, **bad)[0], 400, (extra, bad))

    def test_dates_outside_1900_to_2999_are_400(self):
        for extra in ({}, {"view": "facilities"}, {"format": "csv"}):
            for bad in ({"end": "9999-12-31"}, {"end": "3000-01-01"}, {"start": "1899-12-31"}, {"start": "0001-01-01"}):
                self.assertEqual(self.request(v=V, **extra, **bad)[0], 400, (extra, bad))
        self.assertEqual(self.listing(start="1900-01-01", end="2999-12-31")["total"], 9)

    def test_unreadable_database_is_503_without_details(self):
        db = Path(self.temp.name) / "incidents.db"
        broken = {"no meta table": "DROP TABLE meta", "no data_version": "DELETE FROM meta WHERE key = 'data_version'",
                  "no window": "DELETE FROM meta WHERE key = 'window'"}
        original = db.read_bytes()
        for name, sql in broken.items():
            db.write_bytes(original)
            with sqlite3.connect(db) as con:
                con.execute(sql)
            con.close()
            status, headers, body = self.request(v=V)
            self.assertEqual(status, 503, (name, body))
            self.assertEqual(headers["Cache-Control"], "no-store", name)
            self.assertNotRegex(body["error"], r"/|SELECT|meta|sqlite", name)
        db.write_bytes(b"not a database" * 100)
        status, _, body = self.request(v=V)
        self.assertEqual(status, 503, body)
        self.assertNotRegex(body["error"], r"/|SELECT|meta|sqlite")

    def test_bad_input_is_400(self):
        for extra in ({"limit": "abc"}, {"offset": "-1"}, {"limit": "0"}, {"limit": "10001"}):
            self.assertEqual(self.download(**extra)[0], 400, extra)
        self.assertEqual(self.download(limit="5", offset="2")[0], 200)
        for bad in ({"q": "\xff"}, {"county": "Nowhere"}, {"county": "Harris1"}, {"county": "BEX%AR"}, {"facility": "bad"},
                    {"facility": "RN12345678"}, {"facility": "RN1234567890"}):
            url = "http://127.0.0.1:%d/api.php?v=%s&%s" % (self.port, V, urllib.parse.urlencode(bad, encoding="latin-1"))
            for extra in ("", "&view=facilities", "&format=csv"):
                with self.assertRaises(urllib.error.HTTPError, msg=(bad, extra)) as caught:
                    urllib.request.urlopen(url + extra, timeout=10)
                self.assertEqual(caught.exception.code, 400, (bad, extra))
                caught.exception.close()
        self.assertEqual(self.listing(county="Bexar")["total"], 3)
        self.assertEqual(self.listing(facility="RN999999999"), {"incidents": [], "total": 0, "base": 0, "held": 0,
                                                                "facility": None, "suggestions": []})
        self.assertEqual(self.facilities(facility="RN999999999"), {"facilities": [], "total": 0, "held": 0})


if __name__ == "__main__":
    unittest.main()
