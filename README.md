# job-scraper

Searches Ashby, Greenhouse, Lever, Workday, and Rippling job postings on Google (through [SerpApi](https://serpapi.com)), scrapes each posting for details, and appends new results to a Google Sheet.

## How it works

1. **Search** — for each (search term × ATS site) combination, queries Google through SerpApi with a `site:` filter (e.g. `site:jobs.ashbyhq.com "head of data"`).
   - It also reads the full job board of every company in the sheet's `Tracked Companies` tab (see [Tracked companies](#tracked-companies)).
2. **Validate & dedupe** — filters results down to URLs that match each platform's individual-job-posting pattern, strips tracking parameters, then drops any job already saved, including ones since deleted from the sheet.
3. **Scrape** — for each new URL, extracts title, company, location, remote status, salary, and description:
   - **Ashby**, **Workday**, and **Rippling** postings are JavaScript apps, so these are rendered with Playwright (headless Chromium) before parsing.
   - **Greenhouse** and **Lever** postings are server-rendered, so these are fetched directly with `requests` + BeautifulSoup.
   - Only jobs in California, or remote within the US, are kept (see [Location filter](#location-filter)).
   - Jobs that don't look relevant are skipped (see [Relevance](#relevance)).
4. **Segment** — if [Ollama](https://ollama.com) is running locally with the model pulled, each scraped posting is classified by Gemma (open-weight, run on your own machine — free, nothing sent to a third party) into fit columns: management vs IC, salary range (lower/upper), office days, commute from Oakland, tooling modernity, and specialties. Without Ollama these columns are left blank.
5. **Write** — appends new rows to the `Jobs` worksheet in the target Google Sheet.

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Get a SerpApi key

Sign up at [serpapi.com](https://serpapi.com) and copy the API key from the dashboard. The free plan includes 250 searches a month; see [`--pages`](#--pages) for how many a run uses.

### 3. Create a Google Cloud service account

1. In the [Google Cloud Console](https://console.cloud.google.com), create (or reuse) a project and enable the **Google Sheets API**.
2. Create a service account, then create a JSON key for it and download it.
3. Save the key as `credentials.json` in the project root (already gitignored), or point `GOOGLE_APPLICATION_CREDENTIALS` at wherever you saved it.
4. Open the target Google Sheet and **share it** with the service account's email address (found in the JSON key as `client_email`), with Editor access.

### 4. Set environment variables

| Variable | Required | Description |
|---|---|---|
| `SERPAPI_API_KEY` | Yes | SerpApi key from step 2. |
| `GOOGLE_SHEET_ID` | Yes | The ID from the target sheet's URL (`.../spreadsheets/d/<THIS_PART>/edit`). |
| `GOOGLE_APPLICATION_CREDENTIALS` | No | Path to the service account key, if not `credentials.json` in the project root. |
| `LLM_MODEL` | No | Ollama model for the [LLM segmentation columns](#llm-segmentation). Default `gemma3:4b`. |
| `OLLAMA_URL` | No | Where Ollama listens. Default `http://localhost:11434`. |
| `DEBUG` | No | See [DEBUG mode](#debug-mode). |

These can go in a `.env` file in the repo root — the script loads it automatically at startup, so there's no need to `source` it first. Real environment variables take precedence over `.env` values.

## Usage

```bash
python3 job_scraper.py --mode <full|incremental|smoke|tracked> [--title "..."] [--pages N]
```

### `--mode`

| Mode | Freshness | Search scope | Use for |
|---|---|---|---|
| `full` | past year | all search terms × all ATS sites | occasional broad sweeps to backfill or catch anything missed |
| `incremental` (default) | past week | all search terms × all ATS sites | normal scheduled runs |
| `smoke` | past day | first search term × first ATS site only, 1 page | fast sanity check that search → scrape → sheet-write still works end to end |
| `tracked` | any open job | companies in the `Tracked Companies` tab only | checking those companies without using any SerpApi searches |

### `--title`

Job title to search for. Repeatable — pass it more than once to search multiple titles in a single run:

```bash
python3 job_scraper.py --title "head of data" --title "director of analytics"
```

If `--title` is omitted entirely, the search defaults to `["head of data", "lead data scientist", "staff data scientist", "director of analytics", "ai product owner", "ai product manager"]`. With `--mode smoke`, only the first title is used regardless of how many are supplied (whether from `--title` or the default), since smoke mode is meant to stay fast.

### `--pages`

Google result pages (about 10 results each) to read per title and ATS site; default 1. Each page costs one SerpApi search, so a run uses up to titles × 6 site domains × pages: 36 for the six default titles. The script checks the remaining quota first and skips the Google searches if they might not fit; tracked companies are still checked. Smoke mode uses 1 search.

Examples:

```bash
# Normal scheduled run (default titles plus tracked companies)
python3 job_scraper.py

# Search multiple titles in one run
python3 job_scraper.py --title "head of data" --title "lead data scientist"

# Quick check that everything's still wired up correctly
python3 job_scraper.py --mode smoke

# Broad sweep across the full past year
python3 job_scraper.py --mode full
```

## Location filter

| Posting | Result |
|---|---|
| Any of its locations is in California, on-site or not | kept |
| Remote and open to the US: `Remote`, `US - Remote`, or a US location on a posting labelled remote | kept |
| On-site or hybrid elsewhere in the US | skipped |
| Outside the US, including remote jobs limited to another country or region | skipped |
| Location missing, unrecognized, or just `United States` | kept, and logged as `Kept, check by hand` |

Every skip is logged with its reason. Remote status comes from the site's own workplace label, or from the title or location text where there is none (Greenhouse, Rippling). A job limited to residents of another US state (`Remote - TX`) is still kept.

The place lists (`_FOREIGN_PLACES`, `_CALIFORNIA_CITIES`, `_OTHER_US_PLACES`) are in `job_scraper.py`. After changing them, run `python3 -m unittest test_locations`.

## Relevance

A scraped job is kept if any of these is true:
- its title contains a keyword: data, analytics, AI, ML, machine learning, artificial intelligence, GenAI, LLM, BI, or business intelligence ("data center" and "data entry" don't count);
- its title contains a phrase passed with `--title`;
- its full description names at least two stack tools: dbt, Snowflake, Hex, Fivetran, BigQuery, Looker, Databricks, Airflow, Redshift, or Tableau.

Edit `TITLE_KEYWORDS_RE`, `STACK_TOOLS`, and `MIN_STACK_TOOLS` in `job_scraper.py` to change this. Skipped search results are listed in the run output; for tracked companies it shows how many jobs were relevant.

To dismiss a job for good, delete its row from `Jobs`. The `Seen Jobs` tab remembers every saved posting, so it won't be added again. To allow one back, delete it from both tabs.

## Tracked companies

Google doesn't surface every posting. For companies you specifically care about, add a row to the `Tracked Companies` tab in the Google Sheet (created on the first run that needs it):

| Company | Job Board Link |
|---|---|
| Example Co | `https://jobs.lever.co/example` |

The link can be the company's Ashby, Greenhouse, or Lever board, or any posting on it. Every `full`, `incremental`, and `tracked` run reads the board's public feed and adds all open jobs that pass the location and relevance checks, whatever the posting date. This uses no SerpApi searches. Workday and Rippling boards can't be tracked yet. Neither can Greenhouse companies that redirect postings to their own website; the run says so when it finds one.

## Output schema

Each row appended to the `Jobs` worksheet has these columns:

| Column | Description |
|---|---|
| Title | Job title |
| Company | Employer name |
| Location | Location text as scraped; if there are several, California ones come first |
| Remote | `Yes` only if the posting is labelled remote; hybrid jobs are `No` |
| Salary | Extracted from structured data or free text, if present |
| URL | Canonical job posting URL — used as the dedup key against existing rows |
| Date Found | Date the scraper found the posting (`YYYY-MM-DD`) |
| ATS | `Ashby`, `Greenhouse`, `Lever`, `Workday`, or `Rippling` |
| Job Description | Scraped description text, truncated to 5000 characters |
| Role Type | `IC`, `Lead (IC-leaning)`, `Manager`, or `Unclear` |
| Salary Lower | Bottom of the stated annual base range in USD as a plain number (e.g. `230000`); blank when no pay info |
| Salary Upper | Top of the stated annual base range; equals Salary Lower when a single figure is given |
| Office Days | `Fully remote`, a days-per-week count (`1`–`5`), `Hybrid (unspecified)`, or `Unknown` |
| Commute | Commute bucket from Oakland plus the office city, e.g. `BART/Bus (SF) — San Francisco`, `Bike (Berkeley/Emeryville)`, `Remote/Unknown` |
| Tooling | Stack rating plus the tools named, e.g. `Modern — dbt, Snowflake, Hex`; `Mixed`, `Legacy`, or `Unknown` |
| Specialties | Semicolon-separated domains, e.g. `Product Analytics; BI` |

## LLM segmentation

The last seven columns are produced by a single Gemma call per posting (`gemma3:4b` by default, an open-weight model run locally by [Ollama](https://ollama.com)), requested in JSON mode. The prompt encodes the screening rubric — IC-leaning roles over people management, a normalized numeric salary range, commute buckets relative to Oakland (bike distance to Berkeley/Emeryville, BART to SF), a modern-stack rating anchored on Fivetran/dbt/Snowflake/Hex, and a specialty label. Edit `SEGMENT_PROMPT` in `job_scraper.py` to change the rubric.

Segmentation is best-effort: if Ollama isn't running, the model isn't pulled, or a call fails, the row is still written with those columns blank. The script checks Ollama once at startup and says which of these it found.

### Local model setup

Segmentation runs entirely on your machine through [Ollama](https://ollama.com), so there is no API key, account or bill.

```bash
brew install ollama
ollama serve            # leave running (or launch the Ollama app)
ollama pull gemma3:4b   # ~3 GB, one time
```

Heads-up: the Homebrew `ollama` formula installs Homebrew Python as a dependency, which puts a new `python3` ahead of the one you installed `requirements.txt` into. If `python3 job_scraper.py` then fails with `ModuleNotFoundError`, either run the scraper with `/usr/bin/python3`, or reinstall the dependencies under the new Python (`python3 -m pip install -r requirements.txt && python3 -m playwright install chromium`). Installing the Ollama app from [ollama.com/download](https://ollama.com/download) instead of Homebrew avoids this.

`gemma3:4b` runs comfortably on a 16 GB Apple Silicon Mac at a few seconds per posting. With more RAM, `LLM_MODEL=gemma3:12b` (~8 GB) gives better judgments on the fuzzier columns.

## DEBUG mode

Set `DEBUG=1` to:
- Cap results collected per (search term × ATS site) combination to `DEBUG_LIMIT_PER_COMBO` (3 by default).
- Limit each combo to a single search page.
- Print the first 2000 characters of the rendered HTML for the first scraped job, useful when a scraper's selectors stop matching.

## Known limitations

- Only Ashby, Greenhouse, Lever, Workday, and Rippling are supported — other ATS platforms aren't recognized.
- The [location filter](#location-filter) is heuristic, not geocoding: it matches location text against built-in place lists, so a place missing from them counts as unknown.
- The past-day/week/year filter uses Google's own date for a page, which can be later than the posting date, so `incremental` runs also surface some older postings.
- ATS sites are a hardcoded list in the script, not yet exposed as a CLI argument (search terms are, via `--title`).
