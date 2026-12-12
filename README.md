# Triangle Apartment Jobs (TAA job board prototype)

Pulls open jobs from apartment management companies' career sites every day and shows the NC / Triangle ones on one searchable page.

## How it works
1. `employers.csv` lists each company, its careers link, and which hiring system it uses.
2. `scrape.py` visits each company where `enabled` is `yes`, keeps NC jobs, sorts them into role types, and writes `data/jobs.json`.
3. `.github/workflows/scrape.yml` runs the scraper daily on GitHub (free).
4. `index.html` is the job board. GitHub Pages (free) hosts the site and republishes when the data changes.

## Entryway NC page
`entryway/index.html` is the Entryway-branded version of the board (same data). It adds:
- Area: All of NC, Greater Charlotte, Charlotte, Greensboro / Winston-Salem, Greater Raleigh. Areas are set by county, so every town lands in the right one.
- City and Job type are multiple-select. Job types: Leasing, Property Management, Grounds, Porter, Maintenance, Sr. Maintenance, Other (worked out from the job title).
- Industry: Apartment industry only, or Include similar industries. Set each company's `industry` column in `employers.csv` to `apartment` or `similar`.
- Entryway Partner tag on jobs from the companies in `entryway/partners.json` (*benefits subject to availability).

## How jobs get a city
Some hiring sites list a property name ("Ascent Apartment Homes", "Cielo") instead of a city. `places.py` works it out from, in order: the city field, an NC ZIP code, "City, NC" in the location, title or posting, a town name inside the location, then the property name (`property_cities.csv`, which you can edit; properties placed on earlier runs; then an OpenStreetMap lookup). NC jobs with no clear town still show under All of NC as "City not listed". Greater Charlotte jobs in York and Lancaster County, SC (Rock Hill, Fort Mill, Tega Cay, Indian Land) are kept too.

`data/report.json` lists:
- `placed_by_guess`: jobs placed from a town name or map lookup. Check these now and then.
- `no_state_not_placed`: jobs with no state where nothing pointed to NC.
- `nc_city_unknown`: NC jobs with no town.
To fix one, add a row to `property_cities.csv` (`property,city`).

## Hiring systems supported now
Greenhouse, Workday, UKG/UltiPro, ADP Workforce Now, UKG Ready, Paylocity, Workable, BambooHR, Breezy,
Radancy (Greystar), iCIMS, iCIMS Jibe, Dayforce, Hirebridge, isolved Hire, Jobvite, Paycor, JazzHR, Rippling,
Oasis Recruit, plus a couple of one-off company sites (Monarch, Capital Square Living).
Companies on other systems are in `employers.csv` with `enabled = no` until an extractor is written.

## Jobs from companies we can't read automatically
Add them to `manual_jobs.csv` (employer, title, link, city, state, property, posted date, expires date).
They show on the board like any other job until the `expires` date. Use this for partners on Paycom
(IRT Living, RR Living, Community Housing Partners), Asset Living, Banner, Marsh and Easlan.

## Weekly check (about 10 minutes)
Open `data/report.json`. Any company showing `error` or a sudden drop to 0 jobs probably changed its career site.

## Adding a company
Add a row to `employers.csv`: name, careers link, system, `yes`, and `apartment` or `similar`.

## Run it yourself
```
pip install requests zipcodes
python scrape.py              # scrape everything
python scrape.py --reprocess  # just re-place the jobs already saved
```
