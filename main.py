"""Job Radar v2 — core-first, enriched, deduped, batch-scored.

Design rules (why v1 sent trash):
- Jobware search pages only expose link text ('Job "..." ansehen', company
  'jobware', no description). v1 scored that title-only at the 65 cap and
  alerted at >=55. v2 enriches every candidate from its detail page
  (JSON-LD JobPosting first), and a job with no real description NEVER alerts.
- Cross-source dedupe on normalized title (BA + Jobware mirror of the same
  LAN role collapse to one, keeping the richer/direct source).
- Hard gates before any LLM spend: agencies (FERCHAU & co), off-core titles,
  licence-B, 3+ years / mehrjährige Erfahrung, senior/trades/sales/IT titles.
- Core-first lanes: lab automation > measurement/test/calibration > cobot/
  robotics > instrumentation application/support > Python workflow/data >
  quality/validation. Generic spray only survives with entry/English signal.
- LLM: ONE Groq call per batch of 10, JSON in/out, explicit rubric,
  why/blockers/route per job. Threshold 70.
"""
import base64
import html as html_lib
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote, urljoin

import requests

try:
    from groq import Groq
except Exception:  # pragma: no cover
    Groq = None
try:
    from google import genai
except Exception:  # pragma: no cover
    genai = None

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GEMINI_KEY = os.environ.get("GEMINI_KEY", "")
GROQ_KEY = os.environ.get("GROQ_KEY", "")

MIN_MATCH = 70
MIN_DESC_CHARS = 300          # below this = title-only, never alert
MAX_SCORE_JOBS = 60           # LLM budget per run
BATCH_SIZE = 10
MAX_ENRICH = 120               # detail-page fetches per run
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/2.0)"}
SOURCE_PRIORITY = {"bundesagentur": 3, "arbeitnow": 2, "jobware": 1}

CV_SUMMARY = """M.Sc. Advanced Industrial Engineering (1.9), TH Rosenheim.
CORE 1 — BAM Berlin thesis: PyironFlow (Python) visual-programming workflow for
electrochemical lab automation; Ender-3 positioning unit + PalmSens
potentiostat (CV/OCP/CA, MethodSCRIPT, serial/G-code/APIs); calibration,
validation, repeatability; FAIR data (JSON-LD, PROV-O, RO-Crate).
CORE 2 — Cobot HiL bench: Omron TM5-900/TMFlow, inductive probes, IMBus,
shaft measurement, auto-calibration, 3D-printed carriers/grippers.
Also: measurement/test/calibration, quality/validation, instrumentation
application/support, requirements/URS, Python/SQL/Git/Docker.
English C1, German B1/B2 (speaking weakest). No car, no EU licence.
Based Söchtenau, relocates anywhere DE/AT, available immediately, ~40k flex."""

# ---------------------------------------------------------------- text utils
def fix_mojibake(s):
    if not s:
        return ""
    if "Ã" in s or "â€" in s:
        try:
            s = s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return s

def clean_text(s):
    s = html_lib.unescape(fix_mojibake(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()

def clean_title(s):
    s = clean_text(s)
    s = re.sub(r'^Job\s+["“”\'](.+?)["“”\']\s+ansehen$', r"\1", s, flags=re.I)
    s = re.sub(r'\s+ansehen$', "", s, flags=re.I)
    return s.strip(' "“”\'')

def fold(s):
    s = clean_text(s).lower().replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))

def norm_key(title, company=""):
    t = fold(title)
    t = re.sub(r"\(m/w/d\)|\(w/m/d\)|\(m/f/d\)|\(all genders\)", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()

# ------------------------------------------------------------------- rejects
AGENCY_RE = re.compile(
    r"ferchau|randstad|adecco|manpower|trenkwalder|expertum|agento|"
    r"personaldienst|zeitarbeit|arbeitnehmerüberlassung|"
    r"ingenieurdienstleist|jc consulting|hays|gulp|progressive|"
    r" brunel|dis ag|avitea|teamkompetent", re.I)

OFFCORE_TITLE_RE = re.compile(
    r"technischer redakteur|technical writer|laser|servicemonteur|"
    r"\bmonteur\b|montage|wissenschaftlicher mitarbeiter|"
    r"doktorand|phd|promotion|postdoc|temperaturmesstechnik|"
    r"werkstudent|working student|praktik|ausbildung|azubi|"
    r"\bsenior\b|\blead\b|head of|director|principal|teamleiter|"
    r"projektleiter(?!.*labor)|entwicklungsingenieur|"
    r"softwareentwickler|full.?stack|backend|frontend|devops|"
    r"embedded|firmware|plc|sps-programmier|"
    r"sales|vertrieb|außendienst|aussendienst|account manager|"
    r"customer success|call.?center|kundendienst|"
    r"schweißer|schlosser|elektriker|elektroniker|cnc|zerspan|"
    r"konstrukteur|technischer zeichner|chemikant|"
    r"pflege|koch|kellner|hotel|gastronomie|"
    r"buchhaltung|controller|recruit|personalreferent|"
    r"cleanroom|reinraum|halbleiter|semiconductor|"
    r"quality inspector|optical engineer", re.I)

LICENCE_RE = re.compile(
    r"(führerschein|fuehrerschein|fahrerlaubnis|driving licen[cs]e)"
    r"[^.]{0,40}(klasse\s*b|class\s*b|erforderlich|vorausgesetzt|"
    r"notwendig|required|pflicht)|"
    r"(klasse\s*b)[^.]{0,30}(führerschein|erforderlich|voraussetzung)", re.I)

EXPERIENCE_NUMERIC_RE = re.compile(  # explicit 3+ years: hard, no override
    r"(mindestens|mind\.?|min\.?|ab|über|mehr als)\s*"
    r"([3-9]|drei|vier|fünf|sechs|sieben|acht|neun|zehn)\s*"
    r"(jahre|jahren|years)|"
    r"([3-9])\s*\+?\s*(jahre|years)\s+(berufs)?erfahrung|"
    r"several years|3\+ years", re.I)
EXPERIENCE_VAGUE_RE = re.compile(  # vague seniority: entry signal overrides
    r"(mehrjährige|langjährige|fundierte|einschlägige)\s+"
    r"(berufs)?erfahrung", re.I)

GERMAN_HARD_RE = re.compile(
    r"sehr gute[rn]?\s+deutsch|verhandlungssicher\w*\s+deutsch|"
    r"fließend\w*\s+deutsch|deutsch\s*\(?c[12]\)?|muttersprach\w*\s+deutsch|"
    r"native german", re.I)

ENTRY_RE = re.compile(
    r"junior|berufseinsteiger|berufseinstieg|absolvent|trainee|graduate|"
    r"entry.level|quereinsteiger|ohne (berufs)?erfahrung|"
    r"keine (berufs)?erfahrung|erfahrung (nicht|keine) (erforderlich|"
    r"zwingend|voraussetzung)|erste (berufs)?erfahrung|"
    r"0\s*[-–]\s*[123]\s*jahre|bis zu [23] jahren?|young professional|"
    r"hochschulabsolvent|einsteiger", re.I)

ENGLISH_RE = re.compile(
    r"english|englisch|international|global|fluent english|"
    r"working language.{0,20}english|company language.{0,20}english", re.I)

# Core lanes: (points, pattern). Title hit counts double.
LANES = [
    (30, r"laborautomatisierung|laborautomation|lab(oratory)? automation|"
         r"laborinformatik|lab informatics|lims|elektrochem|electrochem|"
         r"potentiostat|pyiron"),
    (26, r"messtechnik|messtechniker|messingenieur|measurement|"
         r"prüfstand|teststand|prüftechnik|prüftechniker|testingenieur|"
         r"test engineer|testautomatisierung|test automation|"
         r"kalibrier|calibration|prüfmittel|messsystem"),
    (24, r"cobot|kollaborativer roboter|collaborative robot|robotik|"
         r"robotics|roboter|omron|tmflow"),
    (20, r"applikationsingenieur|application engineer|"
         r"technischer support|technical support|instrumentation|"
         r"gerätebetreuung|anwendungsingenieur|serviceingenieur|"
         r"field service|support engineer"),
    (18, r"python|workflow|datenpipeline|data engineer|"
         r"scientific software|forschungsdaten|fair data|metadata|"
         r"anforderungs|requirements|urs\b"),
    (12, r"qualität|quality|validierung|validation|qualitätssicherung|"
         r"qualitätsprüfer|qualitaetspruefer|qs\b|qa\b"),
]
LANE_RES = [(p, re.compile(pat, re.I)) for p, pat in LANES]

def lane_score(title, desc):
    score, hits = 0, []
    for pts, rx in LANE_RES:
        if rx.search(title):
            score += pts * 2; hits.append(rx.pattern[:24])
        elif rx.search(desc[:3000]):
            score += pts; hits.append(rx.pattern[:24])
    return score, hits

def hard_reject(job):
    """Return reason string or None. Pure function — unit-tested."""
    title = clean_title(job.get("title", ""))
    company = clean_text(job.get("company", ""))
    desc = clean_text(job.get("description", ""))
    blob = f"{title} {desc}"
    if not title or len(title) < 6:
        return "empty-title"
    if company.lower() in ("jobware", "bundesagentur", "arbeitnow"):
        company = ""  # aggregator placeholder, not a real employer
    if AGENCY_RE.search(company) or AGENCY_RE.search(title):
        return "agency"
    if OFFCORE_TITLE_RE.search(title):
        return "off-core-title"
    if desc and LICENCE_RE.search(desc):
        return "licence-b"
    entry = bool(ENTRY_RE.search(blob))
    if desc and EXPERIENCE_NUMERIC_RE.search(desc):
        return "experience-3plus"
    if desc and EXPERIENCE_VAGUE_RE.search(desc) and not entry:
        return "experience-vague"
    ls, _ = lane_score(title, desc)
    if ls == 0:
        return "no-core-lane"
    # Generic quality spray (lane 12 only) needs entry or English signal.
    if ls < 24 and not (entry or ENGLISH_RE.search(blob)):
        return "generic-no-entry-english"
    return None

def rank_score(job):
    title = clean_title(job.get("title", ""))
    desc = clean_text(job.get("description", ""))
    blob = f"{title} {desc}"
    ls, _ = lane_score(title, desc)
    s = ls
    if ENTRY_RE.search(title):
        s += 25
    elif ENTRY_RE.search(desc):
        s += 15
    if ENGLISH_RE.search(blob):
        s += 12
    if job.get("company") and fold(job["company"]) not in (
            "jobware", "bundesagentur", "arbeitnow"):
        s += 5
    if len(desc) >= MIN_DESC_CHARS:
        s += 10
    if GERMAN_HARD_RE.search(desc):
        s -= 12
    s += SOURCE_PRIORITY.get(job.get("source", ""), 0) * 2
    return s

def dedupe(jobs):
    """Collapse same normalized title across sources; keep richest record."""
    best = {}
    for j in jobs:
        j["title"] = clean_title(j.get("title", ""))
        j["company"] = clean_text(j.get("company", ""))
        if fold(j["company"]) in ("jobware", "bundesagentur", "arbeitnow"):
            j["company"] = ""
        j["location"] = clean_text(j.get("location", ""))
        j["description"] = clean_text(j.get("description", ""))
        key = norm_key(j["title"])
        if not key:
            continue
        richness = (len(j["description"]) + (200 if j["company"] else 0)
                    + SOURCE_PRIORITY.get(j.get("source", ""), 0) * 100)
        if key not in best or richness > best[key][0]:
            # keep direct-apply email/route from any copy
            if key in best:
                for f in ("apply_email", "apply_url"):
                    if not j.get(f) and best[key][1].get(f):
                        j[f] = best[key][1][f]
            best[key] = (richness, j)
    return [j for _, j in best.values()]

def extract_apply_route(text, url=""):
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text or "")
    email = ""
    if m and not re.search(r"example|noreply|no-reply|datenschutz|privacy",
                           m.group(0), re.I):
        email = m.group(0)
    return email, url

# -------------------------------------------------------------------- fetch
def fetch_arbeitnow():
    try:
        r = requests.get("https://www.arbeitnow.com/api/job-board-api",
                         headers=HEADERS, timeout=30)
        r.raise_for_status()
        out = []
        for j in r.json().get("data", []):
            loc = clean_text(j.get("location", ""))
            if not re.search(r"germany|deutschland|austria|österreich|"
                             r"berlin|münchen|munich|hamburg|frankfurt|"
                             r"köln|stuttgart|leipzig|dresden|hannover|"
                             r"nürnberg|wien|vienna|graz|linz", loc, re.I):
                continue
            desc = clean_text(j.get("description", ""))
            email, _ = extract_apply_route(desc)
            out.append({"title": j.get("title", ""),
                        "company": j.get("company_name", ""),
                        "location": loc, "description": desc,
                        "url": j.get("url", ""), "source": "arbeitnow",
                        "apply_email": email})
        return out
    except Exception as e:
        print(f"arbeitnow error: {e}")
        return []

BA_QUERIES = [
    "Laborautomatisierung", "Laborautomation", "Junior Projektmanager Labor",
    "Messtechniker", "Messtechnik Ingenieur", "Messingenieur",
    "Testingenieur", "Prüftechniker", "Prüfstandtechniker",
    "Kalibriertechniker", "Kalibrierung", "Qualitätstechniker",
    "Validierungstechniker", "Applikationsingenieur",
    "Technischer Support Messtechnik", "Cobot", "Robotik Ingenieur",
    "Lab Automation Engineer", "Measurement Engineer", "Test Engineer",
    "Calibration Engineer", "Application Engineer Instrumentation",
    "Python Testautomatisierung", "Requirements Engineer",
    "Berufseinsteiger Messtechnik", "ohne Erfahrung Qualität",
    "Junior Qualitätsingenieur", "Junior Testingenieur",
    "Junior Projektmanager Labor", "Projektmanager Robotik",
    "Software Assurance Validierung", "URS Requirements",
    "Technischer Support Englisch", "Serviceingenieur Messtechnik",
    "Qualitätsprüfer Messtechnik", "Prüfer Signaltechnik",
    "Junior Applikationsingenieur", "Trainee Qualität",
]

def fetch_bundesagentur():
    headers = {**HEADERS, "X-API-Key": "jobboerse-jobsuche"}
    jobs, seen = [], set()
    for q in BA_QUERIES:
        try:
            r = requests.get(
                "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
                "/pc/v6/jobs", headers=headers, timeout=30,
                params={"was": q, "size": 40, "page": 1,
                        "veroeffentlichtseit": 7})
            if r.status_code != 200:
                continue
            for j in (r.json().get("ergebnisliste") or []):
                if not isinstance(j, dict):
                    continue
                ref = j.get("referenznummer", "")
                title = j.get("stellenangebotsTitel") or j.get("titel") or ""
                if not title or ref in seen:
                    continue
                seen.add(ref)
                loc = ""
                lok = j.get("stellenlokationen") or []
                if lok and isinstance(lok[0], dict):
                    addr = lok[0].get("adresse") or {}
                    loc = addr.get("ort", "") if isinstance(addr, dict) else ""
                jobs.append({
                    "title": title,
                    "company": j.get("firma") or j.get("arbeitgeber") or "",
                    "location": loc or "Germany",
                    "description": clean_text(j.get("beschreibung") or ""),
                    "url": "https://www.arbeitsagentur.de/jobsuche/"
                           f"jobdetail/{ref}",
                    "source": "bundesagentur", "ref": ref})
        except Exception as e:
            print(f"BA '{q}': {e}")
    print(f"BA raw: {len(jobs)}")
    return jobs

JOBWARE_QUERIES = [
    "Messtechnik", "Laborautomatisierung", "Testingenieur",
    "Kalibrierung", "Prüftechnik", "Applikationsingenieur",
    "Measurement Engineer", "Test Engineer", "Laboratory Automation",
    "Qualitätstechniker", "Cobot", "Validierung",
    "Junior Projektmanager Laborautomatisierung", "Robotik",
    "Technischer Support", "Qualitätsprüfer", "ohne Erfahrung",
]

def fetch_jobware():
    jobs, seen = [], set()
    for q in JOBWARE_QUERIES:
        try:
            r = requests.get(f"https://www.jobware.de/jobs/?q={quote(q)}",
                             headers=HEADERS, timeout=20)
            if r.status_code != 200:
                continue
            r.encoding = r.apparent_encoding or "utf-8"
            for m in re.finditer(
                    r'href="(/job/[^"#?]+|/stellenangebote/[^"#?]+)"'
                    r'[^>]*>(.*?)</a>', r.text, re.S):
                url = urljoin("https://www.jobware.de", m.group(1))
                title = clean_title(m.group(2))
                if url in seen or len(title) < 6:
                    continue
                seen.add(url)
                jobs.append({"title": title, "company": "",
                             "location": "", "description": "",
                             "url": url, "source": "jobware"})
        except Exception as e:
            print(f"jobware '{q}': {e}")
    print(f"jobware raw: {len(jobs)}")
    return jobs

# ----------------------------------------------------------------- enrich
def _jsonld_jobposting(html_text):
    for m in re.finditer(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
            html_text, re.S | re.I):
        try:
            data = json.loads(html_lib.unescape(m.group(1)).strip())
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if d.get("@type") == "JobPosting":
                    return d
                stack.extend(v for v in d.values()
                             if isinstance(v, (dict, list)))
            elif isinstance(d, list):
                stack.extend(d)
    return None

def parse_detail_html(html_text, job):
    """Fill title/company/location/description from a detail page. Pure."""
    jp = _jsonld_jobposting(html_text)
    if jp:
        if jp.get("title"):
            job["title"] = clean_title(jp["title"])
        org = jp.get("hiringOrganization") or {}
        if isinstance(org, dict) and org.get("name"):
            job["company"] = clean_text(org["name"])
        loc = jp.get("jobLocation") or {}
        if isinstance(loc, list):
            loc = loc[0] if loc else {}
        addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
        if isinstance(addr, dict) and addr.get("addressLocality"):
            job["location"] = clean_text(addr["addressLocality"])
        if jp.get("description"):
            job["description"] = clean_text(jp["description"])
    if len(job.get("description", "")) < MIN_DESC_CHARS:
        # Fallback: strip scripts/styles/tags, keep the longest text block.
        body = re.sub(r"<(script|style|nav|header|footer)[^>]*>.*?</\1>",
                      " ", html_text, flags=re.S | re.I)
        text = clean_text(body)
        if len(text) > len(job.get("description", "")):
            job["description"] = text[:12000]
        if not job.get("company"):
            m = re.search(r'property="og:site_name"[^>]+content="([^"]+)"',
                          html_text)
            # og:site_name is the board, not employer — ignore it.
        m = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.S | re.I)
        if m and len(clean_title(m.group(1))) > 6:
            job["title"] = clean_title(m.group(1))
    email, _ = extract_apply_route(job.get("description", ""))
    if email:
        job["apply_email"] = email
    return job

def enrich_jobware(job):
    try:
        r = requests.get(job["url"], headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return job
        r.encoding = r.apparent_encoding or "utf-8"
        return parse_detail_html(r.text, job)
    except Exception as e:
        print(f"enrich jobware {job['url']}: {e}")
        return job

def _deep_text(obj, keys):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in keys and isinstance(v, str):
                out.append(v)
            else:
                out.extend(_deep_text(v, keys))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_deep_text(v, keys))
    return out

def enrich_ba(job):
    """BA list API returns no description; try detail API, then HTML."""
    ref = job.get("ref", "")
    if ref:
        try:
            enc = base64.b64encode(ref.encode()).decode()
            r = requests.get(
                "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
                f"/pc/v4/jobdetails/{quote(enc, safe='')}",
                headers={**HEADERS, "X-API-Key": "jobboerse-jobsuche"},
                timeout=20)
            if r.status_code == 200:
                data = r.json()
                parts = _deep_text(data, {
                    "stellenangebotsbeschreibung", "beschreibung",
                    "aufgaben", "anforderungen", "profil", "wirbieten"})
                desc = clean_text(" ".join(parts))
                if len(desc) >= MIN_DESC_CHARS:
                    job["description"] = desc[:12000]
                    email, _ = extract_apply_route(desc)
                    if email:
                        job["apply_email"] = email
                    return job
        except Exception as e:
            print(f"BA detail api {ref}: {e}")
    try:
        r = requests.get(job["url"], headers=HEADERS, timeout=20)
        if r.status_code == 200:
            r.encoding = r.apparent_encoding or "utf-8"
            job = parse_detail_html(r.text, job)
    except Exception as e:
        print(f"BA detail html {ref}: {e}")
    return job

# -------------------------------------------------------------------- LLM
def build_batch_prompt(batch):
    items = []
    for i, j in enumerate(batch):
        items.append({
            "id": i, "title": j["title"], "company": j.get("company", ""),
            "location": j.get("location", ""),
            "description": j["description"][:2200]})
    return f"""You are a strict recruiter scoring jobs for ONE candidate.
Score each job 0-100 with this rubric (sum, then apply caps):
- Core lane fit (0-40): lab automation / measurement-test-calibration /
  cobot-robotics / instrumentation application-support / Python workflow.
  Generic quality only = max 15 here. Off-core = 0.
- Entry accessibility (0-25): junior/ohne Erfahrung/0-2 Jahre/absolvent
  = 20-25; unstated = 8; 3+ years or mehrjährig = 0.
- Language (0-20): English-primary = 20; English+German B1/B2 ok = 14;
  German assumed = 7; sehr gutes/verhandlungssicheres Deutsch or C1 = 2.
- Practical (0-15): direct email route, small/mid firm, DE/AT, no licence,
  no heavy travel/shift = high; agency/big-name/licence/travel = low.
Caps: licence B required = max 30. Agency (FERCHAU etc) = max 30.
Sales/support/admin actual work = max 20. Senior = max 20.
Be brutal: 70+ means genuinely worth applying today.

CANDIDATE: {CV_SUMMARY}

JOBS (JSON): {json.dumps(items, ensure_ascii=False)}

Reply ONLY JSON: {{"results":[{{"id":0,"score":0,"why":"one short line",
"blockers":"short, or none","route":"email/portal/unknown",
"language":"EN/DE/mixed","experience":"entry/unstated/3plus"}}]}}
One entry per job id, same order."""

def parse_batch(text, n):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    out = {}
    for r in results:
        if isinstance(r, dict) and isinstance(r.get("id"), int) \
                and 0 <= r["id"] < n:
            try:
                r["score"] = max(0, min(100, int(r.get("score", 0))))
            except Exception:
                continue
            out[r["id"]] = r
    return out or None

def score_batch(batch):
    prompt = build_batch_prompt(batch)
    if Groq and GROQ_KEY:
        client = Groq(api_key=GROQ_KEY)
        for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            for attempt in range(2):
                try:
                    r = client.chat.completions.create(
                        model=model, temperature=0,
                        max_completion_tokens=3000, reasoning_effort="low",
                        response_format={"type": "json_object"},
                        messages=[{"role": "user", "content": prompt}])
                    parsed = parse_batch(
                        r.choices[0].message.content, len(batch))
                    if parsed:
                        return parsed
                except Exception as e:
                    msg = str(e)
                    print(f"groq {model}: {msg[:160]}")
                    if "429" in msg:
                        mm = re.search(r"try again in ([\d.]+)s", msg)
                        time.sleep(min(float(mm.group(1)) + 3, 90)
                                   if mm else 45)
                    else:
                        time.sleep(2)
    if genai and GEMINI_KEY:
        client = genai.Client(api_key=GEMINI_KEY)
        for model in ("gemini-2.5-flash", "gemini-2.0-flash"):
            try:
                r = client.models.generate_content(
                    model=model, contents=prompt)
                parsed = parse_batch(r.text, len(batch))
                if parsed:
                    return parsed
            except Exception as e:
                print(f"gemini {model}: {str(e)[:160]}")
                time.sleep(5)
    return None

# ---------------------------------------------------------------- telegram
def send_tg(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print(text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True}, timeout=15)
    except Exception as e:
        print(f"telegram: {e}")

def esc(s):
    return html_lib.escape(clean_text(s or ""))

def format_matches(matches, scored):
    if not matches:
        return (f"🎯 Job Radar: 0 matches ≥{MIN_MATCH} "
                f"({scored} scored, title-only excluded)")
    lines = [f"<b>🎯 Job Radar — {len(matches)} matches ≥{MIN_MATCH}</b>"]
    for m in matches:
        entry = " 🌱" if ENTRY_RE.search(
            m["title"] + " " + m["description"]) else ""
        route = m.get("apply_email") or m.get("llm_route") or "portal"
        lines.append(
            f"<b>{m['score']}%</b>{entry} "
            f"<a href=\"{esc(m['url'])}\">{esc(m['title'])}</a>\n"
            f"{esc(m.get('company') or '?')} · "
            f"{esc(m.get('location') or '?')} · {esc(m['source'])}\n"
            f"✅ {esc(m.get('why', ''))}\n"
            f"⚠️ {esc(m.get('blockers', 'none'))} · ✉️ {esc(route)}")
    return "\n\n".join(lines)

# -------------------------------------------------------------------- main
def pipeline(jobs, enrich=True):
    jobs = dedupe(jobs)
    print(f"after dedupe: {len(jobs)}")
    # Cheap title/company gate first (description gates re-run post-enrich).
    cand = [j for j in jobs if not hard_reject(
        {**j, "description": j["description"] or "x"})]
    cand.sort(key=rank_score, reverse=True)
    cand = cand[:MAX_ENRICH]
    print(f"prefilter candidates: {len(cand)}")
    if enrich:
        for j in cand:
            if len(j["description"]) >= MIN_DESC_CHARS and j["company"]:
                continue
            if j["source"] == "jobware":
                enrich_jobware(j)
            elif j["source"] == "bundesagentur":
                enrich_ba(j)
            time.sleep(0.4)
    cand = dedupe(cand)  # enrichment may reveal duplicate real titles
    kept, reasons = [], {}
    for j in cand:
        reason = hard_reject(j)
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        if len(j["description"]) < MIN_DESC_CHARS:
            reasons["title-only"] = reasons.get("title-only", 0) + 1
            continue
        kept.append(j)
    print(f"rejects: {reasons}")
    kept.sort(key=rank_score, reverse=True)
    return kept[:MAX_SCORE_JOBS]

def main():
    jobs = fetch_arbeitnow() + fetch_bundesagentur() + fetch_jobware()
    print(f"raw total: {len(jobs)}")
    candidates = pipeline(jobs)
    try:
        seen_urls=set(json.load(open("seen.json")))
    except Exception:
        seen_urls=set()
    fresh=[c for c in candidates if c["url"] not in seen_urls]
    print(f"seen-cache skip {len(candidates)-len(fresh)}")
    candidates=fresh or candidates[:10]
    print(f"scoring {len(candidates)} enriched candidates")
    matches, scored_all = [], []
    for i in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[i:i + BATCH_SIZE]
        results = score_batch(batch)
        if not results:
            print("batch scoring failed, skipping batch")
            continue
        for idx, job in enumerate(batch):
            r = results.get(idx)
            if not r:
                continue
            print(f"  {r['score']}% {job['title']} @ {job.get('company')}")
            scored_all.append({k: job.get(k, "") for k in
                ("title", "company", "location", "url", "source", "email")} |
                {"score": r["score"], "why": r.get("why", ""),
                 "blockers": r.get("blockers", "none"),
                 "route": r.get("route", ""), "entry": bool(job.get("entry"))})
            if r["score"] >= MIN_MATCH:
                matches.append({**job, "score": r["score"],
                                "why": r.get("why", ""),
                                "blockers": r.get("blockers", "none"),
                                "llm_route": r.get("route", "")})
    matches.sort(key=lambda m: m["score"], reverse=True)
    scored_all.sort(key=lambda m: m["score"], reverse=True)
    import datetime
    json.dump(sorted(seen_urls|{c["url"] for c in candidates}), open("seen.json","w"))
    with open("results.json", "w", encoding="utf-8") as f:
        json.dump({"run_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                   "min_match": MIN_MATCH, "matches": scored_all[:len(matches)],
                   "scored": scored_all}, f, ensure_ascii=False, indent=1)
    send_tg(format_matches(matches, len(candidates)))

if __name__ == "__main__":
    main()
