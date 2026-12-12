"""Fetch each URL in tools/debug_urls.txt the way the scraper does and save what came back
to data/debug.txt, so we can see what a career site sends to a non-browser client."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scrape import S, TIMEOUT  # same headers as the real scraper

root = Path(__file__).resolve().parent.parent
out = []
for line in (root / "tools" / "debug_urls.txt").read_text().splitlines():
    url = line.strip()
    if not url or url.startswith("#"):
        continue
    try:
        r = S.get(url, timeout=TIMEOUT, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        body = r.text
        out.append(f"=== {url}\nstatus {r.status_code} final {r.url} len {len(body)} type {r.headers.get('content-type')}\n")
        for pat in (r"jv-job-list|list-group-item|iCIMS_JobsTable|caption-title|job-location|mobile-apply-link|row\"", ):
            out.append(f"markers: {len(re.findall(pat, body))}\n")
        m = re.search(r'/jobs/\d+/|/apply/[A-Za-z0-9]{10}/|caption-title|/job/\d+/', body)
        i = max(0, (m.start() if m else 0) - 1200)
        out.append(body[i:i + 3000] + "\n\n")
    except Exception as e:
        out.append(f"=== {url}\nERROR {e}\n\n")
(root / "data" / "debug.txt").write_text("".join(out))
