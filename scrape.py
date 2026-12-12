"""TAA job board scraper.

Reads employers.csv, pulls open jobs from each employer's hiring system,
keeps NC jobs (plus Greater Charlotte jobs in York/Lancaster SC), works out the
city even when a site only lists a property name (see places.py), tags
Triangle-area ones, and writes data/jobs.json.

Run:           python scrape.py
Re-place only: python scrape.py --reprocess   (no scraping; re-runs the location
               logic on the jobs already in data/jobs.json)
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

from places import Placer, key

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


def job(title, url, city, state, posted=None, pay=None, extra=""):
    """Raw job. Where it is gets worked out later by places.Placer."""
    return {
        "title": (title or "").strip(),
        "url": url,
        "_loc": city or "",
        "_st": state or "",
        "_extra": extra or "",
        "posted_at": (posted or "")[:10] or None,
        "pay_range": pay,
    }


def strip_html(h, limit=4000):
    import html as _h
    return re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", h or "")))[:limit]


def fmt_pay(lo, hi, per=None):
    if not lo and not hi:
        return None
    f = lambda v: f"${float(v):,.2f}".replace(".00", "")
    s = f"{f(lo)} - {f(hi)}" if lo and hi and float(lo) != float(hi) else f(lo or hi)
    return f"{s}/{per.lower()}" if per else s


# ---------- adapters: one per hiring system ----------

def greenhouse(url):
    token = urlparse(url).path.strip("/").split("/")[0]
    r = S.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", params={"content": "true"}, timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json()["jobs"]:
        loc = (j.get("location") or {}).get("name", "")
        city, _, st = loc.partition(",")
        offices = " ; ".join(f"{o.get('name','')} {o.get('location') or ''}" for o in j.get("offices") or [])
        # updated_at changes whenever a posting is edited, so only trust first_published
        yield job(j["title"], j["absolute_url"], loc if not st else city, st.strip(), j.get("first_published"),
                  extra=offices + " " + strip_html(j.get("content")))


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
            loc = j.get("locationsText", "")  # e.g. "Raleigh, NC", "2 Locations" or just a property name
            link = f"https://{u.netloc}/{site}{j['externalPath']}"
            m = re.match(r"(?:[A-Z]{2}\s*-\s*)?([^,]+),\s*([A-Z]{2})\b", loc)
            if m:
                yield job(j["title"], link, m.group(1), m.group(2))
                continue
            # No "City, ST": open the posting to see every location and the text.
            try:
                info = call("GET", f"https://{u.netloc}/wday/cxs/{tenant}/{site}{j['externalPath']}",
                            headers=headers).json().get("jobPostingInfo", {})
                time.sleep(0.5)
            except Exception:
                info = {}
            locs = [info.get("location")] + list(info.get("additionalLocations") or [])
            locs = [l for l in locs if l] or [loc]
            text = strip_html(info.get("jobDescription"))
            for l in locs:
                m = re.match(r"(?:[A-Z]{2}\s*-\s*)?([^,]+),\s*([A-Z]{2})\b", l)
                yield job(j["title"], link, m.group(1) if m else l, m.group(2) if m else "",
                          extra=text if len(locs) == 1 else "")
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
                extra = " ".join(str(v) for v in [loc.get("LocalizedDescription"), a.get("Line1"), a.get("City"), st, a.get("PostalCode")] if v)
                yield job(j["Title"], f"{base}/OpportunityDetail?opportunityId={j['Id']}",
                          a.get("City") or loc.get("LocalizedDescription"), st, j.get("PostedDate"), extra=extra)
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
                a = loc.get("address", {}) or {}
                st = (a.get("countrySubdivisionLevel1") or {}).get("codeValue", "")
                name = (loc.get("nameCode") or {}).get("shortName") or ""
                city = a.get("cityName") or name
                extra = " ".join(str(v) for v in [name, a.get("lineOne"), a.get("cityName"), st, a.get("postalCode")] if v)
                link = (f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
                        f"?cid={cid}&ccId={ccid}&lang=en_US&selectedMenuKey=CareerCenter&jobId={j['itemID']}")
                yield job(j["requisitionTitle"], link, city, st, j.get("postDate"), extra=extra)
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
            extra = " ".join(str(v) for v in [loc.get("name"), loc.get("address_line_1"), loc.get("city"), loc.get("state"), loc.get("zip")] if v)
            yield job(j["job_title"], f"https://{u.netloc}/ta/{company}.careers?ShowJob={j['id']}",
                      loc.get("city") or loc.get("name"), loc.get("state"), None, pay, extra=extra)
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
        extra = " ".join(str(v) for v in [j.get("LocationName"), loc.get("Address"), loc.get("City"), loc.get("State"), loc.get("Zip")] if v)
        yield job(j["JobTitle"], f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j['JobId']}",
                  loc.get("City") or j.get("LocationName"), loc.get("State"), j.get("PublishedDate"), extra=extra)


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

def finish(j, e, old, placer, employer_states):
    """Place one raw job. Returns True if it's an NC (or Greater Charlotte SC) job."""
    j["employer"] = e["employer"]
    if not placer.place(j, employer_states):
        return False
    j["industry"] = (e.get("industry") or "apartment").strip().lower() or "apartment"
    j["role_category"] = categorize(j["title"])
    j["triangle"] = j["city"].lower() in TRIANGLE
    j["first_seen"] = old.get(j["url"] + "|" + j["title"], {}).get("first_seen", TODAY)
    j["is_active"] = True
    return True


def load_old():
    if not OUT.exists():
        return {}, TODAY, []
    prev = json.loads(OUT.read_text())
    old = {j["url"] + "|" + j["title"]: j for j in prev.get("jobs", [])}
    # The first day we ran, every job looked "new". Remember that day so the
    # site doesn't label those older jobs NEW.
    tracking_since = prev.get("tracking_since") or prev.get("generated_at", TODAY)[:10]
    return old, tracking_since, prev.get("jobs", [])


def write(unique, tracking_since, report, placer):
    seen, out = set(), []
    for j in unique:  # dedupe (multi-location postings can repeat)
        k = (j["employer"], j["title"], j["city"], j["url"])
        if k not in seen:
            seen.add(k)
            out.append(j)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tracking_since": tracking_since,
        "counts": {"jobs": len(out), "triangle": sum(j["triangle"] for j in out),
                   "employers": len({j["employer"] for j in out})},
        "jobs": out,
    }, indent=1))
    (ROOT / "data" / "report.json").write_text(json.dumps({
        "employers": report,
        "placed_by_guess": placer.checks,          # double-check these; fix any in property_cities.csv
        "no_state_not_placed": placer.unplaced,    # no state and nothing pointed to NC
        "nc_city_unknown": [{"employer": j["employer"], "title": j["title"], "url": j["url"]}
                            for j in out if not j["city"]],
    }, indent=1))
    placer.save()
    print(f"\nWrote {len(out)} NC jobs ({sum(j['triangle'] for j in out)} in the Triangle).")


def employers():
    return [e for e in csv.DictReader(EMPLOYERS.open(encoding="utf-8")) if e["enabled"].strip().lower() == "yes"]


def main():
    old, tracking_since, _ = load_old()
    placer = Placer(geocode=True)
    jobs, report = [], []
    for e in employers():
        fn = ADAPTERS.get(e["system"])
        if not fn:
            report.append({"employer": e["employer"], "status": "no adapter", "jobs": 0})
            continue
        try:
            raw = list(fn(e["careers_url"]))
            # Which states does this company clearly work in? Used to tell
            # Charlotte, NC from Charlotte, MI when a posting has no state.
            from places import norm_state
            states = {norm_state(j["_st"]) for j in raw} - {""}
            found = [j for j in raw if finish(j, e, old, placer, states)]
            jobs.extend(found)
            report.append({"employer": e["employer"], "status": "ok", "jobs": len(found), "all_jobs_seen": len(raw)})
            print(f"OK    {e['employer']}: {len(found)} NC jobs (of {len(raw)})")
        except Exception as ex:  # one broken site shouldn't stop the run
            report.append({"employer": e["employer"], "status": f"error: {ex}"[:200], "jobs": 0})
            print(f"FAIL  {e['employer']}: {ex}", file=sys.stderr)
        time.sleep(1)
    write(jobs, tracking_since, report, placer)


def reprocess():
    """Re-place the jobs already saved, without scraping (no map lookups)."""
    old, tracking_since, prev = load_old()
    rows = {e["employer"]: e for e in csv.DictReader(EMPLOYERS.open(encoding="utf-8"))}
    placer = Placer(geocode=False)
    jobs = []
    for j in prev:
        e = rows.get(j["employer"], {"employer": j["employer"]})
        prop, city = j.get("property"), j.get("city") or ""
        raw = job(j["title"], j["url"], f"{prop} - {city}" if prop and city else (city or prop or ""),
                  j.get("state", ""), j.get("posted_at"), j.get("pay_range"))
        if finish(raw, e, old, placer, {"NC"}):
            raw["first_seen"] = j.get("first_seen", raw["first_seen"])
            jobs.append(raw)
    write(jobs, tracking_since, json.loads((ROOT / "data" / "report.json").read_text()).get("employers", []), placer)


if __name__ == "__main__":
    reprocess() if "--reprocess" in sys.argv else main()
