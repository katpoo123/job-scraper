"""Location filter tests. Run: /usr/bin/python3 -m unittest test_locations"""

import os
import unittest

# job_scraper reads these at import time; nothing here uses them.
for _var in ("BRAVE_API_KEY", "SERPAPI_API_KEY", "GOOGLE_SHEET_ID"):
    os.environ.setdefault(_var, "unused")

from job_scraper import _join_locations, _jsonld_locations, is_us_location  # noqa: E402

KEEP = [
    "", "Remote", "US - Remote", "Remote (US)", "USA", "U.S.", "North America", "Remote, AMER", "Hybrid", "N/A",
    "San Francisco", "San Francisco, CA", "Austin TX", "Remote - CA", "CA-Remote", "Oakland, California",
    "Santa Fe, New Mexico", "New Mexico", "Indianapolis, Indiana", "Indiana", "Boise", "Birmingham",
    "Atlanta, Georgia", "Georgia", "Wilmington, DE", "Gary, IN", "Washington D.C.", "New England", "San Juan, Puerto Rico",
    # US towns that share a foreign name
    "Paris, TX", "Dublin, Ohio", "Dublin, CA", "Melbourne, FL", "Vancouver, WA", "Athens, GA", "Vienna, VA",
    "Lebanon, NH", "Mexico, MO", "Ontario, CA", "New London, CT", "Moscow, ID", "Panama City, FL",
    # More than one location
    "London, UK; New York, NY", "Toronto, ON or Remote US", "San Francisco, London, Dublin", "US / Canada",
    "San Francisco, CA, Toronto, ON", "Boise, ID, London, UK", "Berlin & Boston", "North America; Europe",
    "Remote, ET", "Remote - PT", "Remote, NA", "Remote, Cali",
]
DROP = [
    "Montreal, Quebec", "Seoul, South Korea", "Nairobi", "Vilnius", "Sydney, NSW",
    "Montréal, Canada", "São Paulo", "Kraków, PL", "Zürich, CH", "Gdynia, PL", "Remote - Canada", "Remote (Netherlands)",
    "Remote, EMEA", "korea", "Mexico", "Mexico City", "India", "Dublin/London", "Dublin or Germany (Berlin or Remote)",
    # Country and province codes that look like US states
    "Toronto, CA", "Montreal, Quebec, CA", "Hybrid (Toronto, ON, CA)", "Kanata, Ontario, CA", "Ontario, CAN",
    "Bangalore, IN", "IN - Bangalore", "DE - Berlin", "CA-Toronto", "IL - Tel Aviv", "Berlin, DE", "Bogota, CO",
    "Perth, WA", "Perth, WA, Australia", "Chennai, TN, India", "Milan, MI, Italy", "Tbilisi, Georgia",
]


def _place(city=None, region=None, country=None):
    return {"address": {"addressLocality": city, "addressRegion": region, "addressCountry": country}}


class LocationTests(unittest.TestCase):
    def test_kept(self):
        for loc in KEEP:
            with self.subTest(loc):
                self.assertTrue(is_us_location(loc))

    def test_dropped(self):
        for loc in DROP:
            with self.subTest(loc):
                self.assertFalse(is_us_location(loc))

    def check_jsonld(self, expected, **jsonld):
        text = _join_locations(_jsonld_locations(jsonld))
        self.assertEqual(is_us_location(text), expected, text)
        return text

    def test_jsonld_country_beats_ambiguous_text(self):
        self.check_jsonld(False, jobLocation=_place("Smalltown", None, "IN"))
        self.check_jsonld(False, jobLocation=_place("Smalltown", None, {"@type": "Country", "name": "CA"}))
        self.check_jsonld(True, jobLocation=_place("London", None, "US"))

    def test_jsonld_reads_every_location(self):
        text = self.check_jsonld(True, jobLocation=[_place("London", None, "GB"), _place("New York", "NY", "US")])
        self.assertEqual(text, "New York, NY, US; London, United Kingdom")

    def test_jsonld_remote_eligibility(self):
        office = _place("London", None, "United Kingdom")
        us, pl = {"name": "United States"}, {"name": "Poland"}
        self.check_jsonld(True, jobLocation=office, applicantLocationRequirements=[pl, us])
        self.check_jsonld(False, jobLocation=office, applicantLocationRequirements=[pl])

    def test_us_location_survives_truncation(self):
        self.assertTrue(is_us_location(_join_locations([f"Town {i}, Germany" for i in range(30)] + ["Reno, NV"])))


if __name__ == "__main__":
    unittest.main()
