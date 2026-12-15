#!/usr/bin/env python3
"""Telegram alerts for new junior doctor jobs on NHS Jobs, Trac/HealthJobsUK, NHS Scotland and HSC Jobs NI.

Needs only Python 3 (no extra packages).

    python3 jobbot.py --test    # print what it finds, send nothing
    python3 jobbot.py           # send new jobs to Telegram, once
    python3 jobbot.py --loop 5  # keep running, check every 5 minutes
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

# ------------------------- settings you can change -------------------------
SEARCH_WORDS = [
    "clinical fellow", "junior clinical fellow", "junior doctor", "resident doctor",
    "foundation doctor", "FY1", "FY2", "CT1", "ST1", "SHO", "trust grade",
    "locally employed doctor", "teaching fellow",
]
SPECIALTIES = []   # e.g. ["psychiatry", "emergency"]     empty = every specialty
PLACES = []        # e.g. ["sheffield", "northern ireland"]   empty = all of the UK
NHS_PAGES = 3      # NHS Jobs is sorted newest first, so a few pages is enough
HJ_PAGES = 10      # HealthJobsUK pages to read for each search word
FULL_EVERY = 30    # minutes between full checks (HealthJobsUK is only read then)
SITES_OFF = ["hj"]  # sites to skip. Trac (nhsjobs.com and HealthJobsUK) blocks GitHub.
                    # On your own computer you could try [] to turn it back on.
SLOW_SITES = ["hj", "scot"]   # big sites, only read on full checks
PAUSE = 2          # seconds between requests, to be gentle on the sites
STATE_FILE = "seen.json"
# ---------------------------------------------------------------------------

USER_AGENT = "Mozilla/5.0 (compatible; personal-job-alerts/1.0)"
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())


def rx(*parts):
    return re.compile(r"\b(?:" + "|".join(parts) + r")", re.I)


ROLE = rx(
    r"(?:clinical|medical|teaching|education|simulation)\b[^,]{0,30}?\bfellow",
    r"junior\b.{0,25}?\b(?:doctor|fellow)", r"resident doctor", r"trust[- ]grade",
    r"trust doctor", r"locally[- ]employed doctor", r"senior house officer",
    r"locum appointment (?:for|of) (?:service|training)",
    r"sho\b", r"fy?[12]\b", r"foundation (?:year|doctor|level|programme)", r"ct[12]\b",
    r"st[12]\b", r"core (?:trainee|training|level)", r"la[st]\b",
)
NOT_DOCTOR = rx(
    r"nurs", r"midwi", r"dent(?:al|ist)", r"physio", r"pharmac(?:ist|y)\b",
    r"psychologist", r"paramedic", r"radiograph", r"therapist",
    r"physician(?:'s)? (?:associate|assistant)", r"scientist", r"technician",
    r"administrator", r"secretary", r"co-?ordinator", r"practitioner",
    r"by invite only", r"staff bank",
)
SENIOR = rx(
    r"consultant", r"senior", r"str?[3-8]\b", r"registrar", r"spr\b", r"higher",
    r"post[- ]?cct", r"specialty doctor", r"associate specialist",
)
JUNIOR = rx(
    r"junior", r"sho\b", r"fy?[12]\b", r"foundation (?:year|doctor|level|programme)",
    r"ct[12]\b", r"str?[12]\b",
    r"core\b",
)


def is_wanted(job):
    title = re.sub(r"senior house officer", "SHO", job["title"], flags=re.I)
    if not ROLE.search(title) or NOT_DOCTOR.search(title):
        return False
    if SENIOR.search(title) and not JUNIOR.search(title):
        return False
    everything = " ".join([job["title"], job["employer"], job["place"], job["url"]])
    everything = everything.lower().replace("_", " ")
    if SPECIALTIES and not any(s.lower() in everything for s in SPECIALTIES):
        return False
    if PLACES and not any(p.lower() in everything for p in PLACES):
        return False
    return True


def make_job(source, ident, title, url, employer="", place="", salary="", closes=""):
    return {"key": f"{source}:{ident}", "source": source, "title": title.strip(),
            "url": url, "employer": employer, "place": place, "salary": salary,
            "closes": closes}


def fetch(url):
    last = None
    for attempt in range(3):
        time.sleep(PAUSE * (attempt + 1))
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9",
            })
            with OPENER.open(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            last = err
            if err.code in (401, 403, 404):
                break            # retrying will not help
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last = err
    raise RuntimeError(f"could not load {url}: {last}")


class Links(HTMLParser):
    """Collects every link on a page with the pieces of text inside it."""

    def __init__(self):
        super().__init__()
        self.links, self.href, self.parts = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href, self.parts = dict(attrs).get("href"), []

    def handle_data(self, data):
        text = " ".join(data.split())
        if self.href and text and not text.startswith("keyboard_arrow"):
            self.parts.append(text)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, self.parts))
            self.href = None


def links_in(page):
    parser = Links()
    parser.feed(page.decode("utf-8", "replace") if isinstance(page, bytes) else page)
    return parser.links


# ---------------------------------- NHS Jobs -------------------------------
def local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_nhs(xml):
    root = ET.fromstring(xml)
    jobs, total_pages = [], None
    for node in root.iter():
        if local(node.tag) == "totalPages" and (node.text or "").strip().isdigit():
            total_pages = int(node.text)
        if local(node.tag) != "vacancyDetails":
            continue
        found = {}
        for el in node.iter():
            if el is not node and el.text and el.text.strip():
                found.setdefault(local(el.tag), []).append(el.text.strip())

        def first(name):
            return found.get(name, [""])[0]

        url, title = first("url"), first("title")
        ident = first("reference") or first("id") or url
        if title and url:
            jobs.append(make_job(
                "nhs", ident, title, url, employer=first("employer"),
                place=", ".join(found.get("location", [])), salary=first("salary"),
                closes=first("closeDate")[:10]))
    return jobs, total_pages


def nhs_jobs(errors, full):
    jobs = {}
    for word in SEARCH_WORDS:
        for page in range(1, (NHS_PAGES if full else 1) + 1):
            query = urllib.parse.urlencode(
                {"keyword": word, "sort": "publicationDateDesc", "page": page})
            try:
                found, total = parse_nhs(
                    fetch("https://www.jobs.nhs.uk/api/v1/search_xml?" + query))
            except (RuntimeError, ET.ParseError) as err:
                errors.append(str(err))
                break
            jobs.update({j["key"]: j for j in found})
            if not found or (total and page >= total):
                break
    return list(jobs.values())


# -------------------------------- HealthJobsUK -----------------------------
TRAC_SITES = ["https://www.nhsjobs.com/", "https://www.healthjobsuk.com/"]


def parse_hj(page, base="https://www.healthjobsuk.com/"):
    best = {}
    for href, parts in links_in(page):
        url = urllib.parse.urljoin(base, href).split("?")[0]
        match = re.search(r"/job/[^#]*-v(\d+)$", url)
        if match and len(" ".join(parts)) > len(" ".join(best.get(match[1], ("", []))[1])):
            best[match[1]] = (url, parts)
    jobs = []
    for ident, (url, parts) in best.items():
        # the title comes first; cut off the category label if it is on the same line
        title = re.split(r"\s*(?:NHS )?Medical (?:&|and) Dental", parts[0])[0] or parts[0]
        bits = urllib.parse.unquote(urllib.parse.urlparse(url).path).split("/")
        employer = bits[5].replace("_", " ") if len(bits) >= 8 else ""
        place = bits[4].replace("_", " ") if len(bits) >= 8 else ""
        salary = next((p for p in parts if "£" in p), "")
        jobs.append(make_job("hj", ident, title[:200], url, employer=employer,
                             place=place, salary=salary[:120]))
    return jobs


def healthjobsuk(errors, full):
    jobs, sites = {}, list(TRAC_SITES)
    for word in SEARCH_WORDS:
        seen_for_word = set()
        for page in range(1, HJ_PAGES + 1):
            params = {"JobSearch_q": word}
            if page > 1:
                params.update({"_pg": page, "_pgid": ""})
            found = None
            while sites and found is None:
                try:
                    found = parse_hj(fetch(sites[0] + "job_list?"
                                           + urllib.parse.urlencode(params)), sites[0])
                except RuntimeError as err:
                    errors.append(str(err))
                    if "403" in str(err):
                        sites.pop(0)     # this site blocks us, try the other one
                    else:
                        break
            if not found:
                break
            fresh = [j for j in found if j["key"] not in seen_for_word]
            if not fresh:
                break
            seen_for_word.update(j["key"] for j in fresh)
            jobs.update({j["key"]: j for j in fresh})
    return list(jobs.values())


# ------------------------------ HSC Jobs (N Ireland) -----------------------
def parse_hsc(page):
    jobs = {}
    for href, parts in links_in(page):
        url = urllib.parse.urljoin("https://jobs.hscni.net/", href).split("?")[0]
        match = re.search(r"/Job/(\d+)/([^/#]+)$", url)
        if not match:
            continue
        # the web address holds the title, so this works even for "Details" links
        title = re.sub(r"^\d+[-_]*", "", match[2]).replace("-", " ").replace("_", " ")
        text = " ".join(parts)
        if len(text) > 12 and not text.lower().startswith(("details", "view", "apply")):
            title = re.sub(r"^\d+[_ -]*", "", parts[0])
        elif match[1] in jobs:
            continue
        else:
            title = title[:1].upper() + title[1:]
        jobs[match[1]] = make_job("hsc", match[1], title, url,
                                  employer="HSC Northern Ireland", place="Northern Ireland")
    return list(jobs.values())


def hsc_jobs(errors, full):
    try:
        return parse_hsc(fetch("https://jobs.hscni.net/Search"))
    except RuntimeError as err:
        errors.append(str(err))
        return []


# --------------------------------- NHS Scotland ----------------------------
SCOT_FEED = "https://apply.jobs.scot.nhs.uk/feed/nhsfeed"


def parse_scot(xml):
    jobs = []
    for item in ET.fromstring(xml).iter("item"):
        found = {local(el.tag).lower(): (el.text or "").strip() for el in item}
        title, link = found.get("title", ""), found.get("link") or found.get("url", "")
        family = found.get("jobfamily", "")
        if not title or not link or (family and "medic" not in family.lower()):
            continue
        match = re.search(r"jobid=(\d+)", link, re.I)
        ident = match[1] if match else found.get("reference") or link
        url = (f"https://apply.jobs.scot.nhs.uk/Job/JobDetail?JobId={ident}"
               if match else link)
        closes = found.get("closingdate", "")
        day = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", closes)
        if day:
            closes = f"{day[3]}-{day[2]}-{day[1]}"
        place = ", ".join(x for x in (found.get("location", ""), found.get("postcode", "")) if x)
        jobs.append(make_job("scot", ident, title, url, employer=found.get("nhsboard", ""),
                             place=place, salary=found.get("salary", "")[:120], closes=closes))
    return jobs


def scot_jobs(errors, full):
    try:
        return parse_scot(fetch(SCOT_FEED))
    except (RuntimeError, ET.ParseError) as err:
        errors.append(str(err))
        return []


SOURCES = {"nhs": ("NHS Jobs", nhs_jobs), "hj": ("Trac / HealthJobsUK", healthjobsuk),
           "scot": ("NHS Scotland", scot_jobs), "hsc": ("HSC Jobs NI", hsc_jobs)}


# --------------------------------- Telegram --------------------------------
def send(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    data = urllib.parse.urlencode({
        "chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
        "disable_web_page_preview": "true"}).encode()
    for _ in range(5):
        try:
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30).read()
            time.sleep(1.5)
            return
        except urllib.error.HTTPError as err:
            if err.code != 429:
                raise RuntimeError(f"Telegram refused the message (HTTP {err.code}). "
                                   "Check the token and chat ID.") from None
            time.sleep(int(err.headers.get("Retry-After", 30)))
    raise RuntimeError("Telegram kept rate limiting the bot")


def describe(job):
    lines = ["🩺 " + job["title"]]
    where = " · ".join(x for x in (job["employer"], job["place"]) if x)
    money = " · ".join(x for x in (job["salary"], job["closes"] and "closes " + job["closes"]) if x)
    lines += [x for x in (where, money) if x]
    lines.append(job["url"])
    return "\n".join(lines)


def batches(jobs, limit=3800):
    group, size = [], 0
    for job in jobs:
        length = len(describe(job)) + 2
        if group and size + length > limit:
            yield group
            group, size = [], 0
        group.append(job)
        size += length
    if group:
        yield group


# ----------------------------------- main ----------------------------------
def fingerprint(job):
    """Same title at the same employer = probably the same job on two sites."""
    if not job["employer"]:
        return ""
    return re.sub(r"[^a-z0-9|]", "", f"{job['title']}|{job['employer']}".lower())


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"seen": {}, "ready": []}


def save_state(state):
    with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=0, sort_keys=True)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def process(results, state, send_fn, today):
    """results = {source: [all jobs found]}. Sends new wanted jobs and updates state."""
    seen = state["seen"]
    known = {v["fp"]: k.split(":")[0] for k, v in seen.items() if v["fp"]}

    def remember(job):
        seen[job["key"]] = {"d": today, "fp": fingerprint(job)}

    new = []
    for source, jobs in results.items():
        wanted = [j for j in jobs if is_wanted(j)]
        fresh = []
        for job in wanted:
            if job["key"] in seen:
                seen[job["key"]]["d"] = today
                continue
            fp = fingerprint(job)
            if fp and known.get(fp, source) != source:
                remember(job)            # already reported from another site
                continue
            if fp:
                known[fp] = source
            fresh.append(job)

        if source in state["ready"]:
            new += fresh
        elif jobs:
            # first time for this site: don't flood the chat with old adverts
            name = SOURCES[source][0]
            sample = "\n\n".join(describe(j) for j in fresh[:5])
            send_fn(f"✅ Now watching {name}: {len(fresh)} matching jobs open. "
                    f"You'll get new ones from now on.\n\n{sample}"[:4000])
            for job in fresh:
                remember(job)
            state["ready"].append(source)
            save_state(state)

    for group in batches(new):
        send_fn("\n\n".join(describe(j) for j in group))
        for job in group:
            remember(job)
        save_state(state)

    # forget adverts not seen for 90 days so the file stays small
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=90)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v["d"] >= cutoff}
    save_state(state)
    return len(new)


def full_due(state, now):
    last = state.get("last_full")
    if not last:
        return True
    # one minute of slack so a slightly early run still counts
    return now - dt.datetime.fromisoformat(last) >= dt.timedelta(minutes=FULL_EVERY - 1)


def count_failures(state, checked, broken):
    """Returns sites that have just failed 3 times in a row, so one blip stays quiet."""
    fails = state.setdefault("fails", {})
    for source in checked:
        fails[source] = fails.get(source, 0) + 1 if source in broken else 0
    return [s for s in broken if fails[s] == 3]


def run_once(test=False):
    state = {} if test else load_state()
    now = dt.datetime.now(dt.timezone.utc)
    full = test or full_due(state, now)

    results, broken = {}, []
    for source, (name, grab) in SOURCES.items():
        if source in SITES_OFF or (source in SLOW_SITES and not full):
            continue
        errors = []
        try:
            results[source] = grab(errors, full)
        except Exception as err:          # one site breaking must not stop the others
            results[source] = []
            errors.append(repr(err))
        wanted = [j for j in results[source] if is_wanted(j)]
        print(f"{name}: {len(results[source])} adverts read, {len(wanted)} match")
        for line in errors[:3]:
            print("  problem:", line)
        if not results[source]:
            broken.append(source)
        if test:
            for job in wanted[:10]:
                print("\n" + describe(job))
            skipped = [x["title"] for x in results[source] if not is_wanted(x)]
            if skipped:
                print("\n  Skipped, not matching your levels (first 25):")
                for title in skipped[:25]:
                    print("   -", title)
            print()

    if test:
        return

    warn = count_failures(state, results, broken)
    if warn:
        send("⚠️ Couldn't read any jobs 3 times in a row from: "
             + ", ".join(SOURCES[s][0] for s in warn)
             + ". The site may be down, blocking the bot, or have changed.")
    if full:
        state["last_full"] = now.isoformat()
    count = process(results, state, send, now.date().isoformat())
    print(f"{'full' if full else 'quick'} check done, sent {count} new jobs")
    if len(broken) == len(results):
        raise RuntimeError("no site could be read")


def main():
    args = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    args.add_argument("--test", action="store_true", help="print results, send nothing")
    args.add_argument("--loop", type=int, metavar="MINUTES",
                      help="keep checking every so many minutes (5 or more)")
    opts = args.parse_args()

    if not opts.test:
        missing = [v for v in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(v)]
        if missing:
            sys.exit("Missing setting: " + ", ".join(missing))

    if opts.test or not opts.loop:
        run_once(opts.test)
        return
    minutes = max(opts.loop, 5)
    while True:
        try:
            run_once()
        except Exception as err:          # keep going; try again next time
            print("check failed:", err, flush=True)
        sys.stdout.flush()
        time.sleep(minutes * 60)


if __name__ == "__main__":
    main()
