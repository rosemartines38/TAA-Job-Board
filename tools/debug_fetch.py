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
        r = S.get(url, timeout=TIMEOUT)
        body = r.text
        out.append(f"=== {url}\nstatus {r.status_code} final {r.url} len {len(body)} type {r.headers.get('content-type')}\n")
        for pat in (r"jv-job-list|list-group-item|iCIMS_JobsTable|caption-title|job-location|mobile-apply-link|row\"", ):
            out.append(f"markers: {len(re.findall(pat, body))}\n")
        i = max(0, max(body.find("list-group-item"), body.find("iCIMS_JobsTable"), body.find("caption-title"), body.find("mobile-apply-link")) - 300)
        out.append(body[:1500] + "\n...\n" + body[i:i + 2500] + "\n\n")
    except Exception as e:
        out.append(f"=== {url}\nERROR {e}\n\n")
(root / "data" / "debug.txt").write_text("".join(out))
