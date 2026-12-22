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

    if postings and "greenhouse" in host:
        # Some companies redirect Greenhouse postings to their own site, which
        # the scraper can't read. Say so once instead of skipping every job.
        try:
            final_host = urlsplit(requests.get(postings[0]["url"], headers=SCRAPE_HEADERS, timeout=30).url).netloc
        except requests.RequestException as e:
            raise SearchError(f"job board failed: {type(e).__name__}")
        if not final_host.endswith("greenhouse.io"):
            raise SearchError(f"jobs are hosted on {final_host}, which the scraper can't read")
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


NON_US_MARKERS = [
    "canada", "united kingdom", "uk", "england", "scotland", "wales", "ireland",
    "germany", "france", "spain", "portugal", "italy", "netherlands", "belgium",
    "switzerland", "sweden", "norway", "denmark", "finland", "poland", "austria",
    "india", "china", "japan", "singapore", "philippines", "australia",
    "new zealand", "mexico", "brazil", "argentina", "colombia", "chile",
    "emea", "apac", "latam", "europe", "asia",
]


def is_us_location(location: str) -> bool:
    """Best-effort check that a job's location is US-based (or unspecified)."""
    if not location:
        return True  # unknown — don't drop for lack of data
    loc = location.lower()
    if any(marker in loc for marker in ["united states", "usa", "u.s.a", "u.s."]):
        return True
    if any(re.search(rf"\b{re.escape(abbr)}\b", location) for abbr in STATE_ABBREVS):
        return True
    if any(state in loc for state in US_STATES):
        return True
    if any(marker in loc for marker in NON_US_MARKERS):
        return False
    return True  # ambiguous (e.g. just "Remote") — keep by default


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
    location_raw, remote = _ashby_location_remote(soup, jsonld)
    if not is_us_location(location_raw):
        return _skip(f"non-US location ({location_raw})")
    salary = _extract_salary(soup, jsonld)
    description = _ashby_description(soup, jsonld)

    return {
        "title": title,
        "company": company,
        "location": location_raw,
        "remote": remote,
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


def _ashby_location_remote(soup: BeautifulSoup, jsonld: dict) -> tuple[str, str]:
    location_text = ""

    jl = jsonld.get("jobLocation", {})
    if isinstance(jl, dict):
        addr = jl.get("address", {})
        if isinstance(addr, dict):
            parts = [addr.get("addressLocality", ""), addr.get("addressRegion", ""), addr.get("addressCountry", "")]
            location_text = ", ".join(p for p in parts if p)
    elif isinstance(jl, list) and jl:
        addr = jl[0].get("address", {})
        parts = [addr.get("addressLocality", ""), addr.get("addressRegion", "")]
        location_text = ", ".join(p for p in parts if p)

    if not location_text:
        alr = jsonld.get("applicantLocationRequirements")
        if alr:
            if isinstance(alr, list):
                alr = alr[0]
            location_text = alr.get("name", "") if isinstance(alr, dict) else str(alr)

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
        body_text = soup.get_text(" ", strip=True)
        for pattern in [r"Location[:\s]+([^\n•|·]{3,80})", r"(Remote[\w\s,\-]{0,60})"]:
            m = re.search(pattern, body_text, re.IGNORECASE)
            if m:
                location_text = m.group(1).strip()
                break

    is_remote_type = jsonld.get("jobLocationType", "") == "TELECOMMUTE"
    remote_in_text = bool(re.search(r"\bremote\b", location_text, re.IGNORECASE))
    remote = "Yes" if (is_remote_type or remote_in_text) else "No"
    return location_text[:200], remote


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

def scrape_greenhouse_job(url: str) -> dict:
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return {}

    # Closed/missing postings redirect off the individual-job URL pattern —
    # either to the company board (?error=true, bare company root) or
    # entirely off Greenhouse to the company's own careers page.
    if not re.search(r"greenhouse\.io/[^/]+/jobs/\d+", resp.url):
        return {}

    soup = BeautifulSoup(resp.text, "html.parser")
    jsonld = _extract_jsonld(soup)
    # A genuine board page shows "Current openings at <company>" as a visible
    # heading. Greenhouse's Remix app also embeds that phrase in a <script> data
    # blob on every real job page, so match visible text only — otherwise every
    # live posting gets dropped as if it were a board page.
    if any(
        node.parent.name not in ("script", "style")
        for node in soup.find_all(string=re.compile(r"Current openings at", re.IGNORECASE))
    ):
        return {}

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

    # Location
    location_raw = ""
    if jsonld.get("jobLocation"):
        location_raw, remote = _ashby_location_remote(soup, jsonld)
    else:
        for sel in [".location", "p.location", ".job__location", "[class*='location']"]:
            tag = soup.select_one(sel)
            if tag:
                location_raw = tag.get_text(strip=True)
                break
        remote = "Yes" if re.search(r"\bremote\b", location_raw, re.IGNORECASE) else "No"

    if not is_us_location(location_raw):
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
        "location": location_raw,
        "remote": remote,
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
    location_raw = ""
    if jsonld.get("jobLocation"):
        location_raw, remote = _ashby_location_remote(soup, jsonld)
    else:
        for sel in ['.posting-categories .location', '[data-qa="posting-location"]', "[class*='location']"]:
            tag = soup.select_one(sel)
            if tag:
                location_raw = tag.get_text(strip=True)
                break
        remote = "Yes" if re.search(r"\bremote\b", location_raw, re.IGNORECASE) else "No"

    if not is_us_location(location_raw):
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
        "location": location_raw,
        "remote": remote,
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

    # Location
    location_raw, remote = _ashby_location_remote(soup, jsonld)
    if not location_raw:
        tag = soup.select_one('[data-automation-id="locations"]')
        if tag:
            location_raw = tag.get_text(" ", strip=True)[:200]
            if re.search(r"\bremote\b", location_raw, re.IGNORECASE):
                remote = "Yes"

    if not is_us_location(location_raw):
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
        "location": location_raw,
        "remote": remote,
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
        if not is_us_location(job["location"]):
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

    location_raw, remote = _ashby_location_remote(soup, jsonld)
    if not is_us_location(location_raw):
        return {}
    salary = _extract_salary(soup, jsonld)
    description = _ashby_description(soup, jsonld)

    return {
        "title": title,
        "company": company,
        "location": location_raw,
        "remote": remote,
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
    location = "; ".join(locations)[:200]

    pay_ranges = [p for p in (post.get("payRangeDetails") or []) if isinstance(p, dict)]
    remote = "Yes" if (
        re.search(r"\bremote\b", location, re.IGNORECASE)
        or any(p.get("isRemote") for p in pay_ranges)
    ) else "No"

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
        "location": location,
        "remote": remote,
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

tooling — rate the data stack, formatted "<rating> — <tools named in posting>"
(just the rating when no tools are named):
- "Modern": stack centers on tools like Fivetran, dbt, Snowflake, Hex, BigQuery,
  Databricks, Airflow, or similar modern data platforms
- "Mixed": both modern and legacy tools
- "Legacy": mostly older tools like Tableau, Excel, SSIS, SSRS
- "Unknown": no tools named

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
