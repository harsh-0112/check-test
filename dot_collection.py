"""Collect recent DoT documents into dot_items.csv (no browser needed)."""
import csv
import html
from datetime import date, datetime, timedelta

import requests

DAYS_BACK = 1
SKIP = {"Staff", "Training"}  # transfers, promotions, courses
SKIP_TITLE_TERMS = [
    "Termination Letters", "Transfer", "Posting", "Promotion", "Vacancy",
    "Nomination",
]
CATEGORIES = ["orders-and-notices", "press-release", "acts-and-policy",
              "gazette-notifications", "publications", "reports",
              "guidelines"]
BASE = "https://www.dot.gov.in/cms/wp-json"


def get_json(path, **params):
    r = requests.get(f"{BASE}/{path}", params=params,
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    return r.json()


def first_file(item):
    """Return (file ID or None, external link or '', number of files)."""
    entries = item["acf_data"].get("file") or []
    ids = [i for e in entries for i in (e.get("file") or [])]
    external = next((e["external_link"] for e in entries
                     if e.get("external_link")), "")
    return (ids[0] if ids else None), external, len(ids)


def pdf_url(file_id):
    posts = get_json("post-page/post", id=file_id).get("posts") or []
    if isinstance(posts, dict):  # one ID may not come back as a list
        posts = [posts] if "acf_data" in posts else list(posts.values())
    pdf = posts[0]["acf_data"].get("pdf") if posts else None
    return pdf.get("url", "") if isinstance(pdf, dict) else ""


cutoff = date.today() - timedelta(days=DAYS_BACK)
rows, seen = [], set()
source_failures = []

for category in CATEGORIES:
    try:
        items = get_json("document/documents", document_category=category,
                         limit=50, page=1, sort="acf", order="DESC")["posts"]
        print(f"{category}: read {len(items)} items")
        for item in items:
            info = item["acf_data"]
            title = " ".join(html.unescape(info["title"]).split())
            if any(term.casefold() in title.casefold()
                   for term in SKIP_TITLE_TERMS):
                print("  skipped:", title)
                continue
            tags = {t["name"] for t in item.get("documents_category") or []}
            try:
                day = datetime.strptime(info["date"], "%d/%m/%Y").date()
            except (KeyError, ValueError):
                continue  # no usable date
            if day < cutoff or tags & SKIP or item["ID"] in seen:
                continue
            seen.add(item["ID"])
            file_id, external, count = first_file(item)
            try:
                link = pdf_url(file_id) if file_id else external
            except Exception as error:  # keep the other items
                print("  lookup failed:", file_id, repr(error))
                link = external
            if not link:
                print("  no link:", title)
                continue
            if count > 1:
                title += f" ({count} files, first one linked)"
            rows.append([day, "DoT", title, link, category])
    except Exception as error:  # one bad category should not stop the rest
        print(f"{category}: FAILED - {error!r}")
        source_failures.append(category)

rows.sort(key=lambda row: row[0], reverse=True)

with open("dot_items.csv", "w", newline="", encoding="utf-8-sig") as f:
    writer = csv.writer(f)
    writer.writerow(["Date", "Ministry", "Title", "Link", "Category"])
    for day, *rest in rows:
        writer.writerow([day.strftime("%d/%m/%Y"), *rest])

print(f"Saved {len(rows)} items to dot_items.csv")
if source_failures:
    raise SystemExit(
        "DoT source failed for categories: " + ", ".join(source_failures)
    )
