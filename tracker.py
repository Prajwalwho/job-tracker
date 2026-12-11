#!/usr/bin/env python3
"""
SDE / backend job tracker.
Polls each company's careers system, keeps software/backend internship and entry-level roles
located in India only, and rewrites README.md with the newest postings on top.
"""
import datetime as dt
import hashlib
import html
import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
SEEN_F, DETECT_F = STATE / "seen.json", STATE / "detected.json"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
      "Accept-Language": "en-US,en;q=0.9"}
WD_SLOTS = threading.Semaphore(1)  # Workday rate-limits hard (429), so one request at a time across all tenants
TIMEOUT = 25
REDETECT_DAYS = 7

# ---------------- what counts as a match (edit freely) ----------------
ROLE = re.compile(r"\b(software|sde|swe|developer|backend|back[- ]end|full[- ]?stack|programmer|engineer|engineering|"
                  r"technology analyst|c\+\+|java|golang|python|platform|infrastructure|sre|devops|quant(?:itative)? developer|"
                  r"it officer|specialist officer|specialist cadre|information technology)\b", re.I)
EXCLUDE = re.compile(r"\b(senior|sr|staff|principal|lead|manager|director|head|vp|vice president|architect|distinguished|"
                     r"(?:sde|engineer|developer)\s*-?\s*(?:ii|iii|iv|2|3|4)|sales|marketing|recruiter|recruiting|talent acquisition|account\w*|legal|"
                     r"mechanical|civil|electrical|analog|rf|layout|verification|validation|hardware|manufacturing|physical design)\b", re.I)
INTERN = re.compile(r"\b(intern|interns|internship|trainee|apprentice|apprenticeship|co-?op|summer analyst|summer associate)\b", re.I)
ENTRY = re.compile(r"\b(graduate|new grad|fresher|campus|university|entry[- ]level|early career|junior|associate|analyst|"
                   r"(?:sde|engineer|developer)\s*-?\s*(?:1|i)|0\s*-\s*[12] years?|officer|recruitment)\b", re.I)
# Location rule: India only. A role is kept if any of its locations is in India. Remote-only and
# foreign roles are dropped. Roles with no location at all go to a hidden "location not listed" section.
# Word boundaries matter: without them "india" also matched "Indiana" (that is how Salesforce US got in).
INDIA = re.compile(r"\b(?:india|ind|bengaluru|bangalore|hyderabad|pune|mumbai|chennai|gurugram|gurgaon|noida|delhi|ncr|"
                   r"kolkata|ahmedabad|jaipur|kochi|coimbatore|thiruvananthapuram|trivandrum|chandigarh|mohali|indore|"
                   r"vadodara|surat|nagpur|bhubaneswar|lucknow|mysore|mysuru|gandhinagar|thane|karnataka|telangana|"
                   r"maharashtra|tamil nadu|haryana|uttar pradesh|gujarat|kerala|west bengal)\b", re.I)
FOREIGN = re.compile(r"united states|\busa\b|north america|latin america|south america|latam|canada|united kingdom|\buk\b|"
                     r"england|london|ireland|dublin|europe|emea|germany|berlin|munich|france|paris|spain|madrid|"
                     r"netherlands|amsterdam|poland|warsaw|krakow|romania|czech|prague|portugal|lisbon|switzerland|zurich|"
                     r"sweden|stockholm|denmark|israel|tel aviv|singapore|japan|tokyo|china|shanghai|beijing|hong kong|"
                     r"taiwan|korea|seoul|australia|sydney|melbourne|new zealand|philippines|manila|vietnam|malaysia|"
                     r"indonesia|thailand|mexico|brazil|argentina|colombia|chile|costa rica|uae|dubai|saudi|south africa|"
                     r"egypt|new york|\bnyc\b|san francisco|bay area|silicon valley|seattle|austin|boston|chicago|toronto|vancouver|"
                     r"mountain view|sunnyvale|palo alto|menlo park|san jose|redmond|los angeles|denver|atlanta|"
                     r"washington|new jersey|california|texas|armenia|yerevan|hungary|budapest|turkey|istanbul|pakistan|bangladesh", re.I)
US = re.compile(r"\bU\.S\.?|\bUS\b|\bUSA\b|,\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|"
                r"MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b")
PAGE_NOISE = re.compile(r"\b(view|see|all|explore|browse|search|join|learn|teams?|life at|culture|blog|benefits)\b", re.I)
WORKDAY_TERMS = ["intern", "software engineer"]  # fewer searches = fewer 429s
# A real job posting link (used by the page scan so blog posts and marketing pages are skipped).
JOBLINK = re.compile(r"/(?:job|jobs|position|positions|opening|openings|requisition|vacancy|vacancies)/|"
                     r"[?&](?:jobid|job_id|gh_jid|lever-|id)=|/\d{5,}", re.I)


# ---------------- helpers ----------------
def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.isoformat(timespec="seconds")


def age_days(s):
    try:
        return (now() - dt.datetime.fromisoformat(s)).total_seconds() / 86400
    except Exception:
        return 999


def load(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def get(url, **kw):
    r = requests.get(url, headers=UA, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def job(id_, title, loc, url, posted=None):
    clean = lambda x: " ".join(str(x or "").split())
    return {"id": id_, "title": clean(title), "loc": clean(loc), "url": url, "posted": posted}


def short(e):
    return str(e).split("\n")[0][:120]


# ---------------- fetchers, one per careers system ----------------
def greenhouse(slug):
    d = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()
    return [job(f"gh:{j['id']}", j["title"], (j.get("location") or {}).get("name"), j["absolute_url"],
                j.get("first_published") or j.get("updated_at")) for j in d.get("jobs", [])]


def lever(slug):
    d = get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json()
    ms = lambda v: iso(dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc)) if v else None
    return [job(f"lv:{j['id']}", j["text"], (j.get("categories") or {}).get("location"), j["hostedUrl"],
                ms(j.get("createdAt"))) for j in d]


def ashby(slug):
    d = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json()
    return [job(f"ab:{j['id']}", j["title"], j.get("location"), j.get("jobUrl"), j.get("publishedAt"))
            for j in d.get("jobs", [])]


def smartrecruiters(slug):
    out, off = [], 0
    while True:
        d = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                params={"limit": 100, "offset": off, "country": "in"}).json()
        for j in d.get("content", []):
            l = j.get("location") or {}
            out.append(job(f"sr:{j['id']}", j["name"], ", ".join(x for x in (l.get("city"), l.get("country")) if x),
                           f"https://jobs.smartrecruiters.com/{slug}/{j['id']}", j.get("releasedDate")))
        off += 100
        if off >= d.get("totalFound", 0) or off >= 1000:
            return out


def wd_call(method, url, body=None):
    """One Workday request, throttled, retried with backoff on 429."""
    for attempt in range(5):
        with WD_SLOTS:
            r = requests.request(method, url, json=body, headers={**UA, "Accept": "application/json"}, timeout=TIMEOUT)
            time.sleep(3)
        if r.status_code != 429:
            r.raise_for_status()
            return r.json()
        time.sleep(int(r.headers.get("Retry-After") or 0) or 5 * 2 ** attempt + random.random() * 3)
    r.raise_for_status()


def workday(url):
    m = re.match(r"https://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", url)
    tenant, wd, site = m.groups()
    host = f"https://{tenant}.{wd}.myworkdayjobs.com"
    api = f"{host}/wday/cxs/{tenant}/{site}"
    out = {}
    for q in WORKDAY_TERMS:
        off, total = 0, None
        while off < 100:
            d = wd_call("POST", f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": off, "searchText": q})
            total = total or d.get("total", 0)
            posts = d.get("jobPostings", [])
            for j in posts:
                p = j.get("externalPath", "")
                out[p] = job(f"wd:{tenant}:{p}", j.get("title"), j.get("locationsText"), f"{host}/en-US/{site}{p}")
            off += 20
            if not posts or off >= total:
                break
    # "3 Locations" hides the cities, so open those jobs to read the real list (only for matching titles).
    for p, j in out.items():
        if re.match(r"\d+\s+locations", j["loc"], re.I) and title_ok(j["title"]):
            try:
                info = wd_call("GET", f"{api}{p}").get("jobPostingInfo", {})
                j["loc"] = "; ".join(x for x in [info.get("location"), *(info.get("additionalLocations") or [])] if x)
            except Exception:
                pass
    return list(out.values())


def amazon(_slug):
    out = {}
    for q in ("software", "intern", "sde"):
        d = get("https://www.amazon.jobs/en/search.json",
                params={"base_query": q, "normalized_country_code[]": "IND", "result_limit": 100, "sort": "recent"}).json()
        for j in d.get("jobs", []):
            out[j["id_icims"]] = job(f"az:{j['id_icims']}", j["title"], j.get("normalized_location") or j.get("location"),
                                     "https://www.amazon.jobs" + j["job_path"], j.get("posted_date"))
    return list(out.values())


def page(url):
    """Fallback: collect links on the careers page whose text looks like a job title."""
    r = get(url)
    out = {}
    for href, inner in re.findall(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', r.text, re.I | re.S):
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", inner)).split())
        if 6 <= len(text) <= 120 and ROLE.search(text) and not PAGE_NOISE.search(text):
            u = urljoin(r.url, href)
            if not JOBLINK.search(u) or (not INDIA.search(f"{text} {u}") and (FOREIGN.search(f"{text} {u}") or US.search(text))):
                continue
            out[u] = job("pg:" + hashlib.sha1(u.encode()).hexdigest()[:16], text, "", u)
    return list(out.values())


FETCH = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters,
         "workday": workday, "amazon": amazon}

# ---------------- auto-detect which system a careers page uses ----------------
SIGNS = [
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)"),
    ("lever", r"jobs\.lever\.co/([\w.-]+)"),
    ("ashby", r"jobs\.ashbyhq\.com/([\w.-]+)"),
    ("smartrecruiters", r"(?:careers|jobs)\.smartrecruiters\.com/([\w-]+)"),
    ("workday", r"(https://[\w-]+\.wd\d+\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?[\w-]+)"),
]
BAD_SLUGS = {"embed", "v1", "jobs", "job_board", "js", "en-us", "search"}


def guesses(name):
    words = re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", "", name).lower())
    return list(dict.fromkeys(["".join(words), "-".join(words)])) if words else []


def detect(c):
    stamp = iso(now())
    try:
        r = get(c["careers"])
        text = "\n".join([r.url, *(h.headers.get("Location", "") for h in r.history), r.text])
    except Exception:
        text = ""
    for ats, pat in SIGNS:
        for m in re.finditer(pat, text, re.I):
            if m.group(1).lower() not in BAD_SLUGS:
                return {"ats": ats, "slug": m.group(1), "how": "found on careers page", "at": stamp}
    # Guess the board name; accept only if it has India/remote jobs (avoids same-name companies abroad).
    for cand in guesses(c["name"]):
        for ats in ("greenhouse", "lever", "ashby"):
            try:
                found = FETCH[ats](cand)
            except Exception:
                continue
            if any(INDIA.search(j["loc"]) for j in found):
                return {"ats": ats, "slug": cand, "how": "guessed, verify it is the right company", "at": stamp}
    return {"ats": "page", "slug": None, "how": "scanning careers page links", "at": stamp}


def fetch_for(c, ats, slug):
    return page(c["careers"]) if ats == "page" else FETCH[ats](slug)


def run_company(c, detected):
    errs = []
    if c.get("ats"):
        try:
            return c["name"], c["ats"], "pinned", fetch_for(c, c["ats"], c.get("slug")), None, None
        except Exception as e:
            if "429" in str(e):
                return c["name"], c["ats"], "pinned", None, f"rate-limited, will retry next run: {short(e)}", None
            errs.append(f"pinned {c['ats']}: {short(e)}")
    d = dict(detected.get(c["name"]) or {})
    if not d or d.get("failed") or age_days(d.get("at", "")) > REDETECT_DAYS:
        d = detect(c)
    try:
        jobs = fetch_for(c, d["ats"], d.get("slug"))
        d.pop("failed", None)
        return c["name"], d["ats"], d["how"], jobs, "; ".join(errs) or None, d
    except Exception as e:
        d["failed"] = True
        errs.append(f"{d['ats']}: {short(e)}")
        return c["name"], d["ats"], d["how"], None, "; ".join(errs), d


# ---------------- filtering ----------------
def title_ok(title):
    return bool(ROLE.search(title)) and not EXCLUDE.search(title)


def where(j):
    """'india' if an Indian location is named, 'unknown' if no location is given, None otherwise."""
    loc = (j.get("loc") or "").strip()
    if INDIA.search(loc):
        return "india"
    if loc in ("", "—", "-") or re.fullmatch(r"\d+\s+locations?", loc, re.I):
        # No location field: look for an Indian city in the title or link (e.g. Synopsys ".../job/pune/...").
        text = f'{j.get("title", "")} {j.get("url", "")}'
        if INDIA.search(text):
            return "india"
        if FOREIGN.search(text) or US.search(j.get("title", "")):
            return None  # e.g. "Software Engineer Intern, 2027 Summer U.S."
        return "india" if j.get("hq") == "india" else "unknown"  # Indian company, no location given
    return None  # another country, "Remote", "Any SpaceX Site", etc.


def keep(j, hq=None):
    return title_ok(j["title"]) and where({**j, "hq": hq}) is not None


def kind(title):
    return "intern" if INTERN.search(title) else "entry" if ENTRY.search(title) else "other"


# ---------------- output ----------------
def fmt(s):
    return dt.datetime.fromisoformat(s).astimezone(IST).strftime("%d %b %I:%M %p")


def esc(s):
    return (s or "").replace("|", "\\|")


def render_readme(seen, n_ok, n_all):
    rows = sorted((v for v in seen.values() if v.get("open")),
                  key=lambda v: (v["first_seen"], v.get("posted") or ""), reverse=True)

    india = [v for v in rows if where(v) == "india"]
    unknown = [v for v in rows if where(v) == "unknown"]

    def table(k, limit=400, pool=None):
        items = [v for v in (india if pool is None else pool) if k is None or v["kind"] == k][:limit]
        if not items:
            return "_Nothing open right now._\n"
        out = ["| Found | Company | Role | Location |", "|---|---|---|---|"]
        for v in items:
            fresh = "🆕 " if age_days(v["first_seen"]) < 1 else ""
            star = "⭐ " if v.get("priority") else ""
            out.append(f"| {fresh}{fmt(v['first_seen'])} | {star}{esc(v['company'])} | "
                       f"[{esc(v['title'])}]({v['url']}) | {esc(v['loc']) or '—'} |")
        return "\n".join(out) + "\n"

    count = {k: sum(v["kind"] == k for v in india) for k in ("intern", "entry", "other")}
    setup = (ROOT / "docs" / "SETUP.md").read_text() if (ROOT / "docs" / "SETUP.md").exists() else ""
    return f"""# 🎯 SDE & Backend Job Tracker

Updated **{now().astimezone(IST).strftime('%d %b %Y, %I:%M %p')} IST** · {n_ok}/{n_all} companies actually read ·
{count['intern']} internships · {count['entry']} entry-level · {count['other']} other · India only

Newest on top. 🆕 = found in the last 24 hours. ⭐ = priority company. Per-company details: [STATUS.md](STATUS.md)

## Internships
{table('intern')}
## Entry-level and new grad
{table('entry')}
<details><summary><b>Other matching roles</b> (no level in the title, so check the JD for years of experience)</summary>

{table('other')}
</details>

<details><summary><b>Location not listed</b> ({len(unknown)}, could be India or abroad, open the link to check)</summary>

{table(None, pool=unknown)}
</details>

---
{setup}"""


def render_status(status, meta):
    out = ["# Company status", "", "❌ = fetch failed · ⚠️ = page scan found no job links (likely a JavaScript site, check it by hand)", "",
           "| Company | Careers page | Method | Jobs seen | Matches | Note |", "|---|---|---|---|---|---|"]
    for name, ats, how, n, hits, err in sorted(status, key=lambda s: (s[5] is None, s[0].lower())):
        flag = "❌ " if err and n == "—" else "⚠️ " if ats == "page" and n == 0 else ""
        out.append(f"| {flag}{esc(name)} | [link]({meta[name]['careers']}) | {ats} ({how}) | {n} | {hits} | {esc(err or '')} |")
    return "\n".join(out) + "\n"


def notify(items):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (tok and chat and items):
        return
    for i in range(0, len(items), 10):
        lines = [f"🆕 {len(items)} new role(s)"] if i == 0 else []
        lines += [f"• {v['company']}: {v['title']} ({v['loc'] or '?'})\n{v['url']}" for v in items[i:i + 10]]
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": "\n\n".join(lines), "disable_web_page_preview": True}, timeout=20)
        except Exception as e:
            print("telegram failed:", short(e))


def main():
    companies = yaml.safe_load((ROOT / "companies.yaml").read_text())
    meta = {c["name"]: c for c in companies}
    STATE.mkdir(exist_ok=True)
    first_run = not SEEN_F.exists()
    seen, detected = load(SEEN_F, {}), load(DETECT_F, {})
    ts = iso(now())

    with ThreadPoolExecutor(12) as ex:
        results = list(ex.map(lambda c: run_company(c, detected), companies))

    status, new_keys, open_ids = [], [], set()
    for name, ats, how, jobs, err, det in results:
        if det:
            detected[name] = det
        if jobs is None:  # fetch failed: keep its previously open jobs listed
            open_ids |= {k for k, v in seen.items() if v["company"] == name and v.get("open")}
            status.append((name, ats, how, "—", "—", err))
            continue
        hits = 0
        for j in jobs:
            if not keep(j, meta[name].get("hq")):
                continue
            hits += 1
            rec = seen.get(j["id"])
            if rec is None:
                rec = seen[j["id"]] = {"company": name, "first_seen": ts}
                new_keys.append(j["id"])
            rec.update(title=j["title"], loc=j["loc"], url=j["url"], posted=j["posted"], kind=kind(j["title"]),
                       last_seen=ts, priority=bool(meta[name].get("priority")), hq=meta[name].get("hq"))
            open_ids.add(j["id"])
        status.append((name, ats, how, len(jobs), hits, err))

    for k, v in list(seen.items()):
        v["open"] = k in open_ids
        if not v["open"] and age_days(v.get("last_seen", ts)) > 60:
            del seen[k]

    n_ok = sum(1 for s in status if s[3] != "—" and not (s[1] == "page" and s[3] == 0))
    (ROOT / "README.md").write_text(render_readme(seen, n_ok, len(companies)))
    (ROOT / "STATUS.md").write_text(render_status(status, meta))
    SEEN_F.write_text(json.dumps(seen, indent=1, sort_keys=True, ensure_ascii=False))
    DETECT_F.write_text(json.dumps(detected, indent=1, sort_keys=True))

    fresh = [seen[k] for k in new_keys if seen[k]["kind"] in ("intern", "entry") and where(seen[k]) == "india"]
    print(f"{n_ok}/{len(companies)} companies ok, {len(new_keys)} new matches ({len(fresh)} intern/entry)")
    if not first_run:
        notify(sorted(fresh, key=lambda v: (not v.get("priority"), v["kind"] != "intern")))


if __name__ == "__main__":
    main()