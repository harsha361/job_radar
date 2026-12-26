# Job Radar

An automated job-search radar for the DACH region. It aggregates listings from multiple job boards, removes irrelevant postings with deterministic filters, scores the remainder against a candidate profile with an LLM, and sends the best matches as Telegram alerts. It runs on a schedule in GitHub Actions, so no local machine needs to stay on.

## Why this exists

Relevant roles for a materials / electrochemistry / scientific-software profile are scattered across general job boards and buried under unrelated postings. Checking several boards by hand every day is slow and easy to skip. Job Radar turns that into a twice-daily, filtered shortlist delivered to Telegram.

## How it works

1. **Collect** — `main.py` fetches listings from three sources:
   - Arbeitnow (public API)
   - Bundesagentur für Arbeit (official job-search API)
   - Jobware (HTML search pages, parsed with BeautifulSoup)
2. **Normalize** — every listing is converted to a common record (title, company, location, URL, source, description).
3. **Filter deterministically** — before any LLM call, postings are dropped if they are outside the DACH region, match hard-reject patterns (e.g. senior/executive titles, unrelated trades, working-student roles), or contain none of the anchor terms for the target profile (electrochemistry, materials, laboratory automation, Python, data, etc.). A recency window keeps only fresh postings.
4. **Score with an LLM** — surviving listings are scored against an embedded candidate profile (`CV_SUMMARY` in `main.py`) using Groq as the primary provider with Google Gemini as fallback. The model returns a structured verdict per job.
5. **Alert** — matches above the score threshold are sent to Telegram via the Bot API, including the reason for the match.
6. **Schedule** — `.github/workflows/job-search.yml` runs the pipeline twice daily (06:00 and 15:00 UTC) and on manual dispatch, using Python 3.11 on GitHub-hosted runners.

## Tech stack

- Python 3.11, `requests`, `beautifulsoup4` (see `requirements.txt`)
- Groq API (primary LLM scoring), Google Gemini API (fallback)
- Telegram Bot API (alerts)
- GitHub Actions (scheduling and secret management)

## Running it

### In GitHub Actions (intended use)

Add these repository secrets under *Settings → Secrets and variables → Actions*:

- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- `GROQ_API_KEY`
- `GEMINI_API_KEY`

The workflow then runs automatically on its schedule; it can also be started manually from the *Actions* tab.

### Locally

```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
export GROQ_API_KEY=... GEMINI_API_KEY=...
python main.py
```

## Configuration

The candidate profile, anchor terms, hard-reject patterns, DACH location filter, recency window and score threshold are defined at the top of `main.py`, so the radar can be retargeted to a different profile by editing those constants.

## Notes and limitations

- This is a personal automation tool, not a general-purpose job board; the filters and profile are tuned to one candidate.
- Scraped sources (Jobware) can break if the site changes its markup; API sources are more stable.
- LLM scores are a triage aid, not a guarantee of fit — every alert links to the original posting for manual review.
- No results or application outcomes are claimed here; the repository contains the pipeline itself.

## Repository layout

```text
main.py                              # collection, filtering, scoring, alerts
requirements.txt                     # Python dependencies
.github/workflows/job-search.yml     # twice-daily scheduled run
```
