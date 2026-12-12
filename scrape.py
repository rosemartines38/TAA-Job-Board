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
HTML = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}  # some sites send JSON unless asked for HTML


def call(method, url, tries=5, **kw):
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
    f = lambda v: f"${float(str(v).replace(',', '').replace('$', '')):,.2f}".replace(".00", "")
    num = lambda v: float(str(v).replace(",", "").replace("$", ""))
    s = f"{f(lo)} - {f(hi)}" if lo and hi and num(lo) != num(hi) else f(lo or hi)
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
    # If the board has a state/region filter, use it so we only look at NC (and SC) jobs.
    applied = {}
    try:
        first = call("POST", api, headers=headers,
                     json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}).json()
    except Exception:
        first = {}  # no filter: fall back to reading every posting

    def scan(facets):
        for f in facets or []:
            vals = f.get("values") or []
            if vals and vals[0].get("facetParameter"):  # nested group of facets
                scan(vals)
                continue
            ids = [v["id"] for v in vals if re.search(
                r"north carolina|south carolina|^(us-)?(nc|sc)\b|\b(nc|sc)$|united states of america - (north|south) carolina",
                (v.get("descriptor") or ""), re.I)]
            if ids and re.search(r"state|region|province|location", f.get("facetParameter", ""), re.I):
                applied.setdefault(f["facetParameter"], []).extend(ids)

    scan(first.get("facets"))
    if applied:
        k = sorted(applied, key=lambda p: ("state" not in p.lower() and "region" not in p.lower(), p))[0]
        applied = {k: applied[k]}
    offset, total = 0, None
    while True:
        r = call("POST", api, headers=headers,
                 json={"appliedFacets": applied, "limit": 20, "offset": offset, "searchText": ""})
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
        extra = " ".join(str(v) for v in [j.get("LocationName"), loc.get("Name"), loc.get("Address"), loc.get("City"),
                                          loc.get("State"), loc.get("Zip")] if v)
        name = loc.get("Name") or j.get("LocationName") or ""
        m = re.match(r"(.+?)[ ,]+([A-Z]{2})$", name.strip())  # "Phoenix AZ"
        yield job(j["JobTitle"], f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j['JobId']}",
                  loc.get("City") or (m.group(1) if m else name), loc.get("State") or (m.group(2) if m else ""),
                  j.get("PublishedDate"), extra=extra)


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


def radancy(url):
    """Radancy/TMP career sites, e.g. jobs.greystar.com. Pulls the NC and SC state facets."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    page = S.get(f"{base}/search-jobs", headers=HTML, timeout=TIMEOUT).text
    org = re.search(r"/job/[^\"]+?/(\d+)/\d+\"", page).group(1)
    for region, name in (("6252001-4482348", "North Carolina"), ("6252001-4597040", "South Carolina")):
        cur, pages = 1, 1
        while cur <= pages and cur <= 30:
            params = {"ActiveFacetID": region, "CurrentPage": cur, "RecordsPerPage": 100, "Distance": 50,
                      "RadiusUnitType": 0, "Keywords": "", "Location": "", "ShowRadius": "False",
                      "IsPagination": "True" if cur > 1 else "False", "CustomFacetName": "", "FacetTerm": "",
                      "FacetType": 0, "FacetFilters[0].ID": region, "FacetFilters[0].FacetType": 3,
                      "FacetFilters[0].Count": 0, "FacetFilters[0].Display": name,
                      "FacetFilters[0].IsApplied": "true", "FacetFilters[0].FieldName": "",
                      "SearchResultsModuleName": "Search Results", "SearchFiltersModuleName": "Search Filters",
                      "SortCriteria": 0, "SortDirection": 0, "SearchType": 5, "OrganizationIds": org}
            html = call("GET", f"{base}/search-jobs/results", params=params,
                        headers={"X-Requested-With": "XMLHttpRequest"}).json().get("results", "")
            m = re.search(r'data-total-pages="(\d+)"', html)
            pages = int(m.group(1)) if m else 1
            for li in re.findall(r"<li[^>]*>\s*<a[^>]+href=\"(/job/[^\"]+)\"(.*?)</a>", html, re.S):
                href, body = li
                title = strip_html((re.search(r'<h2[^>]*>(.*?)</h2>', body, re.S) or [None, ""])[1])
                prop = strip_html((re.search(r'location-name property">(.*?)</span>', body, re.S) or [None, ""])[1]).strip()
                locs = strip_html((re.search(r'location-name">(.*?)</span>', body, re.S) or [None, ""])[1])
                for loc in [l.strip() for l in locs.split("|") if l.strip()]:
                    city, _, st = loc.rpartition(",")
                    raw = f"{prop} - {city}" if prop and city else (city or loc)
                    yield job(title, base + href, raw, st.strip())
            cur += 1
            time.sleep(1)


def icims(url):
    """iCIMS job boards (careers-xxx.icims.com). Uses the NC location filter."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    pr = 0
    while pr < 40:
        r = call("GET", f"{base}/jobs/search", headers=HTML, params={"ss": 1, "searchLocation": "12781-12817-", "pr": pr, "in_iframe": 1})
        rows = re.split(r'<div class="row"', r.text)[1:]
        found = 0
        for row in rows:
            m = re.search(r'<a href="([^"]+/jobs/\d+/[^"]*)"[^>]*>.*?<h3[^>]*>(.*?)</h3>', row, re.S)
            if not m:
                continue
            found += 1
            link = re.sub(r"[?&]in_iframe=1", "", m.group(1).replace("&amp;", "&"))
            title = strip_html(m.group(2)).strip()
            header = strip_html((re.search(r'class="col-xs-6 header left">(.*?)</div>', row, re.S) or [None, ""])[1])
            locs = re.findall(r"[A-Z]{2}-[A-Z]{2}-[^|]+", header) or [header.split(":")[-1]]
            prop = strip_html((re.search(r'(?:Property|Property Name|Community|Community Name)</span>\s*</dt>\s*<dd[^>]*>(.*?)</dd>',
                                         row, re.S) or [None, ""])[1]).strip()
            for loc in [l.strip() for l in locs if l.strip()] or [""]:
                parts = loc.split("-", 2)  # US-NC-Charlotte
                st, city = (parts[1], parts[2]) if len(parts) == 3 else ("NC", loc)
                yield job(title, link, f"{prop} - {city}" if prop and city else city, st, extra=prop)
        if not found or "Next page of results" not in r.text:
            break
        pr += 1
        time.sleep(1)


def dayforce(url):
    """Dayforce job boards: jobs.dayforcehcm.com/en-US/<client>/<board>."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    if re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
        parts = parts[1:]
    ns, board = parts[0], parts[1]
    base = "https://jobs.dayforcehcm.com"
    S.get(f"{base}/en-US/{ns}/{board}", timeout=TIMEOUT)
    token = S.get(f"{base}/api/auth/csrf", timeout=TIMEOUT).json()["csrfToken"]
    start, total = 0, None
    while total is None or start < total:
        d = call("POST", f"{base}/api/geo/{ns}/jobposting/search",
                 headers={"Content-Type": "application/json", "x-csrf-token": token},
                 json={"clientNamespace": ns, "jobBoardCode": board, "cultureCode": "en-US",
                       "distanceUnit": 0, "paginationStart": start}).json()
        posts = d.get("jobPostings") or []
        total = d.get("maxCount", 0)
        for j in posts:
            link = f"{base}/en-US/{ns}/{board}/jobs/{j['jobPostingId']}"
            for loc in j.get("postingLocations") or [{}]:
                addr = loc.get("formattedAddress") or ""
                prop = addr.split(",")[0] if addr.count(",") >= 3 else ""
                city = loc.get("cityName") or ""
                yield job(j["jobTitle"], link, f"{prop} - {city}" if prop and city else city,
                          loc.get("stateCode"), j.get("postingStartTimestampUTC"), extra=addr)
        if not posts:
            break
        start += len(posts)
        time.sleep(1)


def hirebridge(url):
    """Hirebridge career centers: recruit.hirebridge.com/v3/CareerCenter/v2?cid=1234."""
    cid = parse_qs(urlparse(url).query)["cid"][0]
    r = call("GET", "https://hbapi.hirebridge.com/careercenter/v2/GetJobListings",
             params={"cid": cid, "language": "en", "nodesc": 1, "startrow": 1, "endrow": 5000})
    data = r.json()
    if isinstance(data, str):
        data = json.loads(data)
    for j in data:
        posted = j.get("publicdate") or ""
        m = re.match(r"(\d+)/(\d+)/(\d{4})", posted)
        posted = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None
        loc = j.get("location") or {}
        extra = json.dumps(loc) if isinstance(loc, dict) else str(loc)
        yield job(j.get("jobtitle"), j.get("url"), j.get("jobloccity") or j.get("joblocname"),
                  j.get("joblocstate"), posted, extra=extra)


def jibe(url):
    """iCIMS Jibe career sites (e.g. careers.willowbridgepc.com) with /api/jobs."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    for where in ("North Carolina", "Rock Hill, South Carolina"):
        page = 1
        while page <= 30:
            d = call("GET", f"{base}/api/jobs", params={"page": page, "limit": 100, "location": where,
                                                         "woe": 8 if "," not in where else 7,
                                                         "stretchUnit": "MILES", "stretch": 25}).json()
            jobs_ = d.get("jobs") or []
            for item in jobs_:
                j = item.get("data") or item
                link = f"{base}/jobs/{j.get('slug') or j.get('req_id')}"
                for loc in [j] + list(j.get("additional_locations") or []):
                    yield job(j.get("title"), link, loc.get("city") or loc.get("location_name"),
                              loc.get("state"), j.get("posted_date"), extra=loc.get("postal_code") or "")
            if len(jobs_) < 100:
                break
            page += 1
            time.sleep(1)


def isolvedhire(url):
    """isolved Hire boards: <company>.isolvedhire.com/jobs/."""
    host = urlparse(url).netloc
    page = call("GET", f"https://{host}/jobs/", headers=HTML).text
    m = re.search(r'domain_id["\s:=]+(\d+)|/core/jobs/(\d+)|domainId=(\d+)', page)
    dom = next(g for g in m.groups() if g)
    d = call("GET", f"https://{host}/core/jobs/{dom}", params={"getParams": json.dumps({"isInternal": 0})}).json()
    for j in (d.get("data") or {}).get("jobs") or []:
        pay = fmt_pay(j.get("minSalary"), j.get("maxSalary"), "hour" if "hour" in (j.get("payTypeFrame") or "") else None)
        prop = j.get("classification") or ""
        city = j.get("city") or ""
        yield job(j.get("title"), j.get("jobUrl"), f"{prop} - {city}" if prop and city else city,
                  j.get("abbreviation"), None, pay, extra=j.get("jobLocation") or "")


def jobvite(url):
    """Jobvite boards: jobs.jobvite.com/<company>/jobs."""
    company = [p for p in urlparse(url).path.split("/") if p][0]
    seen, p = set(), 0
    while p < 30:
        html = call("GET", f"https://jobs.jobvite.com/{company}/jobs", headers=HTML, params={"p": p} if p else None).text
        rows = re.findall(r'<a href="(/%s/job/[^"]+)">(.*?)</a>\s*</td>\s*<td class="jv-job-list-location">(.*?)</td>' % re.escape(company), html, re.S)
        rows += re.findall(r'<a href="(/%s/job/[^"]+)">\s*<div class="jv-featured-job-title">(.*?)</div>\s*'
                           r'<div class="jv-featured-job-location">(.*?)</div>' % re.escape(company), html, re.S)
        new = [r for r in rows if r[0] not in seen]
        for href, title, loc in new:
            seen.add(href)
            loc = strip_html(loc).strip()
            city, _, st = loc.rpartition(",")
            yield job(strip_html(title).strip(), f"https://jobs.jobvite.com{href}", city or loc, st.strip())
        if not new or "jv-pagination-next" not in html:
            break
        p += 1
        time.sleep(1)


def mimg(url):
    """Monarch (MIMG) site, which lists its Jobvite jobs as JSON."""
    host = urlparse(url).netloc
    for j in call("GET", f"https://{host}/api/job/getAllJobs").json():
        yield job(j.get("title"), f"https://{host}/jobs?eid={j.get('eId')}", j.get("locationCity"),
                  j.get("locationState"), None, extra=j.get("locationPostalCode") or "")


def paycor(url):
    """Paycor Recruiting (Newton) boards: recruitingbypaycor.com/career/CareerHome.action?clientId=..."""
    html = call("GET", url.split("&parentUrl")[0], headers=HTML).text
    for href, title, desc in re.findall(
            r'gnewtonCareerGroupJobTitleClass">\s*<a href="([^"]+)"[^>]*>(.*?)</a>\s*</div>\s*'
            r'<div class="gnewtonCareerGroupJobDescriptionClass">(.*?)</div>', html, re.S):
        desc = strip_html(desc).strip()  # "Argento on the Broad, 14 Argento Way, Arden, NC"
        parts = [p.strip() for p in desc.split(",")]
        st = parts[-1] if parts and re.fullmatch(r"[A-Z]{2}", parts[-1]) else ""
        city = parts[-2] if st and len(parts) >= 2 else ""
        prop = parts[0] if len(parts) >= 4 else ""
        yield job(strip_html(title).strip(), href.replace("&amp;", "&"),
                  f"{prop} - {city}" if prop and city else (city or desc), st, extra=desc)


def jazzhr(url):
    """JazzHR boards: <company>.applytojob.com/apply."""
    host = urlparse(url).netloc
    html = call("GET", f"https://{host}/apply", headers=HTML).text
    for href, title, loc in re.findall(
            r"""<h3 class=['"]list-group-item-heading['"]>\s*<a href=['"]([^'"]+)['"]>(.*?)</a>.*?fa-map-marker['"]></i>(.*?)</li>""", html, re.S):
        loc = strip_html(loc).strip()
        city, _, st = loc.rpartition(",")
        yield job(strip_html(title).strip(), href, city or loc, st.strip())


def rippling(url):
    """Rippling ATS boards: ats.rippling.com/<board>/jobs (data is in the page's __NEXT_DATA__)."""
    slug = [p for p in urlparse(url).path.split("/") if p][0]
    page, pages = 0, 1
    while page < pages and page < 30:
        html = call("GET", f"https://ats.rippling.com/{slug}/jobs", headers=HTML, params={"page": page} if page else None).text
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
        if not m:
            break
        nd = json.loads(m.group(1))
        data = None
        for q in nd.get("props", {}).get("pageProps", {}).get("dehydratedState", {}).get("queries", []):
            dd = (q.get("state") or {}).get("data")
            if isinstance(dd, dict) and "items" in dd:
                data = dd
                break
        if not data:
            break
        pages = data.get("totalPages") or 1
        for j in data["items"]:
            for loc in j.get("locations") or [{}]:
                yield job(j.get("name"), j.get("url"), loc.get("city") or loc.get("name"), loc.get("stateCode"))
        page += 1


def oasis(url):
    """Oasis Recruit boards: <company>.oasisrecruit.com."""
    host = urlparse(url).netloc
    html = call("GET", f"https://{host}/", headers=HTML).text
    seen = set()
    for href, title, loc in re.findall(
            r'<a class="mobile-apply-link" href="(/job/\d+/[^"]*)">\s*<h2>(.*?)</h2>.*?<div class="job-location">(.*?)</div>', html, re.S):
        if href in seen:
            continue
        seen.add(href)
        loc = strip_html(loc).strip()
        city, _, st = loc.rpartition(",")
        yield job(strip_html(title).strip(), f"https://{host}{href}", city or loc, st.strip())


def duda_gallery(url):
    """Job lists built as a photo gallery on Duda sites (e.g. Capital Square Living)."""
    u = urlparse(url)
    html = call("GET", url, headers=HTML).text
    seen = set()
    for title, loc, href in re.findall(
            r'<h3[^>]*class="caption-title[^"]*"[^>]*>(.*?)</h3>\s*<div[^>]*class="caption-text[^"]*"[^>]*>(.*?)</div>\s*'
            r'<a[^>]*href="([^"]+)"', html, re.S):
        if href in seen:
            continue
        seen.add(href)
        loc = strip_html(loc).strip()  # "Abbington Place - Greensboro, NC 27407"
        m = re.search(r"([^,-]+),\s*([A-Z]{2})\b", loc)
        prop = loc.split(" - ")[0].strip() if " - " in loc else ""
        city, st = (m.group(1).strip(), m.group(2)) if m else (loc, "")
        link = href if href.startswith("http") else f"https://{u.netloc}{href.replace(' ', '%20')}"
        yield job(strip_html(title).strip(), link, f"{prop} - {city}" if prop else city, st, extra=loc)


def oracle(url):
    """Oracle Recruiting Cloud (Candidate Experience) sites, e.g. Camden."""
    u = urlparse(url)
    site = re.search(r"/sites/([^/]+)", u.path).group(1)
    api = f"https://{u.netloc}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    # Big employers (Sherwin-Williams) have thousands of jobs: use the NC location filter when there is one.
    nc_filter = ""
    try:
        facets = call("GET", api, params={"onlyData": "true", "expand": "locationsFacet",
                                          "finder": f"findReqs;siteNumber={site},facetsList=LOCATIONS,limit=1,offset=0"}).json()
        for f in (facets.get("items") or [{}])[0].get("locationsFacet") or []:
            if re.match(r"(NC|North Carolina),", f.get("Name") or ""):
                nc_filter = f",selectedLocationsFacet={f['Id']}"
    except Exception:
        pass
    offset = 0
    while offset < 2000:
        d = call("GET", api,
                 params={"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                         "finder": f"findReqs;siteNumber={site}{nc_filter},limit=200,offset={offset}"}).json()
        item = (d.get("items") or [{}])[0]
        reqs = item.get("requisitionList") or []
        for r in reqs:
            title = r.get("Title") or ""
            prop = title.split("|", 1)[1].strip() if "|" in title else ""
            link = f"https://{u.netloc}/hcmUI/CandidateExperience/en/sites/{site}/job/{r.get('Id')}"
            locs = [r.get("PrimaryLocation") or ""] + [s.get("Name") or "" for s in r.get("secondaryLocations") or []]
            for loc in [l for l in locs if l]:
                parts = [p.strip() for p in loc.split(",")]  # "Raleigh, NC, United States"
                city, st = (parts[0], parts[1]) if len(parts) >= 2 else (loc, "")
                yield job(title.split("|")[0].strip(), link, f"{prop} - {city}" if prop else city, st,
                          r.get("PostedDate"))
        offset += 200
        if len(reqs) < 200:
            break


# ---------- sites that only show jobs after their page runs JavaScript ----------
# These open the page in a headless browser (Playwright), the same as a person would.

DEBUG = {}


def _browser_page(p):
    b = p.chromium.launch()
    pg = b.new_page(user_agent=S.headers["User-Agent"], viewport={"width": 1280, "height": 900})
    return b, pg


def paycom(url):
    """Paycom career pages (www.paycomonline.net/v4/ats/web.php/portal/<key>/career-page)."""
    from playwright.sync_api import sync_playwright
    cards = {}
    with sync_playwright() as p:
        b, pg = _browser_page(p)
        try:
            pg.goto(url, wait_until="networkidle", timeout=90000)
            pg.wait_for_selector('a[href*="/jobs/"]', timeout=30000)
            n = 1
            while n <= 60:
                for href, text in pg.eval_on_selector_all(
                        'a[href*="/jobs/"]', "els => els.map(a => [a.href, a.innerText])"):
                    cards.setdefault(href, text)
                nxt = pg.get_by_role("button", name=str(n + 1), exact=True)
                if nxt.count() == 0:
                    break
                first = pg.eval_on_selector('a[href*="/jobs/"]', "a => a.href")
                nxt.first.click()
                try:
                    pg.wait_for_function(
                        "f => { const a = document.querySelector('a[href*=\"/jobs/\"]'); return a && a.href !== f; }",
                        arg=first, timeout=20000)
                except Exception:
                    pg.wait_for_timeout(2500)
                n += 1
        finally:
            b.close()
    for href, text in cards.items():
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        if not lines:
            continue
        title = re.sub(r"\s*\(\d+\)\s*$", "", lines[0])
        loc = next((l for l in lines[1:] if re.search(r",\s*[A-Z]{2}\b", l)), "")
        m = re.search(r"^(.*?)\s+-\s+([^,]+),\s*([A-Z]{2})\b", loc)  # "Nova Lake Norman - Mooresville, NC 28117"
        if m:
            yield job(title, href, f"{m.group(1)} - {m.group(2)}", m.group(3), extra=loc)
        else:
            m = re.search(r"([^,]+),\s*([A-Z]{2})\b", loc)
            yield job(title, href, m.group(1) if m else loc, m.group(2) if m else "", extra=loc)


def _job_lists(obj, out):
    """Find lists of job-like dicts anywhere in some JSON."""
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj[:5]):
            out.append(obj)
        for x in obj:
            _job_lists(x, out)
    elif isinstance(obj, dict):
        for v in obj.values():
            _job_lists(v, out)


def _pick(d, *names):
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if low.get(n) not in (None, ""):
            return low[n]
    return None


def asset_living(url):
    """Asset Living's careers page, which loads its job list (Paradox links) with JavaScript."""
    from playwright.sync_api import sync_playwright
    bodies = []
    with sync_playwright() as p:
        b, pg = _browser_page(p)

        def grab(r):
            if "asset-jobs-api" in r.url or ("jobs" in r.url and "json" in (r.headers.get("content-type") or "")):
                try:
                    bodies.append(r.json())
                except Exception:
                    pass
        seen_urls = []
        pg.on("response", grab)
        pg.on("request", lambda r: seen_urls.append(r.url) if r.resource_type in ("xhr", "fetch") else None)
        try:
            pg.goto(url, wait_until="domcontentloaded", timeout=90000)
            for _ in range(60):  # its job server can take a minute to wake up
                if bodies:
                    break
                pg.wait_for_timeout(2000)
            pg.wait_for_timeout(2000)
        finally:
            b.close()
        DEBUG["asset_living_requests"] = [u for u in seen_urls if "google" not in u][:15]
    lists = []
    for body in bodies:
        _job_lists(body, lists)
    items = max(lists, key=len) if lists else []
    DEBUG["asset_living_keys"] = sorted(items[0].keys()) if items else [f"{len(bodies)} json responses, no job list"]
    for it in items:
        flat = {}
        for k, v in it.items():
            if isinstance(v, dict):
                for k2, v2 in v.items():
                    flat[f"{k2}"] = v2
            flat[k] = v
        title = _pick(flat, "title", "jobtitle", "job_title", "name", "position", "positiontitle")
        city = _pick(flat, "city", "jobcity", "locationcity", "location_city")
        st = _pick(flat, "state", "statecode", "state_code", "jobstate", "region", "locationstate")
        link = _pick(flat, "url", "applyurl", "apply_url", "joburl", "job_url", "link", "applylink")
        if not link:
            jid = _pick(flat, "job_id", "jobid", "id", "requisitionid")
            link = f"https://olivia.paradox.ai/co/AssetLiving4/Job?job_id={jid}&posting_type=1" if jid else url
        loc = _pick(flat, "location", "locationname", "address", "fulladdress") or ""
        if isinstance(loc, (dict, list)):
            loc = json.dumps(loc)
        if title:
            yield job(str(title), str(link), str(city or loc), str(st or ""),
                      extra=" ".join(str(v) for v in flat.values() if isinstance(v, (str, int)))[:1500])


def bgsf(url):
    """BGSF (property management staffing) job board: jobs.bgsf.com."""
    seen = set()
    for pg in range(1, 15):
        html = call("GET", "https://jobs.bgsf.com/JobSearch", headers=HTML, params={"take": 100, "pg": pg}).text
        cards = re.findall(r'<a href="(/JobBoard/JobDetails/\d+)">(.*?)</a>(.*?)(?=<a href="/JobBoard/JobDetails/|$)', html, re.S)
        new = 0
        for href, title, rest in cards:
            if href in seen:
                continue
            seen.add(href)
            new += 1
            loc = strip_html((re.search(r"Location:</label>(.*?)</div>", rest, re.S) or [None, ""])[1]).strip()
            pay = strip_html((re.search(r"Pay Range:</label>(.*?)</div>", rest, re.S) or [None, ""])[1]).strip() or None
            city, _, st = loc.rpartition(",")
            yield job(strip_html(title).strip(), f"https://jobs.bgsf.com{href}", city or loc, st.strip(), None, pay)
        if not new:
            break
        time.sleep(1)


ADAPTERS = {
    "greenhouse": greenhouse, "workday": workday, "ultipro": ultipro, "adp": adp,
    "ukgready": ukgready, "paylocity": paylocity, "workable": workable,
    "bamboohr": bamboohr, "breezy": breezy, "radancy": radancy, "icims": icims,
    "dayforce": dayforce, "hirebridge": hirebridge, "jibe": jibe, "isolvedhire": isolvedhire,
    "jobvite": jobvite, "mimg": mimg, "paycor": paycor, "jazzhr": jazzhr, "rippling": rippling,
    "oasis": oasis, "duda_gallery": duda_gallery, "oracle": oracle, "paycom": paycom,
    "asset_living": asset_living, "bgsf": bgsf,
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
        "debug": DEBUG,
    }, indent=1))
    placer.save()
    print(f"\nWrote {len(out)} NC jobs ({sum(j['triangle'] for j in out)} in the Triangle) "
          f"from {len({j['employer'] for j in out})} companies.")


def manual_jobs(old, placer):
    """Jobs added by hand in manual_jobs.csv (for companies whose sites can't be read).
    Rows past their 'expires' date (YYYY-MM-DD) are skipped."""
    path = ROOT / "manual_jobs.csv"
    if not path.exists():
        return []
    out = []
    for r in csv.DictReader(path.open(encoding="utf-8")):
        if not (r.get("title") or "").strip() or not (r.get("url") or "").strip():
            continue
        if (r.get("expires") or "").strip() and r["expires"].strip() < TODAY:
            continue
        prop, city = (r.get("property") or "").strip(), (r.get("city") or "").strip()
        j = job(r["title"], r["url"].strip(), f"{prop} - {city}" if prop and city else (city or prop),
                r.get("state") or "NC", (r.get("posted") or "").strip() or None)
        e = {"employer": (r.get("employer") or "").strip(), "industry": "apartment"}
        if finish(j, e, old, placer, {"NC"}):
            j["source"] = "manual"
            out.append(j)
    return out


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
        started = time.time()
        try:
            raw = []
            for item in fn(e["careers_url"]):  # stop a slow site after 6 minutes, keep what we have
                raw.append(item)
                if time.time() - started > 360:
                    print(f"SLOW  {e['employer']}: stopped after 6 minutes", file=sys.stderr)
                    break
            # Which states does this company clearly work in? Used to tell
            # Charlotte, NC from Charlotte, MI when a posting has no state.
            from places import norm_state
            states = {norm_state(j["_st"]) for j in raw} - {""}
            found = [j for j in raw if finish(j, e, old, placer, states)]
            jobs.extend(found)
            report.append({"employer": e["employer"], "status": "ok", "jobs": len(found), "all_jobs_seen": len(raw),
                           "seconds": round(time.time() - started)})
            print(f"OK    {e['employer']}: {len(found)} NC jobs (of {len(raw)})")
        except Exception as ex:  # one broken site shouldn't stop the run
            report.append({"employer": e["employer"], "status": f"error: {ex}"[:200], "jobs": 0,
                           "seconds": round(time.time() - started)})
            print(f"FAIL  {e['employer']}: {ex}", file=sys.stderr)
        time.sleep(1)
    extra = manual_jobs(old, placer)
    jobs.extend(extra)
    report.append({"employer": "(added by hand in manual_jobs.csv)", "status": "ok", "jobs": len(extra)})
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
