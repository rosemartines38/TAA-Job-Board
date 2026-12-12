"""Works out which NC city (and county) a job is in, even when the hiring site
only gives a property name like "Ascent Apartment Homes" or "Cielo".

Steps, strongest signal first:
  1. The city field itself, checked against every NC postal city (and the
     SC towns around Charlotte: Rock Hill, Fort Mill, Tega Cay, Indian Land...).
  2. An NC ZIP code anywhere in the location, title or posting text.
  3. "City, NC" written in the location, title or posting text.
  4. An NC city name hiding inside a longer string ("Evolve Lake Norman Mooresville").
  5. The property name: first property_cities.csv (you can edit it), then
     properties we've already placed on an earlier run, then a map lookup
     (OpenStreetMap), cached in data/geocache.json so each name is looked up once.

A job with no state is only counted as NC when the evidence points there and the
city name isn't one that's common in other states the employer works in
(there's a Charlotte in Michigan and a Jacksonville in Florida).
"""
import csv
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import zipcodes

ROOT = Path(__file__).resolve().parent
OVERRIDES = ROOT / "property_cities.csv"
GEOCACHE = ROOT / "data" / "geocache.json"
LEARNED = ROOT / "data" / "learned_properties.json"

# SC counties that are part of Greater Charlotte. Other SC jobs are left out.
SC_CHARLOTTE_COUNTIES = {"York", "Lancaster"}

STATE_NAMES = {"north carolina": "NC", "south carolina": "SC", "georgia": "GA", "tennessee": "TN",
               "virginia": "VA", "florida": "FL", "texas": "TX", "arizona": "AZ", "ohio": "OH",
               "colorado": "CO", "maryland": "MD", "alabama": "AL", "district of columbia": "DC",
               "pennsylvania": "PA", "new york": "NY", "new jersey": "NJ", "kentucky": "KY",
               "indiana": "IN", "illinois": "IL", "michigan": "MI", "missouri": "MO",
               "oklahoma": "OK", "louisiana": "LA", "mississippi": "MS", "arkansas": "AR",
               "nevada": "NV", "utah": "UT", "california": "CA", "washington": "WA",
               "oregon": "OR", "delaware": "DE", "west virginia": "WV", "kansas": "KS",
               "nebraska": "NE", "iowa": "IA", "minnesota": "MN", "wisconsin": "WI",
               "massachusetts": "MA", "connecticut": "CT", "new mexico": "NM", "idaho": "ID"}
US_CODES = set(STATE_NAMES.values())

# Neighborhoods and nicknames -> the city people would search for.
ALIASES = {
    "uptown charlotte": "charlotte", "south end": "charlotte", "southend": "charlotte",
    "southpark": "charlotte", "south park": "charlotte", "ballantyne": "charlotte",
    "university city": "charlotte", "noda": "charlotte", "plaza midwood": "charlotte",
    "dilworth": "charlotte", "myers park": "charlotte", "steele creek": "charlotte",
    "north hills": "raleigh", "downtown raleigh": "raleigh", "brier creek": "raleigh",
    "midtown raleigh": "raleigh", "downtown durham": "durham", "rtp": "durham",
    "research triangle park": "durham", "research triangle": "durham",
    "lake norman": "mooresville", "lake wylie": "lake wylie", "mt holly": "mount holly",
    "mt airy": "mount airy", "mt olive": "mount olive", "fuquay": "fuquay varina",
    "winston": "winston salem", "ws": "winston salem", "bermuda run": "bermuda run",
}

# How a few cities are written (the ZIP data drops hyphens).
DISPLAY = {"winston salem": "Winston-Salem", "fuquay varina": "Fuquay-Varina",
           "kill devil hills": "Kill Devil Hills"}

# Words that are NC town names but also everyday words in property names.
TOO_COMMON = {"star", "spring lake", "lake park", "midway", "marion", "franklin", "washington",
              "clinton", "madison", "jackson", "columbia", "mount pleasant", "fairview",
              "hamilton", "lincoln", "plymouth", "warsaw", "garland", "woodland", "oakboro",
              "red oak", "pine level", "pinebluff", "river bend", "forest city", "lake lure",
              "seven springs", "oak ridge", "oak island", "sunset beach", "grover", "dobson",
              "parkton", "creswell", "faith", "hope mills", "trinity", "denton", "salem",
              "summerfield", "hampstead", "walnut cove", "white lake", "spring hope",
              "maple hill", "vale", "hope", "union", "liberty", "unionville", "stoneville",
              "greystone", "bear creek", "cedar mountain", "west end", "biscoe", "alliance",
              "harmony", "ash", "bath", "cove city", "glen alpine", "flat rock", "bethel",
              "aurora", "everetts", "milton", "riverside", "vanceboro", "magnolia", "sterling",
              "concord", "monroe", "lexington", "oxford", "henderson", "wilson", "graham",
              "davidson", "belmont", "aberdeen", "elon", "benson", "boone", "supply",
              "statesville", "waxhaw", "arden", "candler", "advance", "dallas", "stanley",
              "lowell", "denver", "sherrills ford", "terrell", "vass", "cameron", "harrisburg",
              "kenly", "durham", "jacksonville", "greenville", "wilmington", "fayetteville",
              "charlotte", "salisbury", "burlington", "clayton", "sanford", "smithfield",
              "kinston", "goldsboro", "shelby", "lenoir", "morganton", "albemarle",
              "lumberton", "laurinburg", "rockingham", "roxboro", "carthage", "hickory",
              "asheboro", "reidsville", "eden", "thomasville", "lincolnton", "newton",
              "conover", "mocksville", "pittsboro", "siler city", "zebulon", "wendell",
              "clemmons", "lewisville", "archdale", "jamestown", "gibsonville", "mebane",
              "garner", "raleigh", "cary", "apex", "chapel hill", "greensboro", "high point",
              "matthews", "pineville", "cornelius", "huntersville", "mooresville", "gastonia",
              "kannapolis", "asheville", "new bern", "rocky mount", "morehead city", "wake forest",
              "holly springs", "knightdale", "morrisville", "hillsborough", "carrboro"}
# (Big city names are in TOO_COMMON only for the "hiding inside a longer string"
#  search when we have no state; they're matched normally everywhere else.)


def key(s):
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"\bmt\.?\s", "mount ", s)
    s = re.sub(r"\bst\.?\s", "saint ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _build():
    county = defaultdict(Counter)       # (state, city key) -> Counter(county)
    zips_by_name = defaultdict(Counter)  # city key -> Counter(state) (how many ZIPs per state)
    zip_city = {}
    for z in zipcodes.list_all():
        st = z["state"]
        if st not in US_CODES or z.get("zip_code_type") == "MILITARY":
            continue
        names = [z["city"]] + list(z.get("acceptable_cities") or [])
        for i, name in enumerate(names):
            k = key(name)
            zips_by_name[k][st] += 1 if i == 0 else 0.25
            if st in ("NC", "SC"):
                county[(st, k)][(z.get("county") or "").replace(" County", "")] += 1 if i == 0 else 0.25
        if st in ("NC", "SC"):
            zip_city[z["zip_code"]] = (st, key(z["city"]))
    city_county = {k: c.most_common(1)[0][0] for k, c in county.items()}
    return city_county, zips_by_name, zip_city


CITY_COUNTY, ZIPS_BY_NAME, ZIP_CITY = _build()
NC_NAMES = sorted({c for (s, c) in CITY_COUNTY if s == "NC"} | {a for a, c in ALIASES.items()
                   if ("NC", c) in CITY_COUNTY}, key=len, reverse=True)


def display(city_key):
    if city_key in DISPLAY:
        return DISPLAY[city_key]
    small = {"of", "the", "and", "at", "on"}
    return " ".join(w if (i and w in small) else w[:1].upper() + w[1:] for i, w in enumerate(city_key.split()))


def norm_state(s):
    s = (s or "").strip()
    if not s:
        return ""
    m = re.search(r"\b([A-Z]{2})\b", s)
    low = s.lower()
    for name, code in STATE_NAMES.items():
        if low.startswith(name):
            return code
    if m and m.group(1) in US_CODES:
        return m.group(1)
    return ""


def _nc_place(st, city_key):
    """(state, Display City, County) if this is an NC city or a Charlotte-area SC town."""
    city_key = ALIASES.get(city_key, city_key)
    if ("NC", city_key) in CITY_COUNTY and st in ("NC", ""):
        return "NC", display(city_key), CITY_COUNTY[("NC", city_key)]
    if ("SC", city_key) in CITY_COUNTY and st in ("SC", ""):
        cty = CITY_COUNTY[("SC", city_key)]
        if cty in SC_CHARLOTTE_COUNTIES and (st == "SC" or city_key in ("rock hill", "fort mill", "tega cay", "indian land", "lake wylie")):
            return "SC", display(city_key), cty
    return None


def mostly_nc(city_key, other_states):
    """With no state given: is this city name clearly the NC one?"""
    city_key = ALIASES.get(city_key, city_key)
    c = ZIPS_BY_NAME.get(city_key, Counter())
    nc = c.get("NC", 0)
    if not nc:
        return city_key in ALIASES and ("NC", ALIASES[city_key]) in CITY_COUNTY
    rivals = [n for s, n in c.items() if s != "NC" and (s in other_states or n >= nc)]
    return not rivals or nc >= 3 * max(rivals)


def split_location(raw):
    """'Hawthorne At Friendly - 900 Hobbs Rd - Greensboro' -> ('Greensboro', 'Hawthorne At Friendly')."""
    raw = re.sub(r"\s+", " ", (raw or "")).strip()
    if not raw or re.fullmatch(r"\d+ locations?|multiple locations?|various|remote|tbd", raw, re.I):
        return "", None
    prop = None
    parts = [p.strip() for p in re.split(r"\s+[-–|]\s+", raw) if p.strip()]
    if len(parts) > 1:
        prop, raw = parts[0], parts[-1]
    raw = re.sub(r",?\s*\b(USA?|United States)\b\.?$", "", raw).strip(" ,")
    raw = re.sub(r",?\s*\d{5}(-\d{4})?$", "", raw).strip(" ,")
    first = re.split(r",", raw)[0].strip()
    first = re.split(r"\s*/\s*|\s+or\s+|\s*&\s*", first)[0].strip()
    return first, prop


def title_property(title):
    """'Maintenance Technician - Waterford Creek (Lease Up)' -> 'Waterford Creek'."""
    t = re.sub(r"\([^)]*\)", "", title or "")
    m = re.search(r"\s(?:-|–|at|@|\|)\s+(.+)$", t, re.I)
    if not m:
        return None
    p = m.group(1).strip(" -")
    if re.search(r"\b(part|full)[ -]time\b|sign.?on|bonus|certified|multi.?site|lease up|area$|^luxury|apartment community$|new development",
                 p, re.I) or len(p) < 3:
        return None
    return p


class Placer:
    def __init__(self, geocode=True, max_lookups=60):
        self.overrides = {}
        if OVERRIDES.exists():
            for r in csv.DictReader(OVERRIDES.open(encoding="utf-8")):
                if (r.get("property") or "").strip():
                    self.overrides[key(r["property"])] = (r.get("city") or "").strip()
        self.geocache = json.loads(GEOCACHE.read_text()) if GEOCACHE.exists() else {}
        self.learned = json.loads(LEARNED.read_text()) if LEARNED.exists() else {}
        self.geocode_on = geocode
        self.lookups_left = max_lookups
        self.checks = []    # guesses a person may want to double-check
        self.unplaced = []  # no state and nothing pointing to NC

    def save(self):
        GEOCACHE.parent.mkdir(parents=True, exist_ok=True)
        GEOCACHE.write_text(json.dumps(self.geocache, indent=1, sort_keys=True))
        LEARNED.write_text(json.dumps(self.learned, indent=1, sort_keys=True))

    # ---- the cascade ----
    def place(self, j, employer_states):
        raw_loc, raw_st, extra = j.pop("_loc", ""), j.pop("_st", ""), j.pop("_extra", "")
        title = j["title"]
        st = norm_state(raw_st)
        if st and st not in ("NC", "SC"):
            return False
        city_txt, prop = split_location(raw_loc)
        if st == "SC":  # only the Charlotte-area SC towns count
            k = ALIASES.get(key(city_txt), key(city_txt))
            if ("SC", k) in CITY_COUNTY and CITY_COUNTY[("SC", k)] not in SC_CHARLOTTE_COUNTIES:
                return False
        if not prop and city_txt and not _nc_place("", key(city_txt)) and not re.search(r"\d", city_txt) \
                and key(city_txt) not in ("corporate", "corporate office", "headquarters", "remote"):
            prop = city_txt  # the "city" is really a property name
        others = employer_states - {"NC"}

        def done(state, city, county, how, guess=False):
            j.update(state=state, city=city, county=county, property=j.get("property") or prop, placed_by=how)
            if guess:
                self.checks.append({"employer": j.get("employer"), "title": title, "location": raw_loc,
                                    "placed_in": city, "how": how})
            if prop and city:
                self.learned.setdefault(key(prop), city)
            return True

        # 1. the city field
        if city_txt:
            k = key(city_txt)
            p = _nc_place(st, k)
            if p and (st or p[0] == "SC" or mostly_nc(k, others)):
                return done(*p, "city")
        texts = [raw_loc, title, extra]
        # 2. an NC (or York/Lancaster SC) ZIP code
        if st in ("NC", "SC", ""):
            for t in texts:
                for z in re.findall(r"\b(2[789]\d{3})(?:-\d{4})?\b", t or ""):
                    if z in ZIP_CITY:
                        zst, zk = ZIP_CITY[z]
                        p = _nc_place(zst, zk)
                        if p and (not st or st == p[0]):
                            return done(*p, "zip")
        # 3. "City, NC" written out
        for t in texts:
            for m in re.finditer(r"([A-Za-z][A-Za-z .'-]{1,30}?),?\s+(NC|N\.C\.|North Carolina|SC|South Carolina)\b", t or ""):
                mst = norm_state(m.group(2).replace(".", ""))
                if st and mst != st:
                    continue
                words = key(m.group(1)).split()
                for n in range(min(4, len(words)), 0, -1):  # longest tail that's a real town
                    p = _nc_place(mst, " ".join(words[-n:]))
                    if p:
                        return done(*p, "city, state in text")
                if mst == "NC" and not st:
                    st = "NC"  # we know it's NC even if the town isn't clear
        # 4. a city name hiding in a longer location string
        hay = " " + key(raw_loc) + " "
        for name in NC_NAMES:
            if f" {name} " in hay:
                if st == "NC" or (not st and name not in TOO_COMMON and len(name) >= 5 and mostly_nc(name, others)):
                    p = _nc_place("NC", name)
                    if p:
                        return done(*p, "city name inside location", guess=True)
        # 5. the property name
        props = [p for p in [prop, city_txt if city_txt and not _nc_place("", key(city_txt)) else None,
                             title_property(title)] if p]
        for pr in props:
            k = key(pr)
            for source, table in (("property list", self.overrides), ("earlier run", self.learned)):
                if table.get(k):
                    p = _nc_place(st, key(table[k]))
                    if p:
                        j["property"] = j.get("property") or pr
                        return done(*p, source)
            p = self.geocode(pr, st)
            if p:
                j["property"] = j.get("property") or pr
                return done(*p, "map lookup", guess=True)
        if st == "NC":  # NC for sure, town unknown: still show it under All of NC
            return done("NC", "", "", "state only")
        if not st:
            self.unplaced.append({"employer": j.get("employer"), "title": title, "location": raw_loc,
                                  "url": j.get("url")})
        return False

    def geocode(self, name, st):
        k = key(name)
        if len(k) < 4 or k in ("apartments", "apartment homes", "corporate", "corporate office"):
            return None
        if k not in self.geocache:
            if not self.geocode_on or self.lookups_left <= 0:
                return None
            self.lookups_left -= 1
            res = _osm_lookup(name)
            if res is None:
                return None  # lookup failed: try again next run
            self.geocache[k] = res
        hits = self.geocache[k] or []
        # keep only results whose name really is this property
        want = set(k.split()) - {"apartments", "apartment", "homes", "the", "at", "of", "and"}
        good = [h for h in hits if want and len(want & set(key(h["name"]).split())) >= max(1, round(len(want) * .7))]
        places = {(h["state"], h["city"]) for h in good if h.get("city")}
        nc = [p for p in places if p[0] in ("NC", "SC") and (not st or p[0] == st)]
        if not nc:
            return None
        if not st and len(places) != len(nc):
            return None  # same name in another state too: don't guess
        if len({c for _, c in nc}) > 1:
            return None  # two NC towns with this name: don't guess
        s, c = nc[0]
        if st and s != st:
            return None
        return _nc_place(s, key(c))


def _osm_lookup(name):
    import requests
    time.sleep(1.1)  # OpenStreetMap asks for no more than one request a second
    try:
        r = requests.get("https://nominatim.openstreetmap.org/search",
                         params={"q": name, "countrycodes": "us", "format": "jsonv2", "addressdetails": 1, "limit": 8},
                         headers={"User-Agent": "nc-apartment-job-board/1.0 (github.com/rosemartines38/TAA-Job-Board)"},
                         timeout=20)
        r.raise_for_status()
        out = []
        for h in r.json():
            a = h.get("address") or {}
            out.append({"name": h.get("name") or "", "state": STATE_NAMES.get((a.get("state") or "").lower(), ""),
                        "city": a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or ""})
        return out
    except Exception:
        return None  # try again next run
