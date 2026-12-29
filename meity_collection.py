"""Collect recent MeitY Orders and Notices into meity_items.csv."""
import csv
import html
from datetime import date, datetime, timedelta

import requests

DAYS_BACK = 1
DOCUMENT_TYPE = "Orders and Notices"
URL = "https://www.meity.gov.in/cms/wp-json/document/documents"

cutoff = date.today() - timedelta(days=DAYS_BACK)
rows, seen = [], set()

source_failed = False
try:
    response = requests.get(
        URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=60,
        params={
            "type": DOCUMENT_TYPE,
            "limit": 50,
            "page": 1,
            "sort": "acf",
            "order": "DESC",
        },
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("posts") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("unexpected response: expected a posts list")
    print(f"MeitY {DOCUMENT_TYPE}: read {len(items)} items")
except (requests.RequestException, ValueError, TypeError) as error:
    print(f"MeitY {DOCUMENT_TYPE}: FAILED - {error!r}")
    source_failed = True
    items = []

for item in items:
    try:
        info = item["acf_data"]
        day = datetime.strptime(info["date"], "%d.%m.%Y").date()
        if day < cutoff:
            continue

        title = " ".join(html.unescape(info["title"]).split())
        link = ""
        for entry in info.get("file") or []:
            if not isinstance(entry, dict):
                continue
            pdf = entry.get("pdf")
            if isinstance(pdf, dict) and pdf.get("url"):
                link = str(pdf["url"]).strip()
                if link:
                    break
        if not link:
            print("  no PDF link:", title)
            continue
        if link in seen:
            continue
        seen.add(link)
        rows.append([day, "MeitY", title, link, DOCUMENT_TYPE])
    except (KeyError, ValueError, TypeError) as error:
        print("  skipped item", item.get("ID"), repr(error))

rows.sort(key=lambda row: row[0], reverse=True)

with open("meity_items.csv", "w", newline="", encoding="utf-8-sig") as f:
    writer = csv.writer(f)
    writer.writerow(["Date", "Ministry", "Title", "Link", "Category"])
    for day, *rest in rows:
        writer.writerow([day.strftime("%d/%m/%Y"), *rest])

print(f"Saved {len(rows)} MeitY items to meity_items.csv")
if source_failed:
    raise SystemExit(f"MeitY source failed: {DOCUMENT_TYPE}")
