"""
Searches Ashby, Greenhouse, Lever, Workday, and Rippling job postings via
Google (through SerpApi), scrapes each posting, and appends new results to a Google Sheet.

Setup:
  1. Set SERPAPI_API_KEY env var (get from https://serpapi.com)
  2. Set GOOGLE_SHEET_ID env var
  3. Place a service account JSON key at credentials.json (or set
     GOOGLE_APPLICATION_CREDENTIALS env var to its path)
  4. Share the Google Sheet with the service account email

The env vars above (plus the optional OLLAMA_URL / LLM_MODEL) may be placed in a .env
file in the repo root; it is auto-loaded at startup, so no manual
`source .env` is needed. Real environment variables take precedence.
"""

import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, Page, TimeoutError as PlaywrightTimeoutError
import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

# Auto-load the .env sitting next to this script, so the required vars are
# available no matter which directory you launch from. Real environment
# variables still win over .env values.
load_dotenv(Path(__file__).resolve().parent / ".env")

SERPAPI_API_KEY = os.environ["SERPAPI_API_KEY"]
SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
CREDENTIALS_FILE = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")

# Segmentation runs on a local open-weight model served by Ollama
# (https://ollama.com), through its OpenAI-compatible chat endpoint. Nothing
# leaves the machine and nothing is billed. Setup: install Ollama, then
# `ollama pull gemma3:4b`. If Ollama isn't running or the model isn't pulled,
# the segmentation columns are left blank. Override with LLM_MODEL (e.g.
# gemma3:12b for higher quality, if you have the RAM) or OLLAMA_URL.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "gemma3:4b")
LLM_CHAT_URL = f"{OLLAMA_URL}/v1/chat/completions"
LLM_TIMEOUT_SECONDS = 180  # local inference; the first call also loads the model

SERPAPI_URL = "https://serpapi.com"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SHEET_HEADERS = [
    "Title", "Company", "Location",
    "Remote", "Salary", "URL", "Date Found", "ATS", "Job Description",
    "Role Type", "Salary Lower", "Salary Upper", "Office Days", "Commute", "Tooling", "Specialties",
]
# JSON keys returned by segment_job, in the same order as the sheet columns above
SEGMENT_FIELDS = ["role_type", "salary_lower", "salary_upper", "office_days", "commute", "tooling", "specialties"]

MAX_FAILED_SEARCHES = 3  # stop searching after this many failures in a row
DEFAULT_PAGES = 1  # Google pages per query; each page costs one SerpApi search
RESULTS_PER_PAGE = 10  # Google's page size, used to compute the start offset
DEBUG = os.environ.get("DEBUG", "").lower() in ("1", "true")
DEBUG_LIMIT_PER_COMBO = 3  # when DEBUG, cap jobs collected per (search term x ATS site)

# Google date filter (tbs) per --mode: qdr:d=past day, qdr:w=past week, qdr:y=past year.
MODE_FRESHNESS = {
    "full": "qdr:y",
    "incremental": "qdr:w",
    "smoke": "qdr:d",
    "tracked": None,  # tracked companies only, no Google searches
}

# Used when --title isn't passed at all.
DEFAULT_SEARCH_TERMS = [
    "head of data",
    "lead data scientist",
    "staff data scientist",
    "director of analytics",
    "ai product owner",
    "ai product manager",
]

# Sheet tab listing companies whose whole job board is checked on every run.
TRACKED_WORKSHEET = "Tracked Companies"
TRACKED_HEADERS = ["Company", "Job Board Link"]

# Sheet tab remembering every job ever saved, so rows deleted from Jobs stay gone.
SEEN_WORKSHEET = "Seen Jobs"
SEEN_HEADERS = ["URL"]

# A job is relevant if its title has any of these words, or its description
# names at least MIN_STACK_TOOLS of the STACK_TOOLS (case-sensitive, since
# "Hex" and "Looker" are also ordinary words).
TITLE_KEYWORDS_RE = re.compile(
    r"\b(data(?!\s+(?:center|centre|entry))|analytics?|ai|ml|machine learning|"
    r"business intelligence|bi|artificial intelligence|gen\s?ai|llms?)\b",
    re.IGNORECASE,
)
STACK_TOOLS = [
    "dbt", "Snowflake", "Hex", "Fivetran", "BigQuery", "Looker",
    "Databricks", "Airflow", "Redshift", "Tableau",
]
MIN_STACK_TOOLS = 2
DESCRIPTION_LIMIT = 5000  # characters saved to the sheet and sent to the LLM

# Maps URL domain fragment → ATS label written to the sheet
ATS_SITES = {
    "jobs.ashbyhq.com": "Ashby",
    "boards.greenhouse.io": "Greenhouse",
    "job-boards.greenhouse.io": "Greenhouse",
    "jobs.lever.co": "Lever",
    "myworkdayjobs.com": "Workday",
    "ats.rippling.com": "Rippling",
}

SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Canonical US state abbreviations for City/State parsing
US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}
STATE_ABBREVS = {v for v in US_STATES.values()}

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

def is_valid_job_url(url: str) -> bool:
    """Return True only for URLs that point to individual job postings."""
    if "jobs.ashbyhq.com" in url:
        # jobs.ashbyhq.com/<company>/<uuid>
        return bool(_UUID_RE.search(url))
    if "greenhouse.io" in url:
        # (job-)boards.greenhouse.io/<company>/jobs/<numeric-id>
        return bool(re.search(r"greenhouse\.io/[^/]+/jobs/\d+", url))
    if "jobs.lever.co" in url:
        # jobs.lever.co/<company>/<uuid>
        return bool(_UUID_RE.search(url))
    if "myworkdayjobs.com" in url:
        # <company>.wd<N>.myworkdayjobs.com/<board>/job/<location>/<title-slug>
        return bool(re.search(r"myworkdayjobs\.com/[^?#]+/job/[^?#]+", url))
    if "ats.rippling.com" in url:
        # ats.rippling.com/<board>/jobs/<uuid>
        return bool(_UUID_RE.search(url))
    return False


def clean_job_url(url: str) -> str:
    """Strip tracking params and application-form suffixes from a search hit."""
    parts = urlsplit(html.unescape(url))
    path = re.sub(r"/(apply(/[^/]*)?|application)$", "", parts.path.split("&")[0].rstrip("/"))
    return f"https://{parts.netloc.lower()}{path}"


def job_key(url: str) -> str:
    """Identity of a posting, so URL variants of the same job dedupe together."""
    url = clean_job_url(url)
    uuid = _UUID_RE.search(url)
    if uuid:
        return uuid.group(0).lower()
    greenhouse = re.search(r"greenhouse\.io/[^/]+/jobs/(\d+)", url)
    if greenhouse:
        return f"greenhouse:{greenhouse.group(1)}"
    if "myworkdayjobs.com" in url:
        # Locale and location path segments vary; host + title slug doesn't.
        return f"{urlsplit(url).netloc}/{url.rsplit('/', 1)[-1]}".lower()
    return url


def is_relevant(job: dict, titles: list[str]) -> bool:
    """Loose fit check: a title keyword, a requested title, or enough of the stack."""
    title = job.get("title", "")
    if TITLE_KEYWORDS_RE.search(title):
        return True
    if any(t.lower() in title.lower() for t in titles):
        return True
    description = job.get("description", "")
    tools = [t for t in STACK_TOOLS if re.search(rf"\b{re.escape(t)}\b", description)]
    return len(tools) >= MIN_STACK_TOOLS


def detect_ats(url: str) -> str:
    for domain, label in ATS_SITES.items():
        if domain in url:
            return label
    return ""


# ---------------------------------------------------------------------------
# Google search (via SerpApi)
# ---------------------------------------------------------------------------

class SearchError(Exception):
    """A search failed. Messages never contain the request URL (it holds the key)."""


def _serpapi_get(path: str, params: dict) -> dict:
    """GET a SerpApi endpoint, retrying once on network errors and 5xx."""
    for attempt in range(2):
        try:
            resp = requests.get(
                f"{SERPAPI_URL}/{path}",
                params={**params, "api_key": SERPAPI_API_KEY},
                timeout=60,
            )
        except requests.RequestException as e:
            # `from None`: the original exception text includes the URL and key.
            error = SearchError(f"SerpApi request failed: {type(e).__name__}")
        else:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if resp.ok and isinstance(data, dict):
                return data
            detail = data.get("error") if isinstance(data, dict) else "unexpected response"
            error = SearchError(f"SerpApi error {resp.status_code}: {detail}")
            if resp.status_code < 500:
                break
        if attempt == 0:
            time.sleep(3)
    raise error from None


def check_search_quota(needed: int) -> None:
    """Raise SearchError if this run could exceed the SerpApi quota (free call)."""
    left = _serpapi_get("account.json", {}).get("total_searches_left")
    print(f"SerpApi: this run uses up to {needed} search(es); {left} left.")
    if isinstance(left, int) and left < needed:
        raise SearchError("Not enough SerpApi searches left. Use fewer --title values or --pages.")


def google_search(query: str, page: int = 0, freshness: Optional[str] = None) -> tuple[list[str], bool]:
    """Return (result URLs, whether another page exists) for a zero-based page."""
    params = {
        "engine": "google",
        "q": query,
        "hl": "en",
        "gl": "us",
        "start": page * RESULTS_PER_PAGE,
        "filter": 0,  # include results Google would otherwise hide as "similar"
    }
    if freshness:
        params["tbs"] = freshness
    data = _serpapi_get("search.json", params)
    # Zero results come back as a 200 with an "error" message; others are real.
    error = data.get("error")
    if error and "hasn't returned any results" not in str(error):
        raise SearchError(f"SerpApi error: {error}")
    results = data.get("organic_results") or []
    urls = [r["link"] for r in results if isinstance(r, dict) and r.get("link")]
    return urls, bool((data.get("serpapi_pagination") or {}).get("next"))


# ---------------------------------------------------------------------------
# Tracked companies (public job-board feeds)
# ---------------------------------------------------------------------------

def _feed_description(job: dict) -> str:
    """Join a feed job's text fields, whichever ATS it came from, as plain text."""
    parts = [
        job.get("descriptionPlain"),  # Ashby, Lever
        job.get("additionalPlain"),  # Lever
        html.unescape(job["content"]) if isinstance(job.get("content"), str) else None,  # Greenhouse
    ]
    lists = job.get("lists")  # Lever's bulleted sections
    if isinstance(lists, list):
        parts += [item.get("content") for item in lists if isinstance(item, dict)]
    return " ".join(
        BeautifulSoup(part, "html.parser").get_text(" ", strip=True)
        for part in parts if isinstance(part, str) and part
    )


def fetch_board_jobs(link: str) -> list[dict]:
    """Return url, title, and description for every open posting on a company's
    Ashby, Greenhouse, or Lever board.

    `link` can be the board itself or any posting on it. Raises SearchError when
    the link isn't a supported board or its feed can't be read.
    """
    link = link.strip()
    parts = urlsplit(link if "://" in link else f"https://{link}")
    segments = [s for s in parts.path.split("/") if s]
    slug = quote(unquote(segments[0]), safe="") if segments else ""
    host = parts.netloc.lower()
    if not slug or slug == "embed":
        raise SearchError("link has no company name in it")
    if host == "jobs.ashbyhq.com":
        feed = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    elif host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        feed = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    elif host == "jobs.lever.co":
        feed = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    else:
        raise SearchError("only Ashby, Greenhouse, and Lever boards can be tracked")

    try:
        resp = requests.get(feed, headers={"User-Agent": SCRAPE_HEADERS["User-Agent"]}, timeout=30)
        data = resp.json() if resp.ok else None
    except (requests.RequestException, ValueError) as e:
        raise SearchError(f"job feed failed: {type(e).__name__}")
    if not resp.ok:
        raise SearchError(f"job feed returned HTTP {resp.status_code}")
    # Lever returns a bare list; the other two wrap it in {"jobs": [...]}.
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise SearchError("job feed had an unexpected format")

    postings = []
    for job in jobs:
        if not isinstance(job, dict) or not job.get("id") or job.get("isListed") is False:
            continue
        if "greenhouse" in host:
            url = f"https://job-boards.greenhouse.io/{slug}/jobs/{job['id']}"
        else:
            url = f"https://{host}/{slug}/{job['id']}"
        postings.append({
            "url": url,
            "title": str(job.get("title") or job.get("text") or ""),
            "description": _feed_description(job),
        })

    return postings


def _rows_below_header(worksheet, headers: list[str]) -> list[list[str]]:
    """Return a tab's rows, minus the header if it's still there (people edit these)."""
    rows = worksheet.get_all_values()
    return rows[1:] if rows and rows[0][:len(headers)] == headers else rows


def get_tracked_companies(spreadsheet) -> list[tuple[str, str]]:
    """Return (company, link) rows from the tracking tab, creating it if missing."""
    try:
        worksheet = spreadsheet.worksheet(TRACKED_WORKSHEET)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=TRACKED_WORKSHEET, rows=200, cols=len(TRACKED_HEADERS))
        worksheet.append_row(TRACKED_HEADERS)
    companies = []
    for row in _rows_below_header(worksheet, TRACKED_HEADERS):
        name, link = (row + ["", ""])[:2]
        if link.strip():
            companies.append((name.strip() or link.strip(), link.strip()))
        elif name.strip():
            print(f"  {name.strip()}: no job board link in the sheet, skipping.")
    return companies


# ---------------------------------------------------------------------------
# Shared extraction helpers
# ---------------------------------------------------------------------------

def _extract_jsonld(soup: BeautifulSoup) -> dict:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
            if isinstance(data, list):
                data = data[0]
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, IndexError):
            continue
    return {}


# Non-US places by ISO country code: "country names: cities and regions".
# Places whose bare name is as likely to be American (Birmingham, Cambridge,
# San Jose, ...) are left out on purpose: they are caught when the country is
# given, and kept otherwise.
_FOREIGN_PLACES = {
    "AE": "united arab emirates, uae: dubai, abu dhabi, sharjah",
    "AF": "afghanistan: kabul",
    "AL": "albania: tirana",
    "AM": "armenia: yerevan",
    "AO": "angola: luanda",
    "AR": "argentina: buenos aires, cordoba, rosario, mendoza",
    "AT": "austria: vienna, graz, linz, salzburg, innsbruck",
    "AU": "australia: sydney, melbourne, brisbane, perth, adelaide, canberra, hobart, "
          "new south wales, queensland, tasmania, south australia, western australia, australian capital territory",
    "AZ": "azerbaijan: baku",
    "BA": "bosnia: sarajevo",
    "BD": "bangladesh: dhaka",
    "BE": "belgium: brussels, antwerp, ghent, leuven",
    "BG": "bulgaria: sofia, plovdiv, varna",
    "BH": "bahrain: manama",
    "BO": "bolivia: la paz",
    "BR": "brazil, brasil: sao paulo, rio de janeiro, belo horizonte, brasilia, curitiba, "
          "porto alegre, florianopolis, recife, campinas, fortaleza",
    "BY": "belarus: minsk",
    "CA": "canada: toronto, montreal, vancouver, ottawa, calgary, edmonton, winnipeg, "
          "mississauga, kitchener, waterloo, markham, halifax, saskatoon, quebec, ontario, "
          "british columbia, alberta, manitoba, saskatchewan, nova scotia, new brunswick, "
          "newfoundland, prince edward island",
    "CH": "switzerland: zurich, geneva, basel, lausanne, bern, zug",
    "CL": "chile: santiago",
    "CM": "cameroon: douala",
    "CN": "china: beijing, shanghai, shenzhen, guangzhou, hangzhou, chengdu, suzhou, nanjing, wuhan",
    "CO": "colombia: bogota, medellin, barranquilla",
    "CR": "costa rica: heredia",
    "CU": "cuba: havana",
    "CY": "cyprus: nicosia, limassol, larnaca",
    "CZ": "czech republic, czechia: prague, brno, ostrava",
    "DE": "germany, deutschland: berlin, munich, hamburg, frankfurt, cologne, stuttgart, "
          "dusseldorf, leipzig, dresden, nuremberg, karlsruhe, bavaria",
    "DK": "denmark: copenhagen, kobenhavn, aarhus, odense",
    "DO": "dominican republic: santo domingo",
    "DZ": "algeria: algiers",
    "EC": "ecuador: quito, guayaquil",
    "EE": "estonia: tallinn, tartu",
    "EG": "egypt: cairo, giza",
    "ES": "spain, espana, espanha: madrid, barcelona, malaga, seville, bilbao, zaragoza, catalonia",
    "ET": "ethiopia: addis ababa",
    "FI": "finland: helsinki, espoo, tampere",
    "FR": "france: paris, lyon, marseille, toulouse, bordeaux, lille, nantes, grenoble, "
          "sophia antipolis, ile-de-france",
    "GB": "united kingdom, uk, great britain, britain, england, scotland, wales, northern ireland: "
          "london, manchester, edinburgh, glasgow, bristol, leeds, liverpool, belfast, cardiff, "
          "sheffield, nottingham",
    "GE": "republic of georgia: tbilisi, batumi",
    "GH": "ghana: accra",
    "GR": "greece: athens, thessaloniki",
    "GT": "guatemala",
    "HK": "hong kong",
    "HN": "honduras: tegucigalpa",
    "HR": "croatia: zagreb",
    "HU": "hungary: budapest",
    "ID": "indonesia: jakarta, bali, bandung, surabaya",
    "IE": "ireland: dublin, cork, galway, limerick",
    "IL": "israel: tel aviv, tel-aviv, jerusalem, haifa, herzliya",
    "IN": "india: bangalore, bengaluru, hyderabad, mumbai, pune, chennai, new delhi, delhi, "
          "gurgaon, gurugram, noida, kolkata, ahmedabad, jaipur, kochi, karnataka, "
          "maharashtra, tamil nadu, telangana, haryana, uttar pradesh",
    "IQ": "iraq: baghdad",
    "IR": "iran: tehran",
    "IS": "iceland: reykjavik",
    "IT": "italy, italia: milan, milano, rome, turin, bologna",
    "JM": "jamaica",
    "JO": "jordan: amman",
    "JP": "japan: tokyo, osaka, kyoto, yokohama, fukuoka, nagoya",
    "KE": "kenya: nairobi, mombasa",
    "KH": "cambodia: phnom penh",
    "KR": "south korea, republic of korea, korea: seoul, busan, incheon, pangyo, seongnam",
    "KW": "kuwait",
    "KZ": "kazakhstan: almaty, astana",
    "LB": "lebanon: beirut",
    "LK": "sri lanka: colombo",
    "LT": "lithuania: vilnius, kaunas",
    "LU": "luxembourg",
    "LV": "latvia: riga",
    "MA": "morocco: casablanca, rabat, marrakech",
    "MD": "moldova: chisinau",
    "ME": "montenegro: podgorica",
    "MK": "north macedonia, macedonia: skopje",
    "MM": "myanmar: yangon",
    "MN": "mongolia: ulaanbaatar",
    "MT": "malta: valletta, sliema",
    "MU": "mauritius",
    "MX": "mexico: mexico city, ciudad de mexico, cdmx, guadalajara, monterrey, tijuana, "
          "queretaro, jalisco, nuevo leon",
    "MY": "malaysia: kuala lumpur, penang, selangor, petaling jaya, johor",
    "NG": "nigeria: lagos, abuja",
    "NI": "nicaragua: managua",
    "NL": "netherlands: amsterdam, rotterdam, the hague, utrecht, eindhoven, delft",
    "NO": "norway: oslo, bergen, trondheim, stavanger",
    "NP": "nepal: kathmandu",
    "NZ": "new zealand: auckland, christchurch",
    "OM": "oman: muscat",
    "PA": "panama",
    "PE": "peru: lima",
    "PH": "philippines: manila, makati, taguig, quezon city, cebu",
    "PK": "pakistan: karachi, lahore, islamabad",
    "PL": "poland, polska: warsaw, krakow, wroclaw, gdansk, poznan, lodz, katowice",
    "PT": "portugal: lisbon, lisboa, porto, braga",
    "PY": "paraguay: asuncion",
    "QA": "qatar: doha",
    "RO": "romania: bucharest, cluj, cluj-napoca, iasi, timisoara, brasov",
    "RS": "serbia: belgrade, novi sad",
    "RU": "russia: moscow",
    "RW": "rwanda: kigali",
    "SA": "saudi arabia, ksa: riyadh, jeddah, dammam",
    "SE": "sweden: stockholm, gothenburg, malmo, uppsala",
    "SG": "singapore",
    "SI": "slovenia: ljubljana",
    "SK": "slovakia: bratislava, kosice",
    "SN": "senegal: dakar",
    "SV": "el salvador: san salvador",
    "TH": "thailand: bangkok, chiang mai, phuket",
    "TN": "tunisia: tunis",
    "TR": "turkey, turkiye: istanbul, ankara, izmir",
    "TT": "trinidad and tobago, trinidad",
    "TW": "taiwan: taipei, hsinchu",
    "TZ": "tanzania: dar es salaam",
    "UA": "ukraine: kyiv, kiev, lviv, kharkiv",
    "UG": "uganda: kampala",
    "UY": "uruguay: montevideo",
    "UZ": "uzbekistan: tashkent",
    "VE": "venezuela: caracas",
    "VN": "vietnam, viet nam: ho chi minh city, hanoi, ha noi, da nang, saigon",
    "XK": "kosovo: pristina",
    "ZA": "south africa: cape town, johannesburg, pretoria, durban",
    "ZM": "zambia: lusaka",
    "ZW": "zimbabwe: harare",
    # Smaller countries, by name only
    "AD": "andorra", "BB": "barbados", "BJ": "benin", "BM": "bermuda", "BN": "brunei", "BS": "bahamas",
    "BT": "bhutan", "BW": "botswana", "BZ": "belize", "CD": "congo", "CI": "ivory coast, cote d'ivoire",
    "FJ": "fiji", "GA": "gabon", "GI": "gibraltar", "GM": "gambia", "GY": "guyana", "HT": "haiti",
    "IM": "isle of man", "KG": "kyrgyzstan", "KY": "cayman islands", "LA": "laos", "LI": "liechtenstein",
    "LR": "liberia", "LY": "libya", "MC": "monaco", "MG": "madagascar", "ML": "mali", "MO": "macau, macao",
    "MV": "maldives", "MW": "malawi", "MZ": "mozambique", "NA": "namibia", "PG": "papua new guinea",
    "PS": "palestine", "SD": "sudan", "SL": "sierra leone", "SO": "somalia", "SR": "suriname",
    "SY": "syria", "TG": "togo", "TJ": "tajikistan", "TM": "turkmenistan", "YE": "yemen",
    # Not a country: regions that exclude the US
    "": "emea, apac, latam, anz, mena, dach, benelux, nordics, baltics, europe, european union, "
        "asia, africa, middle east, latin america, south america, central america, oceania",
}

# Uppercase codes that mean "not the US" when they stand alone between
# separators ("Gdynia, PL", "Toronto, ON"). Codes that double as state
# abbreviations (CA, IN, DE, ...) are resolved from their neighbours instead,
# and ET/PT/NA are left out because they usually mean a US time zone or North
# America.
_FOREIGN_CODES = {c: c for c in _FOREIGN_PLACES if c and c not in STATE_ABBREVS and c not in ("ET", "PT", "NA")}
_FOREIGN_CODES.update({c: "CA" for c in ("ON", "QC", "BC", "AB", "MB", "SK", "NS", "NB", "CAN")})
_FOREIGN_CODES.update({c: "AU" for c in ("NSW", "VIC", "QLD", "AUS")})
_FOREIGN_CODES.update({
    "GBR": "GB", "IND": "IN", "DEU": "DE", "FRA": "FR", "ESP": "ES", "MEX": "MX", "BRA": "BR",
    "IRL": "IE", "NLD": "NL", "POL": "PL", "SGP": "SG", "JPN": "JP", "CHN": "CN", "ISR": "IL",
    "EU": "",
})

# Foreign state/province codes that collide with a US state ("Perth, WA").
_FOREIGN_SUBDIVISIONS = {"AU": {"WA"}, "IN": {"TN"}, "BR": {"SC", "PA", "MA"}}

# Cities recognized without their state. Names shared with a well-known place
# elsewhere (Richmond, Concord, ...) are left out: they are read from the state
# when it is given, and count as unknown otherwise.
_CALIFORNIA_CITIES = (
    "san francisco, san fransisco, san francsico, sf, ssf, bay area, silicon valley, east bay, oakland, berkeley, emeryville, alameda, "
    "san leandro, hayward, fremont, walnut creek, pleasanton, san ramon, livermore, "
    "south san francisco, daly city, san bruno, burlingame, millbrae, san mateo, foster city, "
    "redwood city, redwood shores, san carlos, menlo park, palo alto, mountain view, los altos, "
    "sunnyvale, santa clara, cupertino, san jose, milpitas, los gatos, san rafael, sausalito, "
    "mill valley, novato, petaluma, santa rosa, napa, santa cruz, sacramento, fresno, "
    "los angeles, santa monica, culver city, el segundo, playa vista, venice beach, burbank, "
    "pasadena, long beach, torrance, irvine, costa mesa, newport beach, anaheim, santa ana, "
    "santa barbara, san diego, la jolla, carlsbad"
)
# Of those, the ones where a following state wins ("Pasadena, TX"). For the
# rest it is another location in a list ("San Francisco, New York").
_SHARED_CITY_NAMES = {"pasadena", "carlsbad", "fremont", "burbank", "hayward", "long beach", "santa rosa"}
# Spanish names that also exist abroad ("San Jose, Costa Rica"): a country named
# later in the same location wins, unless a US state comes first.
_SPANISH_CITY_NAMES = {
    "san jose", "san carlos", "san mateo", "san rafael", "santa ana", "santa barbara",
    "santa clara", "santa cruz", "santa monica", "santa rosa",
}
_SPANISH_NAME_COUNTRIES = {
    "AR", "BO", "BR", "CL", "CO", "CR", "CU", "DO", "EC", "ES", "GT", "HN", "MX", "NI", "PA", "PE",
    "PH", "PT", "PY", "SV", "UY", "VE",
}
_OTHER_US_PLACES = (
    "seattle, bellevue, redmond, kirkland, portland, denver, boulder, salt lake city, lehi, phoenix, "
    "scottsdale, tempe, las vegas, reno, boise, austin, dallas, plano, houston, san antonio, chicago, "
    "minneapolis, detroit, ann arbor, columbus, cincinnati, cleveland, pittsburgh, philadelphia, "
    "boston, brooklyn, manhattan, nyc, jersey city, hoboken, baltimore, arlington, mclean, tysons, "
    "reston, raleigh, durham, charlotte, atlanta, nashville, miami, tampa, orlando, st. louis, "
    "kansas city, milwaukee, madison, indianapolis, "
    "northeast, southeast, midwest, east coast, mid-atlantic, new england"
)


def _split_names(names: str) -> list[str]:
    return [n.strip() for n in names.split(",") if n.strip()]


_FOREIGN_COUNTRIES: dict[str, str] = {}  # name -> ISO code
_FOREIGN_CITIES: dict[str, str] = {}
for _code, _names in _FOREIGN_PLACES.items():
    _countries, _, _cities = _names.partition(":")
    _FOREIGN_COUNTRIES.update({n: _code for n in _split_names(_countries)})
    _FOREIGN_CITIES.update({n: _code for n in _split_names(_cities)})


def _any_of(names) -> str:
    """Regex alternation, longest first so "new mexico" beats "mexico"."""
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


# Alternatives at the same position are tried left to right, and whole words
# only, so "New Mexico" and "Indiana" never read as Mexico and India.
_PLACE_RE = re.compile(
    r"(?<!\w)(?:"
    r"(?P<us>(?i:united states of america|united states|u\.s\.a\.?|u\.s\.?|usa|us|puerto rico|north america|americas|amer))"
    rf"|(?P<state>(?i:{_any_of(US_STATES)}))"
    rf"|(?P<ca_city>(?i:{_any_of(_split_names(_CALIFORNIA_CITIES))}))"
    rf"|(?P<us_city>(?i:{_any_of(_split_names(_OTHER_US_PLACES))}))"
    rf"|(?P<place>(?i:{_any_of(list(_FOREIGN_COUNTRIES) + list(_FOREIGN_CITIES))}))"
    rf"|(?P<abbr>{_any_of(STATE_ABBREVS)})"
    rf"|(?P<code>(?:(?<=^)|(?<=[,(\-–—]\s)|(?<=[,(\-–—]))(?:{_any_of(_FOREIGN_CODES)})(?=\s*(?:$|[,)\-–—])))"
    r")(?!\w)"
)
_LOCATION_SEPARATOR_RE = re.compile(r"[;|/•·\n]|\s(?:or|and)\s|&", re.IGNORECASE)


def _country_name(value) -> str:
    """Country text from a JSON-LD addressCountry (string or Country object).

    Foreign ISO codes are spelled out, because "CA", "IN" or "DE" next to a
    city reads as a US state.
    """
    if isinstance(value, dict):
        value = value.get("name")
    if not isinstance(value, str):
        return ""
    value = value.strip()
    code = value.upper()
    if code not in _FOREIGN_PLACES:
        code = _FOREIGN_CODES.get(code, "") if len(code) == 3 else ""
    if code:
        name = _split_names(_FOREIGN_PLACES[code].partition(":")[0])[0]
        return name.title()
    return value


# What a location names, from _region()
CALIFORNIA, OTHER_US, US_WIDE, FOREIGN = "California", "other US", "US-wide", "foreign"

_REMOTE_RE = re.compile(r"\b(?:remote|work from home|wfh|home[ -]based|telecommute)\b", re.IGNORECASE)
_HYBRID_REMOTE_RE = re.compile(r"\bhybrid\W+(?:or\s+)?remote\b|\bremote\W+(?:or\s+)?hybrid\b", re.IGNORECASE)


def _place_hits(segment: str) -> list[tuple]:
    """Known places in the text: (kind, foreign ISO code, text, start, end)."""
    hits = []
    for m in _PLACE_RE.finditer(segment):
        kind, text, code = m.lastgroup, m.group(0), None
        if kind == "place":
            name = text.lower()
            kind = "country" if name in _FOREIGN_COUNTRIES else "city"
            code = _FOREIGN_COUNTRIES[name] if kind == "country" else _FOREIGN_CITIES[name]
        elif kind == "code":
            code = _FOREIGN_CODES[text]
        hits.append((kind, code, text, m.start(), m.end()))
    return hits


def _is_us_state(segment: str, hits: list[tuple], i: int) -> bool:
    """Whether a state name or abbreviation really means the US state.

    An abbreviation can also be a country code ("Toronto, CA"), a foreign
    province ("Perth, WA"), or, like "Georgia", a country's name.
    """
    kind, _, text, start, _ = hits[i]
    before = hits[i - 1] if i else None
    after = hits[i + 1] if i + 1 < len(hits) else None
    if before and before[0] in ("us", "ca_city", "us_city"):
        return True  # "San Francisco, CA, Canada" lists two places
    as_country = text if kind == "abbr" else {"georgia": "GE"}.get(text.lower())
    if before and before[1]:
        if before[2].lower() == "ontario" and not segment[:before[3]].rstrip().endswith(","):
            return True  # "Ontario, CA" is a Californian city
        if before[1] == as_country:
            return False  # "Bangalore, IN"
        if text in _FOREIGN_SUBDIVISIONS.get(before[1], ()):
            return False  # "Perth, WA"
    if kind == "abbr" and after:
        if after[0] == "country":
            return False  # "Milan, MI, Italy"
        if after[1] == as_country and not segment[:start].strip(" ("):
            return False  # "IN - Bangalore"
    return True


def _region(segment: str) -> Optional[str]:
    """Region one location is in, or None if it names no known place.

    California wins if several are named ("New York, San Francisco, London").
    """
    hits = _place_hits(segment)
    found = set()
    for i, (kind, code, text, _, end) in enumerate(hits):
        after = hits[i + 1] if i + 1 < len(hits) else None
        # Is the next place just a comma away, and so perhaps this one's state?
        adjoining = after if after and not segment[end:after[3]].strip(" ,.-–—(") else None
        state_follows = adjoining and adjoining[0] in ("state", "abbr") and _is_us_state(segment, hits, i + 1)
        if kind == "us":
            found.add(US_WIDE)
        elif kind == "us_city":
            found.add(OTHER_US)
        elif kind == "ca_city":
            if state_follows and text.lower() in _SHARED_CITY_NAMES:
                continue  # "Pasadena, TX": the state decides
            if (
                text.lower() in _SPANISH_CITY_NAMES
                and after and after[0] in ("country", "code") and after[1] in _SPANISH_NAME_COUNTRIES
            ):
                continue  # "San Jose, Costa Rica", "Santa Barbara 1, Planta 2, Spain"
            found.add(CALIFORNIA)
        elif kind in ("state", "abbr"):
            if _is_us_state(segment, hits, i):
                found.add(CALIFORNIA if text.lower() in ("ca", "california") else OTHER_US)
            else:
                found.add(FOREIGN)
        elif not state_follows:  # "Paris, TX" and "Dublin, Ohio" are not foreign
            found.add(FOREIGN)
    return next((r for r in (CALIFORNIA, OTHER_US, US_WIDE, FOREIGN) if r in found), None)


def _segments(locations: list[str]) -> list[str]:
    """Split location strings into single places, without accents."""
    text = "; ".join(locations).translate(str.maketrans("øØłŁ", "oOlL"))
    # "São Paulo" -> "Sao Paulo", "Kraków" -> "Krakow"
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = _HYBRID_REMOTE_RE.sub("hybrid", text)  # before "/" splits it
    return [part.strip() for part in _LOCATION_SEPARATOR_RE.split(text) if part.strip()]


def check_location(locations: list[str], remote: bool) -> tuple[bool, str]:
    """Decide whether a job is in California or remote within the US.

    `remote` means the posting as a whole is labelled remote. Locations that
    say so themselves ("Remote (US)") are recognized without it.
    Returns (keep, reason). A job whose location can't be determined is kept.
    """
    where = "; ".join(loc for loc in locations if loc)[:200] or "none given"
    segments = _segments(locations)
    regions = [_region(part) for part in segments]
    remote_regions = [region for part, region in zip(segments, regions) if remote or _REMOTE_RE.search(part)]
    in_us = [r for r in regions if r in (CALIFORNIA, OTHER_US, US_WIDE)]

    # A bare "CA" is Canada if the posting's other locations are Canadian.
    canadian = any(code == "CA" for part in segments for _, code, _, _, _ in _place_hits(part))
    if any(
        region == CALIFORNIA and not (canadian and [h[2] for h in _place_hits(part)] == ["CA"])
        for part, region in zip(segments, regions)
    ):
        return True, f"in California ({where})"
    if canadian and CALIFORNIA in regions and not [r for r in in_us if r != CALIFORNIA]:
        return False, f"outside the US ({where})"

    if any(r in (OTHER_US, US_WIDE) for r in remote_regions):
        return True, f"remote in the US ({where})"
    if (remote or None in remote_regions) and (in_us or FOREIGN not in regions):
        return True, f"remote ({where})"
    if US_WIDE in regions:
        return True, f"unknown location, somewhere in the US ({where})"
    if OTHER_US in regions:
        return False, f"not remote and not in California ({where})"
    if FOREIGN in regions:
        return False, f"outside the US ({where})"
    return True, f"unknown location ({where})"


def _passes_location(locations: list[str], labelled_remote: Optional[bool]) -> bool:
    """Apply check_location, logging skips and jobs kept for lack of data."""
    keep, reason = check_location(locations, bool(labelled_remote))
    if not keep:
        print(f"    Skipped: {reason}")
    elif reason.startswith("unknown"):
        print(f"    Kept, check by hand: {reason}")
    return keep


def _labelled_remote(label: str, title: str) -> Optional[bool]:
    """Whether the posting as a whole is marked remote; None if not stated.

    `label` is the site's own workplace type ("Remote", "Hybrid", "On-site",
    "Office - Flexible", ...) and settles it when present. JSON-LD's
    TELECOMMUTE is not used: Ashby and Workday also set it on hybrid jobs.
    """
    if label:
        return bool(_REMOTE_RE.search(label)) and not re.search(r"\bhybrid\b", label, re.IGNORECASE)
    # "Data Lead (Remote)" or "Data Lead - Remote", but not "Remote Sensing Lead"
    if re.search(r"\([^)]*\bremote\b[^)]*\)|[-–—,|]\s*remote\b|\bremote\s*$", title, re.IGNORECASE):
        return not re.search(r"\bhybrid\b", title, re.IGNORECASE)
    return None


def _remote_column(labelled_remote: Optional[bool], locations: list[str]) -> str:
    """"Yes"/"No" for the sheet: the posting's label, else its location text."""
    if labelled_remote is None:
        labelled_remote = any(_REMOTE_RE.search(part) for part in _segments(locations))
    return "Yes" if labelled_remote else "No"


def _join_locations(locations: list[str]) -> str:
    """Join a posting's locations for the sheet, best ones first, no repeats."""
    order = {CALIFORNIA: 0, OTHER_US: 1, US_WIDE: 1, None: 1, FOREIGN: 2}
    unique = [loc for loc in dict.fromkeys(locations) if loc]
    return "; ".join(sorted(unique, key=lambda loc: min([order[_region(p)] for p in _segments([loc])] or [1])))[:200]


def _jsonld_locations(jsonld: dict) -> list[str]:
    """Every location in a JobPosting's JSON-LD, with its country if given."""
    def as_list(value) -> list:
        return value if isinstance(value, list) else [value] if value else []

    locations = []
    for place in as_list(jsonld.get("jobLocation")):
        addr = place.get("address") if isinstance(place, dict) else None
        if isinstance(addr, dict):
            parts = [addr.get("addressLocality"), addr.get("addressRegion"), _country_name(addr.get("addressCountry"))]
            locations.append(", ".join(p for p in parts if p and isinstance(p, str)))
        elif isinstance(addr, str):
            locations.append(addr)
    if not any(locations):
        # Where applicants may live
        locations = [_country_name(req) for req in as_list(jsonld.get("applicantLocationRequirements"))]
    return [loc for loc in locations if loc]


def _with_jsonld(listed: list[str], jsonld: dict) -> list[str]:
    """Locations as the page lists them, plus the JSON-LD ones if needed.

    The page's own list is more complete. JSON-LD helps when it names no known
    place ("HQ"), or says just "CA", which may be California or Canada.
    """
    hits = [_place_hits(part) for part in _segments(listed)]
    if not any(hits) or any([h[2] for h in part] == ["CA"] for part in hits):
        return listed + _jsonld_locations(jsonld)
    return listed


def _salary_from_text(text: str) -> str:
    patterns = [
        r"\$[\d,]+(?:k)?\s*[-–—to]+\s*\$[\d,]+(?:k)?(?:\s*(?:USD|CAD|per year|\/yr|annually))?",
        r"\$[\d,]+(?:k)?(?:\s*(?:USD|CAD|per year|\/yr|annually))",
        r"[\d,]{5,}\s*[-–—]\s*[\d,]{5,}(?:\s*(?:USD|CAD))?",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return m.group(0).strip()
    return ""


def _extract_salary(soup: BeautifulSoup, jsonld: dict) -> str:
    bs = jsonld.get("baseSalary", {})
    if isinstance(bs, dict):
        value = bs.get("value", {})
        if isinstance(value, dict):
            lo = value.get("minValue", "")
            hi = value.get("maxValue", "")
            currency = bs.get("currency", "USD")
            unit = value.get("unitText", "")
            if lo and hi:
                if isinstance(lo, (int, float)):
                    return f"${lo:,} – ${hi:,} {currency} {unit}".strip()
                return f"${lo} – ${hi} {currency}".strip()
            if lo:
                return f"${lo} {currency}".strip()
    return _salary_from_text(soup.get_text(" ", strip=True))


# ---------------------------------------------------------------------------
# Ashby scraper (React app — requires Playwright)
# ---------------------------------------------------------------------------

def _skip(reason: str) -> dict:
    """Log why a posting produced no row, and return the empty job."""
    print(f"    Skipped: {reason}")
    return {}


# Ashby's dead-posting pages: "Job not found" for a closed posting, "Page not
# found" when the company slug itself is gone. Both render with HTTP 200.
_ASHBY_DEAD_RE = re.compile(r"\b(?:Job|Page) not found\b", re.IGNORECASE)


def scrape_ashby_job(page: Page, url: str) -> dict:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeoutError:
        pass
    except Exception as e:
        return _skip(f"page failed to load ({e.__class__.__name__})")

    # Closed/missing postings redirect off the individual-job URL pattern —
    # either to the company's job list (no uuid) or off Ashby entirely.
    if not _UUID_RE.search(page.url):
        return _skip("redirected away from the posting (closed)")

    JOB_SELECTORS = [
        '[class*="jobPosting"]',
        '[class*="job-posting"]',
        '[class*="JobPosting"]',
        '[class*="ashby-job"]',
        '[class*="job-details"]',
        '[class*="JobDetails"]',
        "h1",
    ]
    for selector in JOB_SELECTORS:
        try:
            page.wait_for_selector(selector, timeout=10000)
            break
        except PlaywrightTimeoutError:
            continue

    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass

    html = page.content()
    soup = BeautifulSoup(html, "html.parser")
    jsonld = _extract_jsonld(soup)
    # Only trust the not-found text on a page without posting data: a live
    # posting's description can itself mention "page not found".
    if not jsonld and soup.find(string=_ASHBY_DEAD_RE):
        return _skip("Ashby shows a not-found page (posting closed or removed)")

    title = _ashby_title(soup, jsonld)
    # Every live posting seen carries JobPosting JSON-LD; a page without it
    # whose title is just Ashby's generic "Jobs" is an error page in a form
    # the check above doesn't know yet.
    if not jsonld and title.strip().lower() in ("", "jobs"):
        return _skip("no posting data on the page (likely closed or removed)")
    company = _ashby_company(soup, url, jsonld)
    # JSON-LD leaves out a hybrid or remote job's secondary locations
    posting = _ashby_posting(soup)
    listed = [posting.get("locationName")] + (posting.get("secondaryLocationNames") or [])
    listed = [loc for loc in listed if loc and isinstance(loc, str)]
    locations = _with_jsonld(listed, jsonld) if listed else _page_locations(soup, jsonld)
    labelled_remote = _labelled_remote(posting.get("workplaceType") or "", title)
    if not _passes_location(locations, labelled_remote):
        return {}
    salary = _extract_salary(soup, jsonld)
    description = _ashby_description(soup, jsonld)

    return {
        "title": title,
        "company": company,
        "location": _join_locations(locations),
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


def _ashby_title(soup: BeautifulSoup, jsonld: dict) -> str:
    if jsonld.get("title"):
        return jsonld["title"].strip()
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        return og["content"].strip()
    title_tag = soup.find("title")
    if title_tag:
        text = re.sub(r"\s+at\s+.+$", "", title_tag.get_text(strip=True), flags=re.IGNORECASE)
        if text:
            return text
    for selector in ["h1.job-title", "h1[class*='title']", "h1[class*='Title']", "h1"]:
        tag = soup.select_one(selector)
        if tag:
            return tag.get_text(strip=True)
    return ""


def _ashby_company(soup: BeautifulSoup, url: str, jsonld: dict) -> str:
    org = jsonld.get("hiringOrganization", {})
    if isinstance(org, dict) and org.get("name"):
        return org["name"].strip()
    og = soup.find("meta", property="og:site_name")
    if og and og.get("content"):
        return og["content"].strip()
    m = re.search(r"jobs\.ashbyhq\.com/([^/]+)", url)
    if m:
        return m.group(1).replace("-", " ").title()
    return ""


def _page_locations(soup: BeautifulSoup, jsonld: dict) -> list[str]:
    """Locations from JSON-LD, else from whatever the page labels as one."""
    locations = _jsonld_locations(jsonld)
    if locations:
        return locations
    location_text = ""

    if not location_text:
        og_desc = soup.find("meta", property="og:description")
        if og_desc and og_desc.get("content"):
            m = re.search(r"Location[:\s]+([^\n•|·]+)", og_desc["content"], re.IGNORECASE)
            if m:
                location_text = m.group(1).strip()

    if not location_text:
        for selector in ["[class*='location']", "[class*='Location']", "[data-testid*='location']", "[class*='job-location']"]:
            tag = soup.select_one(selector)
            if tag:
                location_text = tag.get_text(separator=" ", strip=True)
                break

    if not location_text:
        # The colon matters: without it this matched prose about pay ranges
        m = re.search(r"\bLocation:\s*([^\n•|·]{3,80})", soup.get_text(" ", strip=True), re.IGNORECASE)
        if m:
            location_text = m.group(1).strip()

    return [location_text[:200]] if location_text else []


def _ashby_posting(soup: BeautifulSoup) -> dict:
    """The posting from Ashby's embedded window.__appData blob, or {}."""
    for tag in soup.find_all("script"):
        text = tag.string or ""
        start = text.find("window.__appData")
        if start < 0:
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(text[text.index("{", start):])
        except ValueError:
            return {}
        posting = data.get("posting")
        return posting if isinstance(posting, dict) else {}
    return {}


def _ashby_description(soup: BeautifulSoup, jsonld: dict) -> str:
    if jsonld.get("description"):
        return BeautifulSoup(jsonld["description"], "html.parser").get_text(" ", strip=True)
    for selector in ["[class*='description']", "[class*='Description']", "[class*='job-details']", "[class*='JobDetails']", "article", "main"]:
        tag = soup.select_one(selector)
        if tag:
            text = tag.get_text(" ", strip=True)
            if len(text) > 200:
                return text
    return soup.get_text(" ", strip=True)


# ---------------------------------------------------------------------------
# Greenhouse scraper (server-rendered — requests only)
# ---------------------------------------------------------------------------

def _greenhouse_api_job(url: str) -> dict:
    """Read a posting from Greenhouse's public API, shaped like JSON-LD.

    Returns {} (with the reason logged) if it's closed or can't be read.
    """
    m = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url)
    if not m:
        return _skip("not a Greenhouse posting link")
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}?pay_transparency=true"
    try:
        resp = requests.get(api_url, headers={"User-Agent": SCRAPE_HEADERS["User-Agent"]}, timeout=15)
        if resp.status_code == 404:
            return _skip("posting is closed")
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        return _skip(f"couldn't read the posting ({type(e).__name__})")
    if not isinstance(data, dict) or not isinstance(data.get("title"), str):
        return _skip("Greenhouse returned an unexpected format")

    jsonld = {"title": data["title"]}
    if isinstance(data.get("company_name"), str):
        jsonld["hiringOrganization"] = {"name": data["company_name"]}
    if isinstance(data.get("content"), str):
        jsonld["description"] = html.unescape(data["content"])
    location = data.get("location")
    if isinstance(location, dict) and isinstance(location.get("name"), str):
        jsonld["jobLocation"] = {"address": location["name"]}
    pay = data.get("pay_input_ranges")
    pay = pay[0] if isinstance(pay, list) and pay and isinstance(pay[0], dict) else {}
    low, high = pay.get("min_cents"), pay.get("max_cents")
    if isinstance(low, int) and isinstance(high, int):
        jsonld["baseSalary"] = {
            "currency": pay.get("currency_type") or "USD",
            "value": {"minValue": low // 100, "maxValue": high // 100},
        }
    return jsonld


def scrape_greenhouse_job(url: str) -> dict:
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=15)
        on_greenhouse = resp.ok and re.search(r"greenhouse\.io/[^/]+/jobs/\d+", resp.url)
    except requests.RequestException:
        on_greenhouse = False

    if on_greenhouse:
        soup = BeautifulSoup(resp.text, "html.parser")
        jsonld = _extract_jsonld(soup)
    else:
        # Redirected to the company's board or its own careers site (which may
        # block us). That can mean closed, or just that the company hosts its
        # postings itself.
        jsonld = _greenhouse_api_job(url)
        if not jsonld:
            return {}
        soup = BeautifulSoup(jsonld.get("description", ""), "html.parser")
    # A genuine board page shows "Current openings at <company>" as a visible
    # heading. Greenhouse's Remix app also embeds that phrase in a <script> data
    # blob on every real job page, so match visible text only — otherwise every
    # live posting gets dropped as if it were a board page.
    if any(
        node.parent.name not in ("script", "style")
        for node in soup.find_all(string=re.compile(r"Current openings at", re.IGNORECASE))
    ):
        return _skip("page is the company's job board, not a posting")

    # Title
    title = ""
    if jsonld.get("title"):
        title = jsonld["title"].strip()
    else:
        for sel in ["h1.app-title", "h2.job-title", "h1", "h2"]:
            tag = soup.select_one(sel)
            if tag:
                title = tag.get_text(strip=True)
                break

    # Company
    company = ""
    org = jsonld.get("hiringOrganization", {})
    if isinstance(org, dict) and org.get("name"):
        company = org["name"].strip()
    else:
        m = re.search(r"boards\.greenhouse\.io/([^/]+)", url)
        if m:
            company = m.group(1).replace("-", " ").replace("_", " ").title()

    # Location. Greenhouse has no workplace label; the location or title says.
    locations = _jsonld_locations(jsonld)
    if not locations:
        for sel in [".location", "p.location", ".job__location", "[class*='location']"]:
            tag = soup.select_one(sel)
            if tag:
                locations = [tag.get_text(strip=True)]
                break
    labelled_remote = _labelled_remote("", title)
    if not any(_region(part) for part in _segments(locations)):
        # Some boards put only "Hybrid" there and the city in the description
        label = soup.find(string=re.compile(r"\bAvailable Locations?:", re.IGNORECASE))
        block = label.find_parent(["p", "li", "div"]) if label else None
        if block:
            text = re.sub(r"^.*?Available Locations?:", "", block.get_text(" ", strip=True), flags=re.IGNORECASE)
            locations.append(text.strip()[:200])

    if not _passes_location(locations, labelled_remote):
        return {}
    salary = _extract_salary(soup, jsonld)

    # Description
    description = ""
    if jsonld.get("description"):
        description = BeautifulSoup(jsonld["description"], "html.parser").get_text(" ", strip=True)
    else:
        for sel in ["#content", ".job__description", "[class*='job-description']", "article", "main"]:
            tag = soup.select_one(sel)
            if tag:
                text = tag.get_text(" ", strip=True)
                if len(text) > 200:
                    description = text
                    break

    return {
        "title": title,
        "company": company,
        "location": _join_locations(locations),
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Lever scraper (server-rendered — requests only)
# ---------------------------------------------------------------------------

def scrape_lever_job(url: str) -> dict:
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return {}

    # Closed/missing postings redirect off the individual-job URL pattern —
    # either to the company's job list (no uuid) or off Lever entirely.
    if not _UUID_RE.search(resp.url):
        return {}

    soup = BeautifulSoup(resp.text, "html.parser")
    jsonld = _extract_jsonld(soup)

    # Title
    title = ""
    if jsonld.get("title"):
        title = jsonld["title"].strip()
    else:
        for sel in ['h2[data-qa="posting-name"]', ".posting-headline h2", "h2", "h1"]:
            tag = soup.select_one(sel)
            if tag:
                title = tag.get_text(strip=True)
                break

    # Company
    company = ""
    org = jsonld.get("hiringOrganization", {})
    if isinstance(org, dict) and org.get("name"):
        company = org["name"].strip()
    else:
        m = re.search(r"jobs\.lever\.co/([^/]+)", url)
        if m:
            company = m.group(1).replace("-", " ").replace("_", " ").title()

    # Location
    locations = _jsonld_locations(jsonld)
    if not locations:
        for sel in ['.posting-categories .location', '[data-qa="posting-location"]', "[class*='location']"]:
            tag = soup.select_one(sel)
            if tag:
                locations = [tag.get_text(strip=True)]
                break
    label = soup.select_one(".posting-categories .workplaceTypes")
    labelled_remote = _labelled_remote(label.get_text(strip=True) if label else "", title)

    if not _passes_location(locations, labelled_remote):
        return {}
    salary = _extract_salary(soup, jsonld)

    # Description — JSON-LD carries the full posting; Lever's current markup
    # splits the body across [data-qa="job-description"] and closing sections,
    # and no longer uses the .posting-description class.
    description = ""
    if jsonld.get("description"):
        description = BeautifulSoup(jsonld["description"], "html.parser").get_text(" ", strip=True)
    else:
        for sel in ['[data-qa="job-description"]', ".posting-description", '[data-qa="posting-description"]', ".posting-page", "main"]:
            tag = soup.select_one(sel)
            if tag:
                text = tag.get_text(" ", strip=True)
                if len(text) > 200:
                    description = text
                    break

    return {
        "title": title,
        "company": company,
        "location": _join_locations(locations),
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Workday scraper (SPA — requires Playwright)
# ---------------------------------------------------------------------------

def scrape_workday_job(page: Page, url: str) -> dict:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeoutError:
        pass
    except Exception:
        return {}

    # Closed/missing postings redirect off the individual-job URL pattern —
    # back to the board root or search page (no /job/ segment).
    if not re.search(r"myworkdayjobs\.com/[^?#]+/job/", page.url):
        return {}

    for selector in [
        '[data-automation-id="jobPostingHeader"]',
        '[data-automation-id="jobPostingPage"]',
        "h1",
    ]:
        try:
            page.wait_for_selector(selector, timeout=10000)
            break
        except PlaywrightTimeoutError:
            continue

    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass

    soup = BeautifulSoup(page.content(), "html.parser")
    # Workday is an SPA, so removed postings keep the /job/ URL and render an
    # error message instead ("The page you are looking for doesn't exist." /
    # "no longer available")
    if soup.find(string=re.compile(
        r"(job (is )?(not available|no longer available)"
        r"|page you are looking for do(es)?n.t exist)", re.IGNORECASE)):
        return {}
    jsonld = _extract_jsonld(soup)

    # Title
    title = ""
    if jsonld.get("title"):
        title = jsonld["title"].strip()
    else:
        tag = soup.select_one('[data-automation-id="jobPostingHeader"]') or soup.find("h1")
        if tag:
            title = tag.get_text(strip=True)

    # Company
    company = ""
    org = jsonld.get("hiringOrganization", {})
    if isinstance(org, dict) and org.get("name"):
        company = org["name"].strip()
    else:
        m = re.search(r"https?://([^./]+)\.wd\d+\.myworkdayjobs\.com", url)
        if m:
            company = m.group(1).replace("-", " ").replace("_", " ").title()

    # Location. JSON-LD names only the primary site; the page lists them all.
    def field(name: str) -> list[str]:
        tag = soup.select_one(f'[data-automation-id="{name}"]')
        return [dd.get_text(" ", strip=True) for dd in tag.find_all("dd")] if tag else []

    listed = field("locations")
    locations = _with_jsonld(listed, jsonld) if listed else _page_locations(soup, jsonld)
    labelled_remote = _labelled_remote(" ".join(field("remoteType")), title)

    if not _passes_location(locations, labelled_remote):
        return {}
    salary = _extract_salary(soup, jsonld)

    # Description
    description = ""
    tag = soup.select_one('[data-automation-id="jobPostingDescription"]')
    if tag:
        description = tag.get_text(" ", strip=True)
    else:
        description = _ashby_description(soup, jsonld)

    return {
        "title": title,
        "company": company,
        "location": _join_locations(locations),
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Rippling scraper (SPA — requires Playwright)
# ---------------------------------------------------------------------------

def scrape_rippling_job(page: Page, url: str) -> dict:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeoutError:
        pass
    except Exception:
        return {}

    # Closed/missing postings redirect off the individual-job URL pattern —
    # to the board's job list (no uuid) or off Rippling entirely.
    if not _UUID_RE.search(page.url):
        return {}

    for selector in ["h1", "[class*='job-title']", "[class*='JobTitle']"]:
        try:
            page.wait_for_selector(selector, timeout=10000)
            break
        except PlaywrightTimeoutError:
            continue

    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass

    soup = BeautifulSoup(page.content(), "html.parser")
    if soup.find(string=re.compile(r"(job not found|no longer accepting applications)", re.IGNORECASE)):
        return {}

    job = _rippling_from_next_data(soup)
    if job:
        if not _passes_location(job.pop("locations"), _labelled_remote("", job["title"])):
            return {}
        return job

    jsonld = _extract_jsonld(soup)

    title = _ashby_title(soup, jsonld)

    # Company
    company = ""
    org = jsonld.get("hiringOrganization", {})
    if isinstance(org, dict) and org.get("name"):
        company = org["name"].strip()
    else:
        og = soup.find("meta", property="og:site_name")
        if og and og.get("content"):
            company = og["content"].strip()
        else:
            m = re.search(r"ats\.rippling\.com/([^/]+)", url)
            if m:
                company = m.group(1).replace("-", " ").replace("_", " ").title()

    locations = _page_locations(soup, jsonld)
    labelled_remote = _labelled_remote("", title)
    if not _passes_location(locations, labelled_remote):
        return {}
    salary = _extract_salary(soup, jsonld)
    description = _ashby_description(soup, jsonld)

    return {
        "title": title,
        "company": company,
        "location": _join_locations(locations),
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


def _rippling_from_next_data(soup: BeautifulSoup) -> dict:
    """Read the posting from Rippling's embedded Next.js data blob.

    Rippling pages carry no JSON-LD; og:site_name is "Rippling Recruiting" and
    og:title appends " | <company>", so the HTML fallbacks get company, title
    and location wrong. The __NEXT_DATA__ blob has clean fields. Returns {} when
    the blob is missing or isn't a job post (e.g. a board page).
    """
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return {}
    try:
        data = json.loads(tag.string)
    except json.JSONDecodeError:
        return {}
    props = data.get("props") if isinstance(data, dict) else None
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    api = page_props.get("apiData") if isinstance(page_props, dict) else None
    post = api.get("jobPost") if isinstance(api, dict) else None
    if not isinstance(post, dict) or not post.get("name"):
        return {}

    locations = [loc for loc in (post.get("workLocations") or []) if isinstance(loc, str)]

    pay_ranges = [p for p in (post.get("payRangeDetails") or []) if isinstance(p, dict)]
    # No overall label. Locations read "Remote (...)" or "Hybrid (...)", and a
    # pay range marked remote covers that range only, not the whole job.
    labelled_remote = _labelled_remote("", str(post["name"]))

    salary = ""
    for p in pay_ranges:
        lo, hi = p.get("rangeStart"), p.get("rangeEnd")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            unit = p.get("frequency") or ""
            salary = f"${lo:,.0f} – ${hi:,.0f} {p.get('currency') or 'USD'} {unit}".strip()
            break

    desc = post.get("description")
    # description is {"company": html, "role": html}; role first so the
    # 5000-char cap trims the company blurb rather than the job itself.
    if isinstance(desc, dict):
        parts = [desc.get("role"), desc.get("company")] + [
            v for k, v in desc.items() if k not in ("role", "company")
        ]
    else:
        parts = [desc]
    description = " ".join(
        BeautifulSoup(part, "html.parser").get_text(" ", strip=True)
        for part in parts if isinstance(part, str) and part
    )

    return {
        "title": str(post["name"]).strip(),
        "company": str(post.get("companyName") or "").strip(),
        "location": _join_locations(locations),
        "locations": locations,  # untruncated, for the location check
        "remote": _remote_column(labelled_remote, locations),
        "salary": salary,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def scrape_job(browser_page: Page, url: str) -> dict:
    if "jobs.ashbyhq.com" in url:
        job = scrape_ashby_job(browser_page, url)
    elif "greenhouse.io" in url:
        job = scrape_greenhouse_job(url)
    elif "jobs.lever.co" in url:
        job = scrape_lever_job(url)
    elif "myworkdayjobs.com" in url:
        job = scrape_workday_job(browser_page, url)
    elif "ats.rippling.com" in url:
        job = scrape_rippling_job(browser_page, url)
    else:
        job = {}
    # A posting with no extractable title is a dead/error page some check
    # above didn't recognize — never write it to the sheet.
    if job and not job.get("title"):
        return _skip("no title found (dead or error page)")
    return job


# ---------------------------------------------------------------------------
# LLM segmentation (Gemma via local Ollama)
# ---------------------------------------------------------------------------

SEGMENT_PROMPT = """\
You are screening job postings for a senior data person based in Oakland, CA.
Classify the posting below and return JSON with exactly these keys:

role_type — management vs individual contributor:
- "IC": pure individual-contributor role, no direct reports
- "Lead (IC-leaning)": lead/staff/principal or player-coach role that is primarily
  hands-on but might involve some management
- "Manager": people-management-first role
- "Unclear": the posting doesn't say

salary_lower / salary_upper — the annual base salary range in USD, from the
salary field or any pay range in the description, as plain integers with no
currency symbols or commas (e.g. "230000" and "285000"):
- when a single figure is stated, use it for both
- convert hourly/monthly figures to annual equivalents
- use "" for both when no pay information is stated

office_days — required in-office days per week:
- "Fully remote" if no office attendance is required
- "1"–"5" when a specific count is stated (e.g. "3" for 3 days/week hybrid)
- "Hybrid (unspecified)" when hybrid but no count is given
- "Unknown" when the posting doesn't say

commute — where the office is relative to Oakland, formatted "<bucket> — <city>"
(just the bucket when no city is stated):
- "Oakland": office in Oakland
- "Bike (Berkeley/Emeryville)": office in Berkeley or Emeryville
- "BART/Bus (SF)": office in San Francisco
- "Other Bay Area": elsewhere in the SF Bay Area
- "Out of area": outside the Bay Area
- "Remote/Unknown": fully remote or no location given

tooling — rate the data stack, formatted "<rating> — <tools>", where <tools> is a
comma-separated list copied word for word from the posting. Never list a tool the
posting doesn't mention:
- "Modern": stack centers on cloud warehouses and modern data pipeline,
  transformation, or notebook tools
- "Mixed": both modern and legacy tools
- "Legacy": mostly spreadsheets and older BI or reporting tools
- "Unknown": the posting names no tools

specialties — the role's main domain(s), semicolon-separated, e.g.
"Machine Learning; Product Analytics; BI; AI; Risk; Data Engineering;
Experimentation". Pick the closest match(es) or name the domain yourself.

Posting:
"""


# Set by check_llm() at startup; False means segmentation is skipped this run.
_llm_available = False


def check_llm() -> bool:
    """Confirm Ollama is reachable and serves LLM_MODEL. Prints why if not."""
    global _llm_available
    try:
        resp = requests.get(f"{OLLAMA_URL}/v1/models", timeout=5)
        resp.raise_for_status()
        body = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"Ollama not reachable at {OLLAMA_URL} ({e.__class__.__name__}) — "
              "segmentation columns will be left blank. Start it with `ollama serve`.")
        _llm_available = False
        return False
    models = body.get("data") if isinstance(body, dict) else None
    ids = {m.get("id") for m in models or [] if isinstance(m, dict)}
    # Ollama lists "gemma3:4b"; accept a bare name too, which means ":latest".
    wanted = {LLM_MODEL, f"{LLM_MODEL}:latest"}
    if not ids & wanted:
        print(f"Model {LLM_MODEL} isn't pulled in Ollama — segmentation columns "
              f"will be left blank. Run `ollama pull {LLM_MODEL}`.")
        _llm_available = False
        return False
    print(f"Segmenting with {LLM_MODEL} via Ollama at {OLLAMA_URL}.")
    _llm_available = True
    return True


def _names_tool(tool: str, text: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(tool)}(?!\w)", text, re.IGNORECASE))


def _checked_tooling(tooling: str, text: str) -> str:
    """Drop tools the model listed that the posting never names.

    Small models invent them. A rating with no real tool behind it is a guess
    too, so it becomes "Unknown".
    """
    rating, _, listed = tooling.partition("—")
    tools = []
    for item in re.split(r"[,;]", listed):
        item = item.strip(" .")
        # "AWS and dbt" or "TypeScript/JavaScript", unless named that way ("CI/CD")
        parts = [item] if _names_tool(item, text) else re.split(r"/|\band\b|[()]", item)
        tools += [p.strip() for p in parts if p.strip() and _names_tool(p.strip(), text)]
    tools += [
        t for t in STACK_TOOLS
        if re.search(rf"\b{re.escape(t)}\b", text) and not any(_names_tool(t, named) for named in tools)
    ]
    unique = list({t.lower(): t for t in reversed(tools)}.values())[::-1]
    return f"{rating.strip() or 'Unknown'} — {', '.join(unique)}" if unique else "Unknown"


def segment_job(job: dict) -> dict:
    """Classify a scraped job into the segmentation columns via a local Ollama model."""
    global _llm_available
    if not _llm_available:
        return {}

    posting = json.dumps({
        "title": job.get("title", ""),
        "company": job.get("company", ""),
        "location": job.get("location", ""),
        "remote": job.get("remote", ""),
        "salary": job.get("salary", ""),
        "description": job.get("description", "")[:DESCRIPTION_LIMIT],
    })
    payload = {
        "model": LLM_MODEL,
        # Gemma has no system role — the whole instruction goes in the user turn.
        "messages": [{"role": "user", "content": SEGMENT_PROMPT + posting}],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    }

    data = {}
    try:
        resp = requests.post(LLM_CHAT_URL, json=payload, timeout=LLM_TIMEOUT_SECONDS)
        resp.raise_for_status()
        body = resp.json()
        text = body["choices"][0]["message"]["content"]
        if not text:
            # An empty completion is a failure, not a crash.
            raise ValueError("empty completion content")
        # Gemma occasionally wraps JSON in ```json fences — strip them.
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        data = json.loads(text)
    except requests.ConnectionError:
        # Ollama went away mid-run: stop trying rather than fail on every row.
        print(f"    Lost connection to Ollama at {OLLAMA_URL}; skipping "
              "segmentation for the rest of this run.")
        _llm_available = False
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as e:
        # json.JSONDecodeError is a subclass of ValueError, so it's covered.
        print(f"    Segmentation failed: {e}")

    # A provider that ignores response_format can return valid non-object JSON
    # (an array or scalar); fall back to blank columns rather than crashing.
    if not isinstance(data, dict):
        data = {}
    out = {field: str(data.get(field, "")) for field in SEGMENT_FIELDS}
    # The model sometimes answers "Unknown" despite the schema — keep the
    # salary columns strictly numeric or blank.
    for field in ("salary_lower", "salary_upper"):
        out[field] = re.sub(r"\D", "", out[field])
    if out["tooling"]:
        out["tooling"] = _checked_tooling(out["tooling"], f"{job.get('title', '')}\n{job.get('description', '')}")
    return out


# ---------------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------------

def get_sheet(sheet_id: str):
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(sheet_id)
    try:
        worksheet = spreadsheet.worksheet("Jobs")
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title="Jobs", rows=1000, cols=len(SHEET_HEADERS))
    return worksheet


def load_seen_jobs(spreadsheet, current_urls: set[str]):
    """Return (Seen Jobs tab, keys of all jobs ever saved).

    Jobs in the main tab that aren't recorded yet are added, so deleting a row
    from Jobs later never brings that posting back.
    """
    try:
        worksheet = spreadsheet.worksheet(SEEN_WORKSHEET)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=SEEN_WORKSHEET, rows=1000, cols=len(SEEN_HEADERS))
        worksheet.append_row(SEEN_HEADERS)
    seen = {job_key(row[0]) for row in _rows_below_header(worksheet, SEEN_HEADERS) if row and row[0]}
    # Hand-edited rows can hold non-links in the URL column; ignore those.
    missing = {
        job_key(u): u for u in current_urls
        if is_valid_job_url(u) and job_key(u) not in seen
    }
    if missing:
        worksheet.append_rows([[u] for u in missing.values()])
    return worksheet, seen | set(missing)


def append_row_with_retry(worksheet, row: list, attempts: int = 3) -> bool:
    """Append one row, retrying on transient API/network errors.

    Long scrape runs leave the Sheets connection idle for many minutes, and the
    first write afterwards can hit a connection reset.
    """
    # USER_ENTERED runs text starting with these as a formula. A leading
    # apostrophe makes Sheets store scraped text as plain text instead.
    row = [f"'{v}" if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v for v in row]
    for attempt in range(attempts):
        try:
            worksheet.append_rows([row], value_input_option="USER_ENTERED")
            return True
        except (requests.RequestException, gspread.exceptions.APIError, ConnectionError) as e:
            if attempt == attempts - 1:
                print(f"    Sheet write failed after {attempts} attempts: {e}")
                return False
            time.sleep(5 * (attempt + 1))
    return False


def ensure_headers(worksheet) -> set[str]:
    # Sheets created before the segmentation columns existed have a narrower grid
    if worksheet.col_count < len(SHEET_HEADERS):
        worksheet.resize(cols=len(SHEET_HEADERS))
    existing = worksheet.get_all_values()
    if not existing:
        worksheet.append_row(SHEET_HEADERS)
        return set()
    if existing[0] != SHEET_HEADERS:
        worksheet.update("A1", [SHEET_HEADERS])
    url_col = SHEET_HEADERS.index("URL")
    return {row[url_col] for row in existing[1:] if len(row) > url_col and row[url_col]}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Search Ashby, Greenhouse, Lever, Workday, and Rippling job postings and append new results to a Google Sheet."
    )
    parser.add_argument(
        "--mode",
        choices=["full", "incremental", "smoke", "tracked"],
        default="incremental",
        help=(
            "full: past-year freshness, all search terms and ATS sites (broadest, slowest); "
            "incremental: past-week freshness, all search terms and ATS sites (default, for scheduled runs); "
            "smoke: past-day freshness, first search term and first ATS site only, 1 page "
            "(fast end-to-end test of search -> scrape -> sheet write); "
            "tracked: only the companies in the sheet's Tracked Companies tab, no Google searches"
        ),
    )
    parser.add_argument(
        "--title",
        action="append",
        help=(
            "Job title to search for; repeatable, e.g. --title \"head of data\" "
            "--title \"director of analytics\". Defaults to "
            f"{DEFAULT_SEARCH_TERMS!r} if omitted."
        ),
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=DEFAULT_PAGES,
        help=(
            "Google result pages (about 10 results each) per title and ATS site. "
            "Each page costs one SerpApi search. Default %(default)s; smoke always uses 1."
        ),
    )
    args = parser.parse_args()
    if args.pages < 1:
        parser.error("--pages must be at least 1")
    return args


def main():
    from datetime import date

    args = parse_args()
    freshness = MODE_FRESHNESS[args.mode]
    title_terms = args.title if args.title else DEFAULT_SEARCH_TERMS
    search_terms = title_terms[:1] if args.mode == "smoke" else title_terms
    ats_domains = list(ATS_SITES)[:1] if args.mode == "smoke" else list(ATS_SITES)
    if args.mode == "tracked":
        search_terms = []
    max_pages = 1 if args.mode == "smoke" or DEBUG else args.pages

    print(f"Mode: {args.mode} (freshness={freshness or 'none'})")
    search_problem = ""
    if search_terms:
        try:
            check_search_quota(len(search_terms) * len(ats_domains) * max_pages)
        except SearchError as e:
            if args.mode == "smoke":
                sys.exit(str(e))
            # Tracked companies don't need SerpApi, so still check those.
            search_problem = f"Google searches were skipped: {e}"
            print(search_problem)
            search_terms = []
    check_llm()
    print("Connecting to Google Sheet...")
    worksheet = get_sheet(SHEET_ID)
    existing_urls = ensure_headers(worksheet)
    print(f"Sheet has {len(existing_urls)} existing job(s).")

    # Collect new URLs across all (search term × ATS site) combos, deduped
    new_urls: list[str] = []
    seen_sheet, seen = load_seen_jobs(worksheet.spreadsheet, existing_urls)
    failed_searches = 0
    failures_in_a_row = 0
    failed_boards = 0

    if args.mode != "smoke":
        print("Checking tracked companies...")
        for company, link in get_tracked_companies(worksheet.spreadsheet):
            try:
                postings = fetch_board_jobs(link)
            except SearchError as e:
                failed_boards += 1
                print(f"  {company}: failed: {e}")
                continue
            unsaved = [p for p in postings if job_key(p["url"]) not in seen]
            # Judge relevance from the feed, so unsuitable jobs aren't scraped every run.
            fresh = [p["url"] for p in unsaved if is_relevant(p, args.title or [])]
            if DEBUG:
                fresh = fresh[:DEBUG_LIMIT_PER_COMBO]
            seen.update(job_key(u) for u in fresh)
            new_urls.extend(fresh)
            print(f"  {company}: {len(postings)} open job(s), {len(unsaved)} not saved yet, "
                  f"{len(fresh)} of those relevant.")

    for term in search_terms:
        for domain in ats_domains:
            if failures_in_a_row >= MAX_FAILED_SEARCHES:
                break
            combo_count = 0
            query = f'site:{domain} "{term}"'
            for search_page in range(max_pages):
                if DEBUG and combo_count >= DEBUG_LIMIT_PER_COMBO:
                    break
                print(f'Searching: {query} (page {search_page + 1})...')
                try:
                    results, has_more = google_search(query, page=search_page, freshness=freshness)
                except SearchError as e:
                    # Keep going: jobs already found should still be scraped.
                    failed_searches += 1
                    failures_in_a_row += 1
                    print(f"  Search failed: {e}")
                    if failures_in_a_row >= MAX_FAILED_SEARCHES:
                        search_problem = "Google searches were stopped early after repeated failures."
                        print(search_problem)
                    break
                failures_in_a_row = 0
                print(f"  Got {len(results)} result(s). First URL: {results[0] if results else ''}")
                for result_url in results:
                    if DEBUG and combo_count >= DEBUG_LIMIT_PER_COMBO:
                        break
                    url = clean_job_url(result_url)
                    if is_valid_job_url(url) and job_key(url) not in seen:
                        seen.add(job_key(url))
                        new_urls.append(url)
                        combo_count += 1
                if not has_more:
                    break

    print(f"\nFound {len(new_urls)} new job URL(s) to scrape.")
    today = date.today().isoformat()
    appended = 0

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        browser_page = context.new_page()

        for i, url in enumerate(new_urls):
            ats = detect_ats(url)
            print(f"  [{ats}] Scraping: {url}")
            job = scrape_job(browser_page, url)
            if DEBUG and i == 0:
                print("\n--- DEBUG: first 2000 chars of rendered HTML ---")
                print(browser_page.content()[:2000])
                print("--- END DEBUG ---\n")
            if not job:
                continue
            if not is_relevant(job, args.title or []):
                print(f"    Skipped: not relevant ({job['title']})")
                continue
            segments = segment_job(job)
            row = [
                job.get("title", ""),
                job.get("company", ""),
                job.get("location", ""),
                job.get("remote", ""),
                job.get("salary", ""),
                url,
                today,
                ats,
                job.get("description", "")[:DESCRIPTION_LIMIT],
            ] + [segments.get(field, "") for field in SEGMENT_FIELDS]
            # Append immediately so a crash mid-run doesn't lose prior rows;
            # already-written rows are skipped by dedupe on the next run.
            if append_row_with_retry(worksheet, row):
                appended += 1
                append_row_with_retry(seen_sheet, [url])
                print(f"    Added to sheet ({appended} so far).")

        browser.close()

    if appended:
        print(f"Appended {appended} new job(s) to the sheet.")
    else:
        print("No new jobs to add.")
    if search_problem or failed_searches or failed_boards:
        sys.exit(
            f"{failed_searches} search(es) and {failed_boards} tracked company board(s) failed, "
            f"so this run may have missed jobs. {search_problem}".rstrip()
        )


if __name__ == "__main__":
    main()
