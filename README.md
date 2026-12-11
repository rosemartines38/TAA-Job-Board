# Triangle Apartment Jobs (TAA job board prototype)

Pulls open jobs from apartment management companies' career sites every day and shows the NC / Triangle ones on one searchable page.

## How it works
1. `employers.csv` lists each company, its careers link, and which hiring system it uses.
2. `scrape.py` visits each company where `enabled` is `yes`, keeps NC jobs, sorts them into role types, and writes `data/jobs.json`.
3. `.github/workflows/scrape.yml` runs the scraper daily on GitHub (free).
4. `index.html` is the job board. GitHub Pages (free) hosts the site and republishes when the data changes.

## Hiring systems supported now
Greenhouse, Workday, UKG/UltiPro, ADP Workforce Now, UKG Ready, Paylocity, Workable, BambooHR, Breezy.
Companies on other systems are in `employers.csv` with `enabled = no` until an extractor is written.

## Weekly check (about 10 minutes)
Open `data/report.json`. Any company showing `error` or a sudden drop to 0 jobs probably changed its career site.

## Adding a company
Add a row to `employers.csv`: name, careers link, system, `yes`.

## Run it yourself
```
pip install requests
python scrape.py
```
