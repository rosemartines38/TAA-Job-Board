"""TAA job board scraper.

Reads employers.csv, pulls open jobs from each employer's hiring system,
keeps NC jobs (and tags Triangle-area ones), and writes site/data/jobs.json.

Run:  python scraper/scrape.py
"""
import csv
import json
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests

ROOT = Path(__file__).resolve().parent
EMPLOYERS = ROOT / "employers.csv"
OUT = ROOT / "data" / "jobs.json"
TODAY = date.today().isoformat()

S = requests.Session()
S.headers.update({
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json, text/html;q=0.9",
    "Accept-Language": "en-US,en;q=0.9",
})
TIMEOUT = 30


def call(method, url, tries=4, **kw):
    """GET/POST with polite retries when a site says 'too many requests'."""
    for i in range(tries):
        r = S.request(method, url, timeout=TIMEOUT, **kw)
        if r.status_code not in (429, 503) or i == tries - 1:
            r.raise_for_status()
            return r
        wait = int(r.headers.get("Retry-After", 0) or 0) or 10 * (i + 1)
        time.sleep(min(wait, 60))

# Cities counted as "Triangle" (Wake, Durham, Orange, Johnston, Chatham + nearby).
TRIANGLE = {
    "raleigh", "durham", "chapel hill", "carrboro", "cary", "apex", "morrisville",
    "wake forest", "garner", "holly springs", "fuquay-varina", "fuquay varina",
    "knightdale", "wendell", "zebulon", "rolesville", "hillsborough", "clayton",
    "smithfield", "pittsboro", "mebane", "research triangle park", "rtp",
    "creedmoor", "youngsville", "benson", "angier", "siler city", "sanford",
}

CATEGORIES = [  # first match wins
    ("maintenance", r"mainten|technician|\btech\b|make.?ready|hvac|service (tech|manager)|engineer|painter|electric|plumb"),
    ("groundskeeping", r"ground|porter|housekeep|custodi|janitor|landscap|cleaner"),
    ("leasing", r"leas|sales|marketing"),
    ("management", r"property manager|community manager|assistant manager|business manager|portfolio|regional|director|supervisor"),
    ("office", r"admin|accounting|bookkeep|receptionist|office|resident services|compliance"),
]


def categorize(title):
    t = title.lower()
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return "other"


STATE_NAMES = {"north carolina": "NC", "south carolina": "SC", "georgia": "GA", "tennessee": "TN",
               "virginia": "VA", "florida": "FL", "texas": "TX", "arizona": "AZ", "ohio": "OH",
               "colorado": "CO", "maryland": "MD", "alabama": "AL"}


def norm_state(s):
    s = (s or "").strip()
    s = re.sub(r"\s*(,|\(|-).*$", "", s) if len(s) > 2 else s
    return STATE_NAMES.get(s.lower(), s.upper()[:2])


# NC cities and towns we expect to see. Anything else gets flagged in report.json
# so a human can check it, instead of silently showing junk in the dropdown.
KNOWN_CITIES = TRIANGLE | {
    "charlotte", "greensboro", "winston-salem", "high point", "burlington", "fayetteville",
    "spring lake", "wilmington", "leland", "belville", "bolivia", "supply", "calabash",
    "hampstead", "jacksonville", "morehead city", "new bern", "greenville", "rocky mount",
    "wilson", "goldsboro", "asheville", "arden", "weaverville", "hendersonville", "boone",
    "hickory", "statesville", "mooresville", "huntersville", "cornelius", "davidson",
    "concord", "kannapolis", "gastonia", "belmont", "matthews", "mint hill", "pineville",
    "indian trail", "monroe", "waxhaw", "salisbury", "lexington", "thomasville", "kernersville",
    "clemmons", "elon", "graham", "mocksville", "asheboro", "reidsville", "eden", "jamestown",
    "oak ridge", "summerfield", "lewisville", "gibsonville", "henderson", "oxford", "roxboro", "lumberton",
    "southern pines", "aberdeen", "pinehurst", "harrisburg", "fort mill", "huntersville",
}

# Regions job seekers recognize, used to group the city menu for "All of NC".
REGIONS = {
    "triangle": TRIANGLE,
    "charlotte": {"charlotte", "huntersville", "cornelius", "davidson", "mooresville", "concord",
                  "kannapolis", "harrisburg", "gastonia", "belmont", "mount holly", "matthews",
                  "mint hill", "pineville", "indian trail", "monroe", "waxhaw", "statesville",
                  "salisbury", "fort mill"},
    "triad": {"greensboro", "winston-salem", "high point", "burlington", "graham", "elon",
              "gibsonville", "kernersville", "clemmons", "lexington", "thomasville", "mocksville",
              "asheboro", "reidsville", "eden", "jamestown", "oak ridge", "summerfield", "lewisville"},
    "coast": {"wilmington", "leland", "belville", "bolivia", "supply", "calabash", "hampstead",
              "jacksonville", "morehead city", "new bern"},
    "sandhills": {"fayetteville", "spring lake", "southern pines", "aberdeen", "pinehurst", "lumberton"},
    "east": {"greenville", "rocky mount", "wilson", "goldsboro", "henderson", "oxford", "roxboro"},
    "mountains": {"asheville", "arden", "weaverville", "hendersonville", "boone", "hickory"},
}


def region_of(city):
    c = (city or "").lower()
    return next((r for r, towns in REGIONS.items() if c in towns), "other")


# Neighborhoods / alternate spellings -> the city people would search for.
CITY_ALIASES = {
    "uptown charlotte": "charlotte", "south end": "charlotte", "southpark": "charlotte",
    "ballantyne": "charlotte", "university city": "charlotte", "noda": "charlotte",
    "north hills": "raleigh", "downtown raleigh": "raleigh", "brier creek": "raleigh",
    "downtown durham": "durham", "rtp": "research triangle park",
    "winston salem": "winston-salem", "fuquay varina": "fuquay-varina",
    "mt holly": "mount holly", "n. myrtle beach": "north myrtle beach",
}

SMALL_WORDS = {"at", "of", "the", "and", "on", "in"}


def nice_case(s):
    words = s.split(" ")
    return " ".join(w if (i and w in SMALL_WORDS) else "-".join(p[:1].upper() + p[1:] for p in w.split("-"))
                    for i, w in enumerate(words))


def clean_location(raw):
    """Turn whatever a hiring system puts in 'city' into (city, property).

    Handles things like:
      'Hawthorne At Friendly - 900 Hobbs Rd - Greensboro'  -> ('Greensboro', 'Hawthorne At Friendly')
      'Hrp Corporate - 804 Green Valley Road - #300 - Greensboro' -> ('Greensboro', 'Hrp Corporate')
      'Uptown Charlotte' -> ('Charlotte', None)
      'Cary / Morrisville' -> ('Cary', None)
      '2 Locations' -> ('', None)   (shown as 'Multiple locations')
    """
    raw = re.sub(r"\s+", " ", (raw or "")).strip()
    if not raw or re.fullmatch(r"\d+ locations?", raw, re.I):
        return "", None
    prop = None
    # "Property - street address - City": the city is the last real segment.
    parts = [p.strip() for p in re.split(r"\s+-\s+", raw) if p.strip()]
    if len(parts) > 1:
        prop = parts[0]
        raw = parts[-1]
    # drop a trailing state / zip / country: "Raleigh, NC 27601, US"
    raw = re.split(r",", raw)[0].strip()
    # "Cary / Morrisville" -> first city
    raw = re.split(r"\s*/\s*|\s+or\s+|\s*&\s*", raw)[0].strip()
    key = raw.lower().replace(".", "").strip()
    key = CITY_ALIASES.get(key, key)
    # last resort: a known city hiding inside a longer string ("Evolve Lake Norman Mooresville")
    if key not in KNOWN_CITIES:
        hits = [c for c in KNOWN_CITIES if re.search(rf"\b{re.escape(c)}\b", key)]
        if hits:
            leftover = re.sub(rf"\b{re.escape(max(hits, key=len))}\b", "", key).strip(" .-")
            is_direction = re.fullmatch(r"(n|s|e|w|north|south|east|west|downtown|uptown|greater)?", leftover)
            if prop is None and not is_direction:
                prop = nice_case(raw)
            key = max(hits, key=len)
    if re.search(r"\d|#|\btbd\b", key):  # an address, not a city
        return "", prop
    return nice_case(key), prop


def job(title, url, city, state, posted=None, pay=None):
    city, prop = clean_location(city)
    return {
        "title": (title or "").strip(),
        "url": url,
        "city": city,
        "property": prop,
        "state": norm_state(state),
        "posted_at": (posted or "")[:10] or None,
        "pay_range": pay,
    }


def fmt_pay(lo, hi, per=None):
    if not lo and not hi:
        return None
    f = lambda v: f"${float(v):,.2f}".replace(".00", "")
    s = f"{f(lo)} - {f(hi)}" if lo and hi and float(lo) != float(hi) else f(lo or hi)
    return f"{s}/{per.lower()}" if per else s


# ---------- adapters: one per hiring system ----------

def greenhouse(url):
    token = urlparse(url).path.strip("/").split("/")[0]
    r = S.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json()["jobs"]:
        loc = (j.get("location") or {}).get("name", "")
        city, _, st = loc.partition(",")
        # updated_at changes whenever a posting is edited, so only trust first_published
        yield job(j["title"], j["absolute_url"], city, st.strip(), j.get("first_published"))


def workday(url):
    u = urlparse(url)
    tenant = u.netloc.split(".")[0]
    parts = [p for p in u.path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    site = parts[0]
    api = f"https://{u.netloc}/wday/cxs/{tenant}/{site}/jobs"
    page = f"https://{u.netloc}/{site}"
    S.get(page, timeout=TIMEOUT)  # load the careers page first, like a browser would
    headers = {"Content-Type": "application/json", "Origin": f"https://{u.netloc}", "Referer": page}
    offset, total = 0, None
    while True:
        r = call("POST", api, headers=headers,
                 json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""})
        d = r.json()
        posts = d.get("jobPostings", [])
        for j in posts:
            loc = j.get("locationsText", "")  # e.g. "Raleigh, NC" or "2 Locations"
            m = re.match(r"(?:[A-Z]{2}\s*-\s*)?([^,]+),\s*([A-Z]{2})", loc)
            city, st = (m.group(1), m.group(2)) if m else (loc, "")
            yield job(j["title"], f"https://{u.netloc}/{site}{j['externalPath']}", city, st)
        offset += 20
        total = total or d.get("total", 0)  # Workday only reports the total on page 1
        if not posts or offset >= total or offset > 2000:
            break
        time.sleep(2)


def ultipro(url):
    u = urlparse(url)
    m = re.search(r"/([A-Z0-9]+)/JobBoard/([0-9a-f-]+)", u.path, re.I)
    tenant, board = m.group(1), m.group(2)
    base = f"https://{u.netloc}/{tenant}/JobBoard/{board}"
    skip = 0
    while True:
        body = {"opportunitySearch": {"Top": 50, "Skip": skip, "QueryString": "", "OrderBy": [
            {"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}], "Filters": []},
            "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [],
                              "Skills": [], "hasNoLicenses": False, "SkippedSkills": []}}
        r = S.post(f"{base}/JobBoardView/LoadSearchResults", json=body, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        opps = d.get("opportunities", [])
        for j in opps:
            locs = j.get("Locations") or [{}]
            for loc in locs:
                a = loc.get("Address") or {}
                st = (a.get("State") or {}).get("Code", "")
                yield job(j["Title"], f"{base}/OpportunityDetail?opportunityId={j['Id']}", a.get("City"), st, j.get("PostedDate"))
        skip += 50
        if not opps or skip >= d.get("totalCount", 0):
            break


def adp(url):
    q = parse_qs(urlparse(url).query)
    cid, ccid = q["cid"][0], q.get("ccId", [""])[0]
    api = "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
    skip = 0
    while True:
        r = S.get(api, params={"cid": cid, "ccId": ccid, "lang": "en_US", "locale": "en_US",
                               "$top": 50, "$skip": skip}, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        reqs = d.get("jobRequisitions", [])
        for j in reqs:
            for loc in j.get("requisitionLocations") or [{}]:
                a = loc.get("address", {})
                st = (a.get("countrySubdivisionLevel1") or {}).get("codeValue", "")
                link = (f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
                        f"?cid={cid}&ccId={ccid}&lang=en_US&selectedMenuKey=CareerCenter&jobId={j['itemID']}")
                yield job(j["requisitionTitle"], link, a.get("cityName"), st, j.get("postDate"))
        skip += 50
        if len(reqs) < 50:
            break


def ukgready(url):
    u = urlparse(url)
    company = re.search(r"/ta/([^./]+)\.careers", u.path).group(1)
    api = f"https://{u.netloc}/ta/rest/ui/recruitment/companies/%7C{company}/job-requisitions"
    offset = 0
    while True:
        r = S.get(api, params={"offset": offset, "size": 50, "sort": "desc", "lang": "en-US"}, timeout=TIMEOUT)
        r.raise_for_status()
        reqs = r.json().get("job_requisitions", [])
        for j in reqs:
            loc = j.get("location") or {}
            pay = fmt_pay(j.get("base_pay_from"), j.get("base_pay_to"), j.get("base_pay_frequency"))
            yield job(j["job_title"], f"https://{u.netloc}/ta/{company}.careers?ShowJob={j['id']}",
                      loc.get("city"), loc.get("state"), None, pay)
        offset += 50
        if len(reqs) < 50:
            break


def paylocity(url):
    r = S.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    m = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*</script>", r.text, re.S)
    if not m:
        raise ValueError("pageData not found")
    for j in json.loads(m.group(1)).get("Jobs", []):
        loc = j.get("JobLocation") or {}
        yield job(j["JobTitle"], f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j['JobId']}",
                  loc.get("City"), loc.get("State"), j.get("PublishedDate"))


def workable(url):
    account = urlparse(url).path.strip("/").split("/")[0]
    api = f"https://apply.workable.com/api/v3/accounts/{account}/jobs"
    token = None
    while True:
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        r = S.post(api, json=body, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        for j in d.get("results", []):
            loc = j.get("location") or {}
            yield job(j["title"], f"https://apply.workable.com/{account}/j/{j['shortcode']}/",
                      loc.get("city"), loc.get("region"), j.get("published"))
        token = d.get("nextPage")
        if not token:
            break


def bamboohr(url):
    host = urlparse(url).netloc
    r = S.get(f"https://{host}/careers/list", timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json().get("result", []):
        loc = j.get("location") or {}
        yield job(j["jobOpeningName"], f"https://{host}/careers/{j['id']}", loc.get("city"), loc.get("state"))


def breezy(url):
    host = urlparse(url).netloc
    r = S.get(f"https://{host}/json", timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json():
        loc = j.get("location") or {}
        st = (loc.get("state") or {}).get("id", "") if isinstance(loc.get("state"), dict) else loc.get("state")
        yield job(j["name"], j["url"], loc.get("city"), st, j.get("published_date"))


ADAPTERS = {
    "greenhouse": greenhouse, "workday": workday, "ultipro": ultipro, "adp": adp,
    "ukgready": ukgready, "paylocity": paylocity, "workable": workable,
    "bamboohr": bamboohr, "breezy": breezy,
}


# ---------- main ----------

def main():
    old, tracking_since = {}, TODAY
    if OUT.exists():
        prev = json.loads(OUT.read_text())
        old = {j["url"] + "|" + j["title"]: j for j in prev.get("jobs", [])}
        # The first day we ran, every job looked "new". Remember that day so the
        # site doesn't label those older jobs NEW.
        tracking_since = prev.get("tracking_since") or prev.get("generated_at", TODAY)[:10]

    jobs, report, unknown_cities = [], [], {}
    for e in csv.DictReader(EMPLOYERS.open(encoding="utf-8")):
        if e["enabled"].strip().lower() != "yes":
            continue
        fn = ADAPTERS.get(e["system"])
        if not fn:
            report.append({"employer": e["employer"], "status": "no adapter", "jobs": 0})
            continue
        try:
            found = [j for j in fn(e["careers_url"]) if j["state"] == "NC"]
            for j in found:
                key = j["url"] + "|" + j["title"]
                j["employer"] = e["employer"]
                j["role_category"] = categorize(j["title"])
                j["triangle"] = j["city"].lower() in TRIANGLE
                j["region"] = region_of(j["city"])
                if j["city"] and j["city"].lower() not in KNOWN_CITIES:
                    unknown_cities[j["city"]] = e["employer"]
                j["first_seen"] = old.get(key, {}).get("first_seen", TODAY)
                j["is_active"] = True
            jobs.extend(found)
            report.append({"employer": e["employer"], "status": "ok", "jobs": len(found)})
            print(f"OK    {e['employer']}: {len(found)} NC jobs")
        except Exception as ex:  # one broken site shouldn't stop the run
            report.append({"employer": e["employer"], "status": f"error: {ex}"[:200], "jobs": 0})
            print(f"FAIL  {e['employer']}: {ex}", file=sys.stderr)
        time.sleep(1)

    # dedupe (multi-location postings can repeat)
    seen, unique = set(), []
    for j in jobs:
        k = (j["employer"], j["title"], j["city"], j["url"])
        if k not in seen:
            seen.add(k)
            unique.append(j)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tracking_since": tracking_since,
        "counts": {"jobs": len(unique), "triangle": sum(j["triangle"] for j in unique),
                   "employers": len({j["employer"] for j in unique})},
        "jobs": unique,
    }, indent=1))
    (ROOT / "data" / "report.json").write_text(json.dumps(
        {"employers": report, "cities_to_check": unknown_cities}, indent=1))
    print(f"\nWrote {len(unique)} NC jobs ({sum(j['triangle'] for j in unique)} in the Triangle).")


if __name__ == "__main__":
    main()
