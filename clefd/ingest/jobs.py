"""Internship watcher: get a phone push within minutes of a relevant posting going live.

Two kinds of source:
  * Company job boards polled directly. The board list is every Greenhouse / Lever /
    Ashby / SmartRecruiters / Workday / Eightfold / Workable board that has ever posted an
    internship according to Simplify's listings (~2,600 boards), refreshed daily, plus
    Amazon's, Google's, Apple's and TikTok's own career sites. Boards that posted an
    internship in the last 120 days are polled every few minutes, the rest every 15 minutes.
    Conditional GETs (ETag) make unchanged boards nearly free.
  * Simplify's and vanshb03's listings as catch-alls for custom career sites.

A posting alerts only if it is new since the last check (the first check of a board
records what's there silently) and fresh by its own timestamp. Only titles that look
like internships reach Clef, which then decides role, term, US, and degree level.
"""
import asyncio
import html
import json
import os
import random
import re
import time
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import parse_qs, urlsplit

import httpx

from .. import bus, config, db
from ..notify import ntfy
from ..decider import Spec, decider, register
from .companies import directory, refresh_loop as companies_loop

# Community-kept listings: catch-alls for career sites with no API. Simplify's is also where the board
# list comes from. vanshb03's (CSCareers) has ~900 postings a month Simplify doesn't, behind short links.
LISTINGS = {
    "simplify": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "vansh": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/.github/scripts/listings.json",
}
UA = "Mozilla/5.0 (X11; Linux x86_64) clef-jobwatch/0.1 (personal internship alerts)"
INTERN_TITLE = re.compile(
    r"(?i)\b(intern(ship)?s?|co-?op|student|apprentice(ship)?|summer (analyst|associate|engineer|scholar|fellow)|"
    r"university|campus|early career)\b")
# A title naming a graduate degree is never open to an undergrad.
GRAD_TITLE = re.compile(r"(?i)\b(ph\.?\s?d|doctoral|doctorate|post-?doc\w*|mba|master['’]?s)\b")
# Industry "Research Scientist Intern" roles are PhD programs. Skipped only when there's no
# description for Clef to read (Meta's, which come through Simplify with a title alone).
RESEARCH_SCIENTIST = re.compile(r"(?i)\bresearch scientist\b")
# Simplify degree tags that mean graduate-only. Others ("Incomplete", "Certificate") mean unknown.
GRAD_DEGREES = {"Master's", "PhD", "MBA", "JD", "MD", "PharmD", "DO", "DDS", "DVM"}
UNDERGRAD_TEXT = re.compile(r"(?i)bachelor|undergrad|\bB\.?S\b")
HOT_DAYS = 120
ALERT_KEEP_DAYS = 14

db.conn.executescript("""
CREATE TABLE IF NOT EXISTS job_closed (
    id TEXT PRIMARY KEY,                -- items.id of a match whose posting was taken down
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_applied (
    id TEXT PRIMARY KEY,                -- items.id of the match
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_boards (
    key        TEXT PRIMARY KEY,        -- "<ats>:<name>"
    company    TEXT,
    last_intern REAL,                   -- newest internship Simplify saw on this board
    ids        TEXT NOT NULL DEFAULT '[]',
    etag       TEXT,
    seeded     INTEGER NOT NULL DEFAULT 0,
    failures   INTEGER NOT NULL DEFAULT 0,
    skip_until REAL NOT NULL DEFAULT 0
);
""")


@dataclass
class Posting:
    board: str          # "greenhouse:cloudflare"
    job_id: str
    company: str
    title: str
    url: str
    location: str = ""
    posted: float | None = None     # epoch seconds, when the board says it went live
    description: str = ""
    extra: dict = field(default_factory=dict)


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(s: str | None) -> str:
    s = html.unescape(html.unescape(s or ""))  # Greenhouse double-escapes its HTML
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[ \t ]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


EXCERPT_KEYS = re.compile(
    r"(?i)(intern|co-?op|summer|spring|fall|20(26|27|28|29)|graduat|degree|bachelor|master|ph\.?d|pursuing|enrolled|"
    r"sophomore|junior|senior|freshman|year of|class of|new grad|location|remote|united states|u\.s\.|citizen|"
    r"sponsor|clearance|python|machine learning|frontend|front-end|backend|full[- ]stack)")


def excerpt(desc: str, limit: int = 1300) -> str:
    """Opening of the description plus every line that says who/when/where."""
    lines = [l.strip() for l in desc.splitlines() if l.strip()]
    head = " ".join(lines)[:350]
    keyed = [l[:300] for l in lines if EXCERPT_KEYS.search(l)]
    return (head + "\n" + "\n".join(keyed)).strip()[:limit]


REQ_HEAD = re.compile(
    r"(?i)qualifications|requirements|what (you'll|you will|you) (need|bring|have)|what we're looking for|"
    r"who you are|about you|you (have|bring|might be|should have)|ideal candidate|we're looking for")


def requirements(desc: str, limit: int = 1100) -> str:
    """The posting's qualifications, from the first heading that introduces them (for the odds)."""
    lines = [l.strip() for l in desc.splitlines() if l.strip()]
    start = next((i for i, l in enumerate(lines) if len(l) < 80 and REQ_HEAD.search(l)), None)
    return "\n".join(lines[start:])[:limit] if start is not None else ""


# ---------------------------------------------------------------- adapters

class NotModified(Exception):
    pass


async def _get(client: httpx.AsyncClient, url: str, etag: str | None, **kw) -> httpx.Response:
    headers = {"If-None-Match": etag} if etag else {}
    r = await client.get(url, headers=headers, **kw)
    if r.status_code == 304:
        raise NotModified
    r.raise_for_status()
    return r


async def fetch_greenhouse(c, name, etag):
    r = await _get(c, f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs", etag)
    return r.headers.get("etag"), [
        Posting(f"greenhouse:{name}", str(j["id"]), "", j["title"], j["absolute_url"],
                (j.get("location") or {}).get("name", ""), _ts(j.get("first_published") or j.get("updated_at")))
        for j in r.json().get("jobs", [])]


async def detail_greenhouse(c, p: Posting):
    name = p.board.split(":", 1)[1]
    r = await c.get(f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs/{p.job_id}")
    if r.is_success:
        p.description = _text(r.json().get("content"))


async def fetch_lever(c, name, etag):
    r = await _get(c, f"https://api.lever.co/v0/postings/{name}?mode=json", etag)
    out = []
    for j in r.json():
        cat = j.get("categories") or {}
        desc = j.get("descriptionPlain", "") + "\n" + "\n".join(
            f"{x.get('text', '')}\n{_text(x.get('content'))}" for x in j.get("lists", [])) + "\n" + j.get("additionalPlain", "")
        out.append(Posting(f"lever:{name}", j["id"], "", j["text"], j.get("hostedUrl", ""),
                           cat.get("location") or ", ".join(cat.get("allLocations") or []),
                           (j.get("createdAt") or 0) / 1000 or None, desc, {"commitment": cat.get("commitment")}))
    return r.headers.get("etag"), out


async def fetch_ashby(c, name, etag):
    r = await _get(c, f"https://api.ashbyhq.com/posting-api/job-board/{name}", etag)
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        out.append(Posting(f"ashby:{name}", j["id"], "", j["title"], j.get("jobUrl", ""), "; ".join(l for l in locs if l),
                           _ts(j.get("publishedAt")), j.get("descriptionPlain", ""),
                           {"employment": j.get("employmentType"), "remote": j.get("isRemote")}))
    return r.headers.get("etag"), out


async def fetch_smartrecruiters(c, name, etag):
    r = await _get(c, f"https://api.smartrecruiters.com/v1/companies/{name}/postings?limit=100", etag)
    return r.headers.get("etag"), [
        Posting(f"smartrecruiters:{name}", j["id"], "", j["name"], f"https://jobs.smartrecruiters.com/{name}/{j['id']}",
                (j.get("location") or {}).get("fullLocation", ""), _ts(j.get("releasedDate")))
        for j in r.json().get("content", [])]


async def detail_smartrecruiters(c, p: Posting):
    name = p.board.split(":", 1)[1]
    r = await c.get(f"https://api.smartrecruiters.com/v1/companies/{name}/postings/{p.job_id}")
    if r.is_success:
        sections = (r.json().get("jobAd") or {}).get("sections") or {}
        p.description = _text("\n".join((s or {}).get("text", "") for s in sections.values()))


WORKDAY_AGO = re.compile(r"(?i)posted (today|yesterday|(\d+)\+? days? ago)")


def _workday_posted(s: str) -> float | None:
    m = WORKDAY_AGO.search(s or "")
    if not m:
        return None
    days = 0 if m.group(1).lower() == "today" else 1 if m.group(1).lower() == "yesterday" else int(m.group(2))
    return time.time() - days * 86400


async def fetch_workday(c, name, etag):
    host, site = name.split("|", 1)
    tenant = host.split(".")[0]
    # An empty search returns the newest postings first.
    r = await c.post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                     json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""})
    r.raise_for_status()
    return None, [
        Posting(f"workday:{name}", j["externalPath"], "", j["title"], f"https://{host}/{site}{j['externalPath']}",
                j.get("locationsText", ""), _workday_posted(j.get("postedOn", "")))
        for j in r.json().get("jobPostings", []) if j.get("externalPath")]


async def detail_workday(c, p: Posting):
    host, site = p.board.split(":", 1)[1].split("|", 1)
    r = await c.get(f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}{p.job_id}")
    if r.is_success:
        info = r.json().get("jobPostingInfo") or {}
        p.description = _text(info.get("jobDescription"))


def _day(ts: float | None) -> float | None:
    """A date with no time of day: count it as the end of that day, so "today" is never too old."""
    return min(time.time(), ts + 86400) if ts else None


# Big companies' own career sites, and platforms many smaller companies share. Searches for interns,
# newest first, so (like Workday) a poll sees the newest slice, not the whole list.

async def fetch_amazon(c, name, etag):
    r = await c.get("https://www.amazon.jobs/en/search.json", params={
        "base_query": "intern", "sort": "recent", "result_limit": 100, "offset": 0, "country": "USA"})
    r.raise_for_status()
    from datetime import datetime
    out = []
    for j in r.json().get("jobs", []):
        try:
            day = datetime.strptime(j.get("posted_date", ""), "%B %d, %Y").timestamp()
        except ValueError:
            day = None
        desc = "\n".join(j.get(k) or "" for k in ("description", "basic_qualifications", "preferred_qualifications"))
        out.append(Posting("amazon:jobs", str(j.get("id_icims") or j["id"]), "", j["title"],
                           "https://www.amazon.jobs" + j["job_path"], j.get("normalized_location") or j.get("location", ""),
                           _day(day), _text(desc)))
    return None, out


def _eightfold_domain(host: str) -> str:
    """Eightfold's API wants the company's domain: microsoft.com, or <name>.com for <name>.eightfold.ai."""
    return "microsoft.com" if host.endswith("microsoft.com") else host.split(".")[0] + ".com"


async def fetch_eightfold(c, host, etag):
    r = await c.get(f"https://{host}/api/pcsx/search", params={
        "domain": _eightfold_domain(host), "query": "intern", "start": 0, "sort_by": "timestamp"})
    r.raise_for_status()
    return None, [
        Posting(f"eightfold:{host}", str(p["id"]), "", p["name"],
                f"https://{host}" + (p.get("positionUrl") or f"/careers/job/{p['id']}"),
                "; ".join(p.get("locations") or []), p.get("postedTs"))
        for p in (r.json().get("data") or {}).get("positions", [])]


async def detail_eightfold(c, p: Posting):
    host = p.board.split(":", 1)[1]
    r = await c.get(f"https://{host}/api/pcsx/position_details",
                    params={"position_id": p.job_id, "domain": _eightfold_domain(host), "hl": "en"})
    if r.is_success:
        p.description = _text((r.json().get("data") or {}).get("jobDescription"))


GOOGLE_DATA = re.compile(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(\[.*?\]), sideChannel", re.S)


async def fetch_google(c, name, etag):
    """Google's results page carries its listings as one JSON array, fields by position:
    0 id, 1 title, 3 responsibilities, 4 qualifications, 9 locations, 12 created, 13 updated."""
    r = await c.get("https://www.google.com/about/careers/applications/jobs/results", headers={"Accept": "text/html"},
                    params={"q": "intern", "sort_by": "date", "location": "United States", "employment_type": "INTERN"})
    r.raise_for_status()
    m = GOOGLE_DATA.search(r.text)
    if not m:
        raise ValueError("no job data on Google's results page")
    out = []
    for j in json.loads(m.group(1))[0]:
        html_parts = [x[1] for x in (j[3], j[4]) if isinstance(x, list) and len(x) > 1 and x[1]]
        out.append(Posting("google:careers", str(j[0]), "", j[1],
                           f"https://www.google.com/about/careers/applications/jobs/results/{j[0]}",
                           "; ".join(l[0] for l in j[9] or []), (j[13] or j[12] or [None])[0], _text("\n".join(html_parts))))
    return None, out


APPLE_DATA = re.compile(r"window\.__staticRouterHydrationData = JSON\.parse\((\".*?\")\);", re.S)


def _find(o, key: str):
    if isinstance(o, dict):
        if key in o:
            return o
        o = list(o.values())
    if isinstance(o, list):
        return next((x for x in map(lambda v: _find(v, key), o) if x is not None), None)
    return None


async def fetch_apple(c, name, etag):
    """Apple's US internships team, every page (it's small), from the data its search page embeds."""
    out: dict[str, Posting] = {}
    for page in range(1, 6):
        r = await c.get("https://jobs.apple.com/en-us/search", headers={"Accept": "text/html"}, params={
            "location": "united-states-USA", "team": "internships-STDNT-INTRN", "sort": "newest", "page": page})
        r.raise_for_status()
        m = APPLE_DATA.search(r.text)
        if not m:
            raise ValueError("no job data on Apple's search page")
        found = _find(json.loads(json.loads(m.group(1))), "searchResults") or {}
        for x in found.get("searchResults") or []:
            pid = x["positionId"]  # one per location, so the same id can repeat
            out.setdefault(pid, Posting(
                "apple:jobs", pid, "", x["postingTitle"],
                f"https://jobs.apple.com/en-us/details/{pid}/{x.get('transformedPostingTitle', '')}",
                "; ".join(l.get("name", "") for l in x.get("locations") or []), _ts(x.get("postDateInGMT")),
                x.get("jobSummary") or ""))
        if page * 20 >= (found.get("totalRecords") or 0):
            break
    return None, list(out.values())


async def fetch_tiktok(c, name, etag):
    """Every TikTok internship worldwide (~1,300; the API has no newest-first sort), 200 a page.
    Its ids carry the creation time in their top 32 bits."""
    out = []
    for offset in range(0, 4000, 200):
        r = await c.post("https://api.lifeattiktok.com/api/v1/public/supplier/search/job/posts",
                         headers={"website-path": "tiktok"},
                         json={"keyword": "", "limit": 200, "offset": offset, "recruitment_id_list": ["202"],
                               "job_category_id_list": [], "subject_id_list": [], "location_code_list": []})
        r.raise_for_status()
        data = r.json().get("data") or {}
        for j in data.get("job_post_list") or []:
            city = j.get("city_info") or {}
            country = ((city.get("parent") or {}).get("parent") or {}).get("en_name")
            out.append(Posting("tiktok:jobs", j["id"], "", j["title"], f"https://lifeattiktok.com/search/{j['id']}",
                               ", ".join(x for x in (city.get("en_name"), country) if x), int(j["id"]) >> 32,
                               _text((j.get("description") or "") + "\n" + (j.get("requirement") or ""))))
        if offset + 200 >= (data.get("count") or 0):
            break
    return None, out


async def fetch_workable(c, name, etag):
    r = await c.post(f"https://apply.workable.com/api/v3/accounts/{name}/jobs",
                     json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
    r.raise_for_status()
    return None, [
        Posting(f"workable:{name}", x["shortcode"], "", x["title"], f"https://apply.workable.com/{name}/j/{x['shortcode']}/",
                ", ".join(v for v in ((x.get("location") or {}).get(k) for k in ("city", "region", "country")) if v),
                _day(_ts(x.get("published"))), extra={"remote": x.get("remote")})
        for x in r.json().get("results", [])]


async def detail_workable(c, p: Posting):
    name = p.board.split(":", 1)[1]
    r = await c.get(f"https://apply.workable.com/api/v2/accounts/{name}/jobs/{p.job_id}")
    if r.is_success:
        j = r.json()
        p.description = _text("\n".join(j.get(k) or "" for k in ("description", "requirements")))


# Career sites that refuse scripted requests (400/403), so fetching their pages is wasted.
NO_PAGE_FETCH = ("metacareers.com", "tesla.com")
LD_JSON = re.compile(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>')
PAGE_CHROME = re.compile(r"(?is)<(head|nav|header|footer)\b.*?</\1>")


def _job_posting(data) -> dict | None:
    """The schema.org JobPosting inside a JSON-LD block (a dict, a list, or an @graph)."""
    if isinstance(data, list):
        return next((j for j in map(_job_posting, data) if j), None)
    if isinstance(data, dict):
        if data.get("@type") == "JobPosting":
            return data
        return _job_posting(data.get("@graph"))
    return None


async def detail_page(c, p: Posting):
    """Description from the posting's own page, for custom career sites with no board API.
    Prefers the JobPosting JSON-LD that sites embed for Google Jobs; else the page's visible text."""
    u = urlsplit(p.url)
    if jid := parse_qs(u.query).get("gh_jid", [""])[0]:
        # Greenhouse embedded in the company's own site (often behind a bot check). Greenhouse's
        # embed link redirects to one naming the board, and then the API has the full posting.
        r = await c.get(f"https://boards.greenhouse.io/embed/job_app?token={jid}")
        if board := parse_qs(urlsplit(str(r.url)).query).get("for", [""])[0]:
            r = await c.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}")
            if r.is_success:
                p.description = _text(r.json().get("content"))
                return
    if u.netloc.lower().endswith(NO_PAGE_FETCH):
        return
    r = await c.get(p.url)
    if not r.is_success:
        return
    for block in LD_JSON.findall(r.text):
        try:
            job = _job_posting(json.loads(block))
        except ValueError:
            continue
        if job and job.get("description"):
            p.description = _text(job["description"])
            return
    # Visible text, from the first line that reads like this posting's title: menus above it
    # ("PhD Opportunities") would otherwise read as requirements.
    lines = _text(PAGE_CHROME.sub(" ", r.text)).splitlines()
    words = re.findall(r"[a-z]{4,}", p.title.lower())
    start = next((i for i, l in enumerate(lines) if words and sum(w in l.lower() for w in words) >= 0.6 * len(words)), 0)
    p.description = "\n".join(lines[start:])


def grad_only(p: Posting) -> str | None:
    """Why this posting is plainly for grad students, before asking Clef. None if it isn't."""
    if GRAD_TITLE.search(p.title) and not UNDERGRAD_TEXT.search(p.title):  # not "(Bachelor's & Master's)"
        return "degree in title"
    # Simplify's degree tags are usually right but not always (it has tagged a "Bachelor's or
    # Master's" posting as grad-only), so a description that mentions undergrads goes to Clef.
    degrees = p.extra.get("degrees")
    if degrees and set(degrees) <= GRAD_DEGREES and not UNDERGRAD_TEXT.search(p.description):
        return f"degrees {'/'.join(degrees)}"
    if not p.description and RESEARCH_SCIENTIST.search(p.title):
        return "research scientist"
    return None


ADAPTERS = {
    "greenhouse": (fetch_greenhouse, detail_greenhouse),
    "lever": (fetch_lever, None),
    "ashby": (fetch_ashby, None),
    "smartrecruiters": (fetch_smartrecruiters, detail_smartrecruiters),
    "workday": (fetch_workday, detail_workday),
    "amazon": (fetch_amazon, None),
    "eightfold": (fetch_eightfold, detail_eightfold),
    "google": (fetch_google, None),
    "apple": (fetch_apple, None),
    "tiktok": (fetch_tiktok, None),
    "workable": (fetch_workable, detail_workable),
}
# Concurrent requests allowed per platform, so no single host gets hammered.
CONCURRENCY = {"greenhouse": 3, "lever": 2, "ashby": 3, "smartrecruiters": 2, "workday": 3, "page": 4,
               "amazon": 1, "eightfold": 2, "google": 1, "apple": 1, "tiktok": 1, "workable": 1}
# Sources that show only a newest slice (or an unsorted list read in pages), so ids are remembered
# as a rolling window rather than replaced by each poll.
ROLLING = {"workday", "amazon", "eightfold", "google", "tiktok", "workable"}
# Polled less often than their cycle: Google's results page is ~1.4 MB, and Workable rate-limits
# hard (a day-long block after ~25 requests a minute).
MIN_INTERVAL = {"google": 600, "workable": 1800}
# Always in the 15-minute (cold) cycle: TikTok's whole list is ~7 requests, and Workable rate-limits.
COLD_ONLY = {"tiktok", "workable"}


# ---------------------------------------------------------------- board list

# Company sites that embed a Greenhouse board (?gh_jid=, like careers.withwaymo.com) -> board name.
GH_HOSTS: dict[str, str] = db.kv_get("gh_hosts", {})


def board_key_from_url(url: str) -> str | None:
    u = urlsplit(url)
    host, parts = u.netloc.lower(), [p for p in u.path.split("/") if p]
    if host in GH_HOSTS and "gh_jid=" in u.query:
        return f"greenhouse:{GH_HOSTS[host]}"
    if host in ("amazon.jobs", "www.amazon.jobs"):
        return "amazon:jobs"
    if host == "careers.google.com" or (host == "www.google.com" and u.path.startswith("/about/careers")):
        return "google:careers"
    if host == "jobs.apple.com":
        return "apple:jobs"
    if (host.endswith(".eightfold.ai") or host == "apply.careers.microsoft.com") and "/careers/job" in u.path:
        return f"eightfold:{host}"
    if host == "apply.workable.com" and parts:
        return f"workable:{parts[0]}"
    if "greenhouse.io" in host and parts:
        if parts[0] == "embed":
            m = re.search(r"for=([^&]+)", u.query)
            return f"greenhouse:{m.group(1).lower()}" if m else None
        return f"greenhouse:{parts[0].lower()}"
    if host == "jobs.lever.co" and parts:
        return f"lever:{parts[0].lower()}"
    if host == "jobs.ashbyhq.com" and parts:
        return f"ashby:{parts[0]}"
    if host == "jobs.smartrecruiters.com" and parts:
        return f"smartrecruiters:{parts[0]}"
    if host.endswith("myworkdayjobs.com"):
        segs = [p for p in parts if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
        return f"workday:{host}|{segs[0]}" if segs else None
    return None


def refresh_boards(listings: list[dict]) -> int:
    """Upsert every board Simplify has seen an internship on, plus [extra_boards] from jobs.toml."""
    best: dict[str, tuple[str, float]] = {}
    for l in listings:
        key = board_key_from_url(l.get("url", ""))
        if key and l.get("date_posted", 0) > best.get(key, ("", 0))[1]:
            best[key] = (l.get("company_name", ""), l["date_posted"])
    extra = config.jobs.get().get("extra_boards", {})
    for ats in ("greenhouse", "lever", "ashby"):
        for name in extra.get(ats, []):
            best.setdefault(f"{ats}:{name}", (name, time.time()))  # extras count as hot
    for key, (company, last) in best.items():
        db.conn.execute(
            "INSERT INTO job_boards (key, company, last_intern) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET company = excluded.company, "
            "last_intern = MAX(COALESCE(last_intern, 0), excluded.last_intern)", (key, company, last))
    # TikTok's links aren't mapped to a board (its board is polled in full), so it's added here.
    db.conn.execute("INSERT OR IGNORE INTO job_boards (key, company, last_intern) VALUES ('tiktok:jobs', 'TikTok', 0)")
    return len(best) + 1


async def resolve_gh_hosts(listings: list[dict]) -> None:
    """Find the Greenhouse board behind each company site that embeds one (?gh_jid=), once per site:
    Greenhouse's embed link redirects to one naming the board. Then the board is polled directly."""
    newest: dict[str, tuple[str, float]] = {}
    for l in listings:
        u = urlsplit(l.get("url", ""))
        host, jid = u.netloc.lower(), parse_qs(u.query).get("gh_jid", [""])[0]
        if jid and host not in GH_HOSTS and "greenhouse.io" not in host and l.get("date_posted", 0) > newest.get(host, ("", 0))[1]:
            newest[host] = (jid, l["date_posted"])  # the newest posting is the likeliest still open
    for host, (jid, _) in newest.items():
        try:
            r = await watch.client.get(f"https://boards.greenhouse.io/embed/job_app?token={jid}")
        except httpx.HTTPError:
            continue
        if board := parse_qs(urlsplit(str(r.url)).query).get("for", [""])[0]:
            GH_HOSTS[host] = board.lower()
    db.kv_set("gh_hosts", GH_HOSTS)


# ---------------------------------------------------------------- state

class Watch:
    def __init__(self):
        # Refuse all cookies. The board APIs don't need them, and a jar holding every board's cookies
        # (~6k) is copied and scanned on each request: 65% of clefd's CPU after a few days.
        self.client = httpx.AsyncClient(headers={"User-Agent": UA}, timeout=30, follow_redirects=True,
                                        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])))
        self.sems = {ats: asyncio.Semaphore(n) for ats, n in CONCURRENCY.items()}
        self.etag: dict[str, str | None] = {}
        self.seen: dict[str, set[str]] = {src: set(db.kv_get(f"{src}_seen", [])) for src in LISTINGS}
        self.open: dict[str, set[str]] = {}   # source -> active listing ids, once fetched
        self.last_poll: dict[str, float] = {}  # board key -> when it was last polled
        self.paused: dict[str, float] = db.kv_get("paused", {})  # platform -> until when (it sent a 429)
        self.last_sweep: dict[str, float] = {}   # tier -> time the last full sweep finished
        self.boards_total = 0
        self.polls = 0


watch = Watch()


def _seen_recently(company: str, title: str, url: str = "") -> bool:
    """Same company + title, or the same link, already handled in the last 2 weeks (cross-source dedupe)."""
    row = db.conn.execute(
        "SELECT 1 FROM items WHERE source='jobs' AND ingested > ? AND "
        "((lower(origin)=lower(?) AND lower(title)=lower(?)) OR url = ?)",
        (time.time() - ALERT_KEEP_DAYS * 86400, company, title, url or None)).fetchone()
    return row is not None


async def candidate(p: Posting, via: str) -> None:
    """A new, fresh, intern-titled posting: fetch its details if needed and hand it to Clef."""
    item_id = f"jobs:{p.board}:{p.job_id}"[:200]
    if db.exists(item_id) or _seen_recently(p.company, p.title, p.url):
        return
    ats = p.board.split(":", 1)[0]
    # Listing ids (Simplify's, vanshb03's) aren't the board's job ids, so those are read from their page.
    detail = detail_page if via in LISTINGS else ADAPTERS.get(ats, (None, None))[1]
    if detail and not p.description:
        try:
            async with self_sem("page" if via in LISTINGS else ats):
                await detail(watch.client, p)
        except httpx.HTTPError:
            pass
    if why := grad_only(p):
        print(f"[jobs] skip ({why}): {p.company} | {p.title}", flush=True)
        return
    db.insert_item({"id": item_id, "source": "jobs", "title": p.title, "url": p.url, "origin": p.company,
                    "summary": p.location, "published": p.posted or time.time(),
                    "meta": {"location": p.location, "via": via, "board": p.board,
                             "excerpt": excerpt(p.description),
                             "requirements": requirements(p.description), **p.extra}})
    decider.enqueue(item_id, "jobs", p.posted or time.time())
    bus.publish({"t": "ingest", "source": "jobs", "id": item_id, "title": p.title})
    print(f"[jobs] candidate: {p.company} | {p.title} | {via}", flush=True)


def pause(ats: str, retry_after: str | None) -> None:
    """A platform said 429: leave all of its boards alone for as long as it asks (kept across restarts)."""
    try:
        wait = float(retry_after or 3600)
    except ValueError:
        wait = 3600
    until = time.time() + min(max(wait, 600), 2 * 86400)
    if until > watch.paused.get(ats, 0) + 60:
        watch.paused[ats] = until
        db.kv_set("paused", watch.paused)
        print(f"[jobs] {ats} is rate-limiting us: pausing it for {wait / 3600:.1f} h", flush=True)


def self_sem(ats: str) -> asyncio.Semaphore:
    return watch.sems.get(ats, watch.sems["greenhouse"])


async def poll_board(row) -> None:
    key = row["key"]
    ats, name = key.split(":", 1)
    fetch = ADAPTERS[ats][0]
    if watch.paused.get(ats, 0) > time.time():  # paused since this sweep began
        return
    watch.last_poll[key] = time.time()
    try:
        async with self_sem(ats):
            etag, postings = await fetch(watch.client, name, row["etag"])
    except NotModified:
        if row["failures"]:  # answering again: clear old failures so a later hiccup starts from scratch
            db.conn.execute("UPDATE job_boards SET failures=0, skip_until=0 WHERE key=?", (key,))
        return
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:  # TypeError etc: a page changed shape
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
            return pause(ats, e.response.headers.get("retry-after"))  # the platform's limit, not this board's fault
        failures = row["failures"] + 1
        # Dead or moved boards (404, unreadable data) back off: 1 h, 4 h, then a day. Server errors and
        # timeouts are the platform having a bad hour, not the board: an evening of Workday 521s once put
        # ~850 healthy boards on a day-long backoff. Those back off at most an hour.
        transient = isinstance(e, httpx.TransportError) or (
            isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500)
        skip = time.time() + (3600 if failures < 3 or transient else 4 * 3600 if failures < 6 else 86400) if failures >= 2 else 0
        db.conn.execute("UPDATE job_boards SET failures=?, skip_until=? WHERE key=?", (failures, skip, key))
        if failures == 3:
            print(f"[jobs] {key} failing ({e!r}); backing off", flush=True)
        return
    watch.polls += 1
    now_ids = {p.job_id for p in postings}
    prev = set(json.loads(row["ids"]))
    # Rolling sources show only a slice, so remember a rolling window instead of the full list.
    keep = (now_ids | prev) if ats in ROLLING else now_ids
    if ats in ROLLING and len(keep) > max(500, len(now_ids) + 100):
        keep = now_ids | set(list(prev)[:400])
    db.conn.execute("UPDATE job_boards SET ids=?, etag=?, seeded=1, failures=0, skip_until=0 WHERE key=?",
                    (json.dumps(sorted(keep)), etag, key))
    if not row["seeded"]:
        return  # first look at this board: record what exists, alert on nothing
    max_age = config.jobs.get().get("freshness", {}).get("board_max_age_hours", 24) * 3600
    for p in postings:
        if p.job_id in prev or not INTERN_TITLE.search(p.title):
            continue
        if p.posted and time.time() - p.posted > max_age:
            continue  # new to us, but the board says it's old (reposted / unhidden)
        p.company = row["company"] or name
        await candidate(p, ats)


async def sweep_loop(tier: str) -> None:
    """Poll every board in a tier once per cycle, spread evenly across the cycle."""
    await asyncio.sleep(random.uniform(5, 20))
    while True:
        cfg = config.jobs.get().get("polling", {})
        cycle = cfg.get("hot_cycle_seconds" if tier == "hot" else "cold_cycle_seconds", 180 if tier == "hot" else 900)
        cutoff = time.time() - HOT_DAYS * 86400
        rows = [r for r in db.conn.execute("SELECT * FROM job_boards WHERE skip_until < ?", (time.time(),)).fetchall()
                if ((r["last_intern"] or 0) >= cutoff and r["key"].split(":")[0] not in COLD_ONLY) == (tier == "hot")
                and time.time() - watch.last_poll.get(r["key"], 0) >= MIN_INTERVAL.get(r["key"].split(":")[0], 0)
                and watch.paused.get(r["key"].split(":")[0], 0) < time.time()]
        random.shuffle(rows)
        start = time.time()
        gap = cycle / max(len(rows), 1)
        tasks = []
        for i, row in enumerate(rows):
            tasks.append(asyncio.create_task(poll_board(row)))
            await asyncio.sleep(max(0.0, start + (i + 1) * gap - time.time()))
        await asyncio.gather(*tasks, return_exceptions=True)
        watch.last_sweep[tier] = time.time()
        bus.publish({"t": "jobs_status"})
        await asyncio.sleep(max(0.0, start + cycle - time.time()))


async def listings_loop(src: str) -> None:
    """Catch-all listings. Simplify's are also the source of the board list, refreshed daily."""
    last_board_refresh = db.kv_get("boards_refreshed", 0)
    while True:
        cfg = config.jobs.get()
        try:
            headers = {"If-None-Match": watch.etag[src]} if watch.etag.get(src) else {}
            r = await watch.client.get(LISTINGS[src], headers=headers)
            if r.status_code != 304:
                r.raise_for_status()
                watch.etag[src] = r.headers.get("etag")
                listings = r.json()
                if src == "simplify" and (time.time() - last_board_refresh > 86400 or not watch.boards_total):
                    await resolve_gh_hosts(listings)
                    watch.boards_total = refresh_boards(listings)
                    last_board_refresh = time.time()
                    db.kv_set("boards_refreshed", last_board_refresh)
                    print(f"[jobs] watching {watch.boards_total} boards", flush=True)
                await _listings_new(src, listings, cfg)
        except (httpx.HTTPError, ValueError) as e:
            print(f"[jobs] {src}: {e!r}", flush=True)
        await asyncio.sleep(cfg.get("polling", {}).get("simplify_poll_seconds", 300))


async def _listings_new(src: str, listings: list[dict], cfg: dict) -> None:
    watch.open[src] = {l["id"] for l in listings if l.get("active")}
    max_age = cfg.get("freshness", {}).get(f"{src}_max_age_hours", 6 if src == "simplify" else 12) * 3600
    ids = {l["id"] for l in listings}
    seen = watch.seen[src]
    if not seen:  # first look: record what's there, alert on nothing
        watch.seen[src] = ids
        db.kv_set(f"{src}_seen", sorted(ids))
        return
    for l in listings:
        if l["id"] in seen:
            continue
        seen.add(l["id"])
        if not l.get("active") or not l.get("is_visible", True) or time.time() - l.get("date_posted", 0) > max_age:
            continue
        url = l["url"]
        if urlsplit(url).netloc == "go.vansh.nyc":  # vanshb03's short links redirect to the real posting
            try:
                url = (await watch.client.head(url, follow_redirects=False)).headers.get("location") or url
            except httpx.HTTPError:
                continue
        key = board_key_from_url(url) or "simplify:all"
        p = Posting(key, l["id"], l["company_name"], l["title"], url, "; ".join(l.get("locations") or []),
                    l.get("date_posted"), extra={"terms": l.get("terms"), "category": l.get("category"),
                                                 "degrees": l.get("degrees"), "sponsorship": l.get("sponsorship")})
        await candidate(p, src)
    seen &= ids  # forget listings that were dropped; the freshness check covers re-adds
    db.kv_set(f"{src}_seen", sorted(seen))


# ---------------------------------------------------------------- Clef

ROLES = {
    "swe": "software engineering: backend, full-stack, general SWE, platform, developer tools",
    "ai_ml": "AI / machine learning engineering or research",
    "data": "data science, analytics or data engineering",
    "infra": "infrastructure, cloud, DevOps, SRE, security or systems",
    "quant": "quantitative trading, quant developer or quant research",
    "frontend": "frontend-only, UI or web design engineering",
    "mobile": "iOS or Android mobile app development",
    "hardware": "hardware, electrical, mechanical, firmware or robotics hardware",
    "non_engineering": "not an engineering role: business, sales, marketing, finance, operations, design",
}
TERMS = {
    "spring_2027": "spring 2027 (January to May 2027)",
    "summer_2027": "summer 2027",
    "fall_2027": "fall 2027 (August to December 2027)",
    "year_2028_or_later": "2028 or later",
    "earlier": "fall 2026 or earlier, or already started",
    "unclear": "the posting doesn't say when",
}
QUESTIONS = {
    "internship": {"type": "noul", "instructions": "Is this an internship or co-op program for current students "
                                                   "(not a full-time, new grad or contract role, and not a part-time "
                                                   "on-campus student-worker job at a university)?"},
    "role": {"type": "choice", "instructions": "What kind of role is this?", "criteria": ROLES},
    "term": {"type": "choice", "instructions": "When does this internship take place?", "criteria": TERMS},
    "us": {"type": "noul", "instructions": "Can this role be done in the United States (a US location or US remote)?"},
    "bachelors": {"type": "noul",
                  "instructions": "Is it open to students currently pursuing a bachelor's degree "
                                  "(not PhD-only, master's-only, or for people who have already graduated)?"},
    "fit": {"type": "score",
            "instructions": "How well does the actual work in this internship fit the candidate's skills and interests?",
            "criteria": ["poor: a different field (mechanical, civil, chemistry, sales, quality, construction, etc.)",
                         "weak: engineering-adjacent but not software, data or AI work",
                         "okay: some coding or analysis, but mostly IT, support, business analysis or reporting",
                         "good: real software engineering, data science, ML or infrastructure work",
                         "great: core SWE, AI/ML, infra or quant engineering that closely matches the candidate's background"]},
}


def _ago(ts: float | None) -> str:
    if not ts:
        return "unknown"
    m = (time.time() - ts) / 60
    return f"{m:.0f} minutes ago" if m < 90 else f"{m / 60:.1f} hours ago"


def state(item: dict) -> dict:
    m = item["meta"]
    s = {
        "candidate": config.jobs.get().get("profile", {}).get("candidate", ""),
        "company": item["origin"],
        "title": item["title"],
        "location": m.get("location") or "not stated",
        "posted": _ago(item["published"]),
    }
    for k in ("terms", "category", "degrees", "commitment", "employment"):
        if m.get(k):
            s[k] = m[k]
    if m.get("excerpt"):
        s["description_excerpt"] = m["excerpt"]
    return s


def interpret(item: dict, a: dict) -> dict:
    cfg = config.jobs.get().get("match", {})
    role, term = a["role"]["choice"], a["term"]["choice"]
    checks = {
        "internship": a["internship"]["noul"] >= cfg.get("min_internship", 0.75),
        "role": role in cfg.get("roles", ["swe", "ai_ml", "data", "infra", "quant"]),
        "term": term in cfg.get("terms", list(TERMS)),
        "us": a["us"]["noul"] >= cfg.get("min_us", 0.5),
        "bachelors": a["bachelors"]["noul"] >= cfg.get("min_bachelors", 0.4),
    }
    match = all(checks.values())
    failed = [k for k, ok in checks.items() if not ok]
    fit = a["fit"]["score"]
    if match:
        tier, tag = directory.classify(item["origin"], item["meta"].get("board", ""))
        loop = asyncio.get_running_loop()
        if pushes(tier, fit, None):  # odds aren't known yet, so this is the top-company push
            loop.create_task(notify_match(item, term, tag))
        loop.create_task(assess_odds(item["id"], push=True))  # may push as "best odds" instead
        bus.publish({"t": "jobs_changed"})
    return {
        "label": "match" if match else "skip",
        "confidence": a["role"]["probabilities"][role],
        "score": fit,
        "flag": 1.0 if match else 0.0,
        "path": f"JOBS > {role.upper()} > {'MATCH' if match else 'SKIP ' + failed[0].upper()}",
        "show": match,
    }


register("jobs", Spec(QUESTIONS, state, interpret))


# ---------------------------------------------------------------- notifications

TERM_LABEL = {"spring_2027": "Spring '27", "summer_2027": "Summer '27", "fall_2027": "Fall '27",
              "year_2028_or_later": "2028+", "unclear": ""}


async def notify_match(item: dict, term: str, tag: str, emoji: str = "briefcase") -> None:
    m = item["meta"]
    when = TERM_LABEL.get(term, "")
    await ntfy(f"{item['origin']}: {item['title']}",
               " · ".join(x for x in (when, tag, m.get("location"), f"posted {_ago(item['published'])}") if x),
               click=item["url"], tags=[emoji], priority=4)


def lists(tier: str, fit: float | None, odds: float | None) -> tuple[bool, bool]:
    """(top, best odds): the lists a match is on besides Latest. Top is every top-company match, so
    the list agrees with the "top" chip; the fit cutoff only decides which of them push."""
    oc = config.jobs.get().get("odds", {})
    top = tier == "top"
    best = fit is not None and odds is not None and fit >= oc.get("min_fit", 2.5) and odds >= oc.get("min_odds", 3.1)
    return top, best


def pushes(tier: str, fit: float | None, odds: float | None) -> bool:
    """Whether a match buzzes the phone: a top company with a good fit; best odds too if [odds] push is on."""
    top, best = lists(tier, fit, odds)
    good_fit = fit is not None and fit >= config.jobs.get().get("ranking", {}).get("push_min_fit", 2.5)
    return (top and good_fit) or (best and pushes_odds())


def pushes_odds() -> bool:
    """Whether Best odds matches buzz the phone too (off: only Top does)."""
    return bool(config.jobs.get().get("odds", {}).get("push", False))


# ---------------------------------------------------------------- best odds
# Matches only get a second, smaller Clef request: the posting's requirements against the resume
# (config/resume.txt, git-ignored), how many applicants it draws, and which class years it's for.
# Kept out of the main request, which is already ~1,300 of its 2,048 tokens.

RESUME = config.CONFIG_DIR / "resume.txt"
GEORGIA = re.compile(r"(?i)\b(atlanta|georgia|alpharetta|marietta|kennesaw|norcross|sandy springs|peachtree)\b|,\s*GA\b")
ODDS_WINDOW = 7 * 86400   # matches this recent get assessed if they missed it (Clef down, or older)
PUSH_WINDOW = 3600        # a late assessment never pushes a match found longer ago than this


def odds_questions() -> dict:
    grad = config.jobs.get().get("odds", {}).get("graduation", "May 2028")
    return {
        "qualified": {"type": "score",
                      "instructions": "Judging the posting's requirements against the student's resume, "
                                      "how strong an applicant is this student?",
                      "criteria": ["missing a hard requirement: a degree, major, class year, clearance or experience the resume doesn't show",
                                   "weak: the posting wants skills or experience the resume barely shows",
                                   "fair: meets the basic requirements, but nothing on the resume stands out for this work",
                                   "strong: meets the requirements and has directly relevant experience or projects",
                                   "standout: the resume closely matches the posting's stack and the work itself"]},
        "competition": {"type": "score",
                        "instructions": "How many applicants will this internship draw, compared with other software internships?",
                        "criteria": ["a flood: a famous big tech company, AI lab, quant firm or hot startup that students everywhere target",
                                     "many: a well-known tech or finance company",
                                     "moderate: an established company students know but don't usually target, or a mid-size tech company",
                                     "few: a non-tech company, a regional or little-known company, or a small startup"]},
        "year": {"type": "choice", "instructions": "Which students is this internship for?",
                 "criteria": {"early": "a program specifically for first- or second-year students (freshmen and sophomores)",
                              "any": "undergraduates in general, juniors or rising seniors, or the posting doesn't say",
                              "final": f"only students graduating before {grad}"}},
    }


def odds_state(item: dict) -> dict:
    m = item["meta"]
    try:
        resume = RESUME.read_text().strip()
    except FileNotFoundError:
        resume = config.jobs.get().get("profile", {}).get("candidate", "")
    s = {"resume": resume, "company": item["origin"], "title": item["title"],
         "location": m.get("location") or "not stated",
         "posting_requirements": m.get("requirements") or m.get("excerpt") or "not available"}
    if yc := directory.yc_record(item["origin"], m.get("board", "")):
        s["company_info"] = f"Y Combinator startup ({yc['batch']}), about {yc['team']} people"
    return s


def odds_of(o: dict | None, tier: str, location: str) -> tuple[float | None, list[str]]:
    """Rank for "best odds" from Clef's answers, and the reasons worth showing."""
    if not o:
        return None, []
    q, c, year = o["qualified"], o["competition"], o["year"]
    if tier == "top":
        c = min(c, 0.5)  # Clef sometimes underrates how many people apply to a listed top company
    ga = bool(GEORGIA.search(location or ""))
    early, final = year.get("early", 0), year.get("final", 0)
    score = q + 0.8 * (c - 1.5) + 0.5 * early - 2.0 * final + (0.4 if ga else 0)
    why = [w for w, on in (("strong match", q >= 3), ("fewer applicants", c >= 2), ("early-years program", early >= 0.5),
                           ("Georgia", ga)) if on]
    return round(score, 3), why


_assessing: set[str] = set()


async def assess_odds(item_id: str, push: bool) -> None:
    """Ask Clef about a match's odds, save them, and push if it's a best-odds match found just now."""
    if item_id in _assessing:
        return
    _assessing.add(item_id)
    try:
        await asyncio.sleep(0)  # let the decider save the match first
        item = db.get_item(item_id)
        if not item or item["label"] != "match":
            return
        try:
            a = (await decider.ask(odds_state(item), odds_questions()))["answers"]
        except Exception as e:  # odds are a bonus: never let them break anything
            print(f"[jobs] odds failed for {item_id}: {e!r}", flush=True)
            return
        o = {"qualified": a["qualified"]["score"], "competition": a["competition"]["score"],
             "year": a["year"]["probabilities"], "at": time.time()}
        db.conn.execute("UPDATE items SET answers = json_set(COALESCE(answers, '{}'), '$.odds', json(?)) WHERE id = ?",
                        (json.dumps(o), item_id))
        ans = item.get("answers") or {}
        tier, _ = directory.classify(item["origin"], item["meta"].get("board", ""))
        odds, why = odds_of(o, tier, item["meta"].get("location", ""))
        fit = ans.get("fit", {}).get("score")
        print(f"[jobs] odds {odds:.2f} (q {o['qualified']:.1f} c {o['competition']:.1f}): {item['origin']} | {item['title']}",
              flush=True)
        already = pushes(tier, fit, None)  # pushed as a top company when Clef matched it
        if push and not already and pushes(tier, fit, odds) and time.time() - item["ingested"] < PUSH_WINDOW:
            await notify_match(item, ans.get("term", {}).get("choice", ""), " · ".join(["best odds", *why]), "dart")
        bus.publish({"t": "jobs_changed"})
    finally:
        _assessing.discard(item_id)


# ---------------------------------------------------------------- taken down

# Board APIs that list every open posting, so a match missing from its board was taken down.
# SmartRecruiters lists the first 100 (complete when fewer come back); Apple's internships team is read
# in full. Workday shows only the newest 20, so each Workday match is looked up on its own.
FULL_LIST = {"greenhouse", "lever", "ashby", "smartrecruiters", "apple"}


def taken_down(rows) -> tuple[set[str], set[str], dict[str, str]]:
    """(closed, checked, suspects) among these match rows. Unchecked ones (Workday, a board with no
    list yet) are left as they are. Suspects (id -> url to check) are Workday matches and ones Simplify
    marked inactive (it's sometimes wrong): their own page or API decides."""
    closed, checked, boards, suspects = set(), set(), {}, {}
    for r in rows:
        meta = json.loads(r["meta"])
        board = meta.get("board", "")
        prefix = f"jobs:{board}:"
        if not r["id"].startswith(prefix):
            continue
        job_id = r["id"][len(prefix):]
        if meta.get("via") in LISTINGS:  # its id is the listing's, so ask that listing
            if meta["via"] not in watch.open:
                continue
            if job_id not in watch.open[meta["via"]]:
                suspects[r["id"]] = r["url"]
                continue
            open_now = True
        elif board.startswith("workday:"):
            host, site = board.split(":", 1)[1].split("|", 1)
            suspects[r["id"]] = f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}{job_id}"
            continue
        else:
            ats = board.split(":", 1)[0]
            if board not in boards:
                row = db.conn.execute("SELECT ids, seeded FROM job_boards WHERE key=?", (board,)).fetchone()
                ids = set(json.loads(row["ids"])) if row and row["seeded"] else set()
                # An empty list is more likely a glitch than every posting closing at once.
                usable = ats in FULL_LIST and ids and (ats != "smartrecruiters" or len(ids) < 100)
                boards[board] = ids if usable else None
            if boards[board] is None:
                continue
            open_now = job_id in boards[board]
        checked.add(r["id"])
        if not open_now:
            closed.add(r["id"])
    return closed, checked, suspects


GONE_TEXT = re.compile(r"(?i)no longer (accepting|available|open)|position (has been )?(filled|closed)|"
                       r"job (is )?(not found|closed|no longer)|posting (has )?(expired|closed)|has expired|been removed")
_gone: dict[str, tuple[float, bool | None]] = {}   # item id -> (checked at, verdict)


async def page_gone(item_id: str, url: str) -> bool | None:
    """True if the posting's page says it's gone, False if it's clearly still up, None if unsure.
    A gone verdict is kept; the others are rechecked every few hours."""
    if item_id in _gone and (_gone[item_id][1] or time.time() - _gone[item_id][0] < 6 * 3600):
        return _gone[item_id][1]
    verdict = None
    try:
        async with self_sem("page"):
            if "/wday/cxs/" in url:  # Workday's posting API (some tenants refuse it: 403, unsure)
                r = await watch.client.get(url, headers={"Accept": "application/json"})
                if r.status_code in (404, 410):
                    verdict = True
                elif r.is_success:
                    verdict = (r.json().get("jobPostingInfo") or {}).get("canApply") is False
            elif jid := parse_qs(urlsplit(url).query).get("gh_jid", [""])[0]:
                r = await watch.client.get(f"https://boards.greenhouse.io/embed/job_app?token={jid}")
                board = parse_qs(urlsplit(str(r.url)).query).get("for", [""])[0]
                if not board:
                    verdict = True  # Greenhouse no longer knows the job
                else:
                    r = await watch.client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}")
                    verdict = r.status_code == 404 or (False if r.is_success else None)
            elif not urlsplit(url).netloc.lower().endswith(NO_PAGE_FETCH):
                r = await watch.client.get(url)
                if r.status_code in (404, 410):
                    verdict = True
                elif r.is_success and GONE_TEXT.search(_text(r.text)):
                    verdict = True
    except (httpx.HTTPError, ValueError):
        pass
    _gone[item_id] = (time.time(), verdict)
    return verdict


async def closed_loop() -> None:
    """Every few minutes, hide matches whose posting was taken down (and bring back any that return)."""
    while "simplify" not in watch.open:
        await asyncio.sleep(10)
    while True:
        rows = db.conn.execute("SELECT id, meta, url FROM items WHERE source='jobs' AND label='match' AND ingested > ?",
                               (time.time() - ODDS_WINDOW,)).fetchall()
        closed, checked, suspects = taken_down(rows)
        for item_id, url in suspects.items():
            if (gone := await page_gone(item_id, url)) is not None:
                checked.add(item_id)
                if gone:
                    closed.add(item_id)
        known = {r[0] for r in db.conn.execute("SELECT id FROM job_closed")}
        new, back = closed - known, (known & checked) - closed
        db.conn.executemany("INSERT OR IGNORE INTO job_closed (id, at) VALUES (?, ?)", [(i, time.time()) for i in new])
        db.conn.executemany("DELETE FROM job_closed WHERE id=?", [(i,) for i in back])
        if new or back:
            print(f"[jobs] taken down: {len(new)} new, {len(back)} back up", flush=True)
            bus.publish({"t": "jobs_changed"})
        await asyncio.sleep(300)


async def odds_loop() -> None:
    """Catch up on matches without odds: everything recent at startup, then anything missed."""
    await asyncio.sleep(30)
    while True:
        rows = db.conn.execute(
            "SELECT id FROM items WHERE source='jobs' AND label='match' AND ingested > ? "
            "AND json_extract(answers, '$.odds') IS NULL ORDER BY ingested DESC",
            (time.time() - ODDS_WINDOW,)).fetchall()
        for (item_id,) in rows:
            await assess_odds(item_id, push=True)  # pushes only if found within PUSH_WINDOW
            await asyncio.sleep(0.5)  # leave room for live decisions
        await asyncio.sleep(300)


# ---------------------------------------------------------------- panel

def matches(hours: float = 168) -> list[dict]:
    """Newest first, with the company tier and which lists (top, best odds) each match is on.
    Matches found in the last `hours`, plus every applied match ever (the full applied history)."""
    rows = db.conn.execute(
        "SELECT i.id, title, origin, url, published, ingested, meta, answers, a.at AS applied FROM items i "
        "LEFT JOIN job_applied a ON a.id = i.id LEFT JOIN job_closed c ON c.id = i.id "
        "WHERE source='jobs' AND label='match' AND (a.id IS NOT NULL OR (ingested > ? AND c.id IS NULL)) "
        "ORDER BY ingested DESC",  # taken-down postings drop off, except from the applied history
        (time.time() - hours * 3600,)).fetchall()
    out = []
    for r in rows:
        meta, ans = json.loads(r["meta"]), json.loads(r["answers"] or "{}")
        tier, tag = directory.classify(r["origin"], meta.get("board", ""))
        fit = ans.get("fit", {}).get("score")
        odds, why = odds_of(ans.get("odds"), tier, meta.get("location", ""))
        top, best = lists(tier, fit, odds)
        out.append({"id": r["id"], "company": r["origin"], "title": r["title"], "url": r["url"],
                    "location": meta.get("location", ""), "via": meta.get("via", ""),
                    "posted": r["published"], "found": r["ingested"],
                    "role": ans.get("role", {}).get("choice"), "term": TERM_LABEL.get(ans.get("term", {}).get("choice"), ""),
                    "tier": tier, "tag": tag, "fit": fit, "applied": r["applied"],
                    "odds": odds, "why": why, "top": top, "best": best, "pushed": pushes(tier, fit, odds)})
    return out


def set_applied(item_id: str, applied: bool) -> bool:
    if not db.conn.execute("SELECT 1 FROM items WHERE id=? AND source='jobs' AND label='match'", (item_id,)).fetchone():
        return False
    if applied:
        db.conn.execute("INSERT OR IGNORE INTO job_applied (id, at) VALUES (?, ?)", (item_id, time.time()))
    else:
        db.conn.execute("DELETE FROM job_applied WHERE id=?", (item_id,))
    bus.publish({"t": "jobs_changed"})
    return True


def today_start() -> float:
    """Local midnight (the laptop's timezone), where "today's best" starts."""
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def status() -> dict:
    counts = dict(db.conn.execute(
        "SELECT CASE WHEN last_intern >= ? THEN 'hot' ELSE 'cold' END, COUNT(*) FROM job_boards GROUP BY 1",
        (time.time() - HOT_DAYS * 86400,)).fetchall())
    seeded = db.conn.execute("SELECT COUNT(*) FROM job_boards WHERE seeded=1").fetchone()[0]
    today = db.conn.execute("SELECT COUNT(*) FROM items WHERE source='jobs' AND ingested > ?",
                            (time.time() - 86400,)).fetchone()[0]
    return {"boards": counts, "seeded": seeded, "last_sweep": watch.last_sweep, "checked_24h": today,
            "today_start": today_start(),
            "ntfy": bool(os.environ.get("NTFY_TOPIC"))}


def run_tasks() -> list:
    return [*(listings_loop(src) for src in LISTINGS), sweep_loop("hot"), sweep_loop("cold"), companies_loop(),
            odds_loop(), closed_loop()]
