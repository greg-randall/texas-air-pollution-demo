"""Display-text helpers: the same rules the page used to apply in JavaScript."""
import unittest

from display_text import area_name, county_name, proper_case


class ProperCaseTests(unittest.TestCase):
    def test_directions_highways_and_minor_words(self):
        self.assertEqual(proper_case("FROM PYOTE, TRAVEL 9.4 MI N ON TX-115 N, TURN L HEADING W"),
                         "From Pyote, Travel 9.4 mi N on TX-115 N, Turn L Heading W")

    def test_mixed_case_is_unchanged(self):
        self.assertEqual(proper_case("Magnolia and 25th Street; Groves, Tx."), "Magnolia and 25th Street; Groves, Tx.")

    def test_no_letters_is_unchanged(self):
        self.assertEqual(proper_case("1234 / 56"), "1234 / 56")

    def test_mc_prefix_ordinals_and_plural_marker(self):
        self.assertEqual(proper_case("12 MI S OF MCCAMEY"), "12 mi S of McCamey")
        self.assertEqual(proper_case("42ND & SLATER WEST ODESSA"), "42nd & Slater West Odessa")
        self.assertEqual(proper_case("REEVES COUNTY PIPELINE SEGMENT(S)"), "Reeves County Pipeline Segment(s)")

    def test_acronyms_in_facility_names_stay_capitalised(self):
        self.assertEqual(proper_case("FREEPORT LNG LIQUEFACTION PLANT"), "Freeport LNG Liquefaction Plant")
        self.assertEqual(proper_case("HULL LPG TERMINAL"), "Hull LPG Terminal")
        self.assertEqual(proper_case("MONT BELVIEU NGL FRACTIONATION AND STORAGE COMPLEX"),
                         "Mont Belvieu NGL Fractionation and Storage Complex")
        self.assertEqual(proper_case("SASOL CHEMICALS USA GREENS BAYOU PLANT"), "Sasol Chemicals USA Greens Bayou Plant")
        self.assertEqual(proper_case("BP AMERICA SLAUGHTER ESTATE UNIT BATTERY"), "BP America Slaughter Estate Unit Battery")
        self.assertEqual(proper_case("DCP MIDSTREAM SHERHAN PLANT"), "DCP Midstream Sherhan Plant")
        self.assertEqual(proper_case("LOST CREEK WWTP"), "Lost Creek WWTP")
        self.assertEqual(proper_case("XTO ENERGY TANK BATTERY 198"), "XTO Energy Tank Battery 198")


class CountyAndAreaTests(unittest.TestCase):
    def test_county_name(self):
        self.assertEqual(county_name("DEWITT"), "DeWitt")
        self.assertEqual(county_name("MCLENNAN"), "McLennan")
        self.assertEqual(county_name("VAN ZANDT"), "Van Zandt")

    def test_area_name(self):
        self.assertEqual(area_name("REGION 07 - MIDLAND"), "Midland area")
        self.assertEqual(area_name("REGION 04 - DFW"), "DFW area")


if __name__ == "__main__":
    unittest.main()
