"""Location filter tests. Run: /usr/bin/python3 -m unittest test_locations"""

import os
import unittest

# job_scraper reads these at import time; nothing here uses them.
for _var in ("SERPAPI_API_KEY", "GOOGLE_SHEET_ID"):
    os.environ.setdefault(_var, "unused")

from job_scraper import (  # noqa: E402
    _join_locations, _jsonld_locations, _labelled_remote, _remote_column, _with_jsonld, check_location,
)

IN_CALIFORNIA = [
    "San Francisco", "San Francisco, CA", "Oakland", "Palo Alto", "Remote - SF Bay Area", "San Jose", "Fresno, CA",
    "California", "California - San Francisco", "US, CA, Santa Clara", "USA - Sunnyvale, CA", "Ontario, CA", "Dublin, CA",
    "Hybrid (San Francisco, California, US)", "SEA, SF", "Remote - CA", "Smalltown, CA",
    "New York, NY; San Francisco, CA", "San Francisco, London, Dublin", "London, UK | Oakland, CA", "San Francisco, CA, Toronto, ON",
    "San Francisco, CA; Toronto, Canada", "San Francisco, New York", "Seattle, San Francisco, New York, Chicago",
    "SEA, SF, NY, Toronto", "South San Francisco, New York City", "Pasadena, CA",
    "Santa Barbara", "Santa Barbara, CA", "Santa Clara, CA; Madrid, Spain", "San Jose, California, Mexico",
]
US_REMOTE = [
    "Remote", "US - Remote", "Remote (US)", "Remote (United States)", "US-Remote", "Remote, AMER", "Remote - TX",
    "Remote (New Mexico, US)", "Indiana - Remote", "Florida - Remote", "New York or Remote", "Chicago, Remote",
    "Toronto, ON or Remote US", "New York, NY; Remote (US)",
]
UNKNOWN = ["", "Hybrid", "In-Office", "N/A", "United States", "North America", "Birmingham", "Remote/Hybrid", "US / Canada"]
OTHER_US_ONSITE = [
    "New York, NY", "Austin TX", "Santa Fe, New Mexico", "Indianapolis, Indiana", "Atlanta, Georgia", "Georgia", "Washington D.C.",
    "Paris, TX", "Dublin, Ohio", "Vancouver, WA", "Pasadena, TX", "USA.VA.Reston; USA, CO, Boulder", "New York (Hybrid)",
    "New York (Hybrid/Remote)", "New York, NY; London, UK", "New York, NY; Remote (Canada)", "Tysons",
]
OUTSIDE_US = [
    "Montreal, Quebec", "Seoul, South Korea", "Nairobi", "Vilnius", "Sydney, NSW", "Montréal, Canada", "São Paulo",
    "Gdynia, PL", "Zürich, CH", "Remote - Canada", "Remote (Netherlands)", "Europe (remote)", "United Kingdom - Remote",
    "Remote, LATAM", "Remote, EMEA", "Dublin or Germany (Berlin or Remote)", "Mexico City", "San Jose, Costa Rica",
    # Country and province codes that look like US states
    "Toronto, CA", "Montreal, Quebec, CA", "Hybrid (Toronto, ON, CA)", "Kanata, Ontario, CA", "Ontario, CAN", "CA - Toronto",
    "CA - Remote; CA - Toronto", "Bangalore, IN", "IN - Bangalore", "DE - Berlin", "IL - Tel Aviv", "Bogota, CO",
    "Perth, WA", "Perth, WA, Australia", "Chennai, TN, India", "Milan, MI, Italy", "Tbilisi, Georgia",
    # Spanish city names that are also in California
    "SANTA BARBARA 1-PLANTA SEGUNDA, Espanha", "Santa Cruz, Bolivia", "San Jose, CR", "Santa Clara, Cuba",
]


def _place(city=None, region=None, country=None):
    return {"address": {"addressLocality": city, "addressRegion": region, "addressCountry": country}}


class LocationTests(unittest.TestCase):
    def check(self, cases, keep, reason, remote=False):
        for loc in cases:
            with self.subTest(loc):
                got = check_location([loc], remote)
                self.assertEqual(got[0], keep, got)
                self.assertTrue(got[1].startswith(reason), got)

    def test_kept(self):
        self.check(IN_CALIFORNIA, True, "in California")
        self.check(US_REMOTE, True, "remote")
        self.check(UNKNOWN, True, "unknown")

    def test_dropped(self):
        self.check(OTHER_US_ONSITE, False, "not remote")
        self.check(OUTSIDE_US, False, "outside the US")

    def test_posting_labelled_remote(self):
        self.check(["New York, NY", "Atlanta, Georgia", "New York, NY; London, UK"], True, "remote in the US", remote=True)
        self.check(["", "United States"], True, "remote", remote=True)
        self.check(["United Kingdom", "Japan", "Toronto, ON"], False, "outside the US", remote=True)

    def test_remote_label(self):
        for label in ("Hybrid", "On-site", "OnSite", "Office - Flexible", "Office Tech-Flexible", "Flex", "Hybrid Remote"):
            self.assertIs(_labelled_remote(label, "Data Lead (Remote)"), False, label)
        for label in ("Remote", "Remote Home-Based", "Fully Remote"):
            self.assertIs(_labelled_remote(label, "Data Lead"), True, label)
        for title in ("Data Lead (Remote)", "Data Lead - Remote", "Data Lead, Remote US"):
            self.assertIs(_labelled_remote("", title), True, title)
        for title in ("Data Lead", "Remote Sensing Lead"):
            self.assertIsNone(_labelled_remote("", title), title)

    def test_remote_column(self):
        self.assertEqual(_remote_column(None, ["Remote - TX"]), "Yes")
        self.assertEqual(_remote_column(None, ["New York (Hybrid)"]), "No")
        self.assertEqual(_remote_column(False, ["New York"]), "No")

    def test_jsonld(self):
        def check(expected, *places):
            got = check_location(_jsonld_locations({"jobLocation": list(places)}), False)
            self.assertEqual(got[0], expected, got)

        check(False, _place("Smalltown", None, "IN"))
        check(False, _place("Smalltown", None, {"@type": "Country", "name": "CA"}))
        check(False, _place("Albany", "NY", "US"))
        check(True, _place("London", None, "GB"), _place("San Francisco", "CA", "US"))

    def test_jsonld_settles_unclear_listing(self):
        canada, us = {"jobLocation": _place(country="Canada")}, {"jobLocation": _place(country="United States")}
        self.assertFalse(check_location(_with_jsonld(["CA - Remote"], canada), True)[0])
        self.assertTrue(check_location(_with_jsonld(["CA - Remote"], us), True)[0])
        self.assertFalse(check_location(_with_jsonld(["HQ"], canada), False)[0])

    def test_sheet_text_lists_california_first(self):
        self.assertEqual(_join_locations(["London", "New York", "Oakland", "London"]), "Oakland; New York; London")


if __name__ == "__main__":
    unittest.main()
