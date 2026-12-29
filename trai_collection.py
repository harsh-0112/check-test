"""Collect TRAI Regulations from its HTML listing into trai_items.csv."""
import csv
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import requests


URL = "https://trai.gov.in/release-publication/regulations"
OUTPUT = Path(__file__).resolve().parent / "trai_items.csv"
HEADERS = ["Date", "Ministry", "Title", "Link", "Category"]


class RegulationsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self.li_depth = 0
        self.div_depth = 0
        self.capture = None
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "li":
            if self.li_depth == 0:
                self.current = {
                    "title_parts": [],
                    "date_parts": [],
                    "link": "",
                }
            self.li_depth += 1

        if tag == "div":
            classes = set((attrs.get("class") or "").split())
            if self.current is not None:
                if "title-number" in classes:
                    self.capture = ("title_parts", self.div_depth)
                elif "release-date" in classes:
                    self.capture = ("date_parts", self.div_depth)
            self.div_depth += 1

        if self.current is not None and tag == "a":
            href = attrs.get("href", "")
            if href.lower().split("?", 1)[0].endswith(".pdf"):
                if not self.current["link"]:
                    self.current["link"] = urljoin(URL, href)

    def handle_data(self, data):
        if self.current is not None and self.capture:
            self.current[self.capture[0]].append(data)

    def handle_endtag(self, tag):
        if tag == "div":
            self.div_depth = max(0, self.div_depth - 1)
            if self.capture and self.capture[1] == self.div_depth:
                self.capture = None
        elif tag == "li" and self.li_depth:
            self.li_depth -= 1
            if self.li_depth == 0 and self.current is not None:
                title = " ".join(" ".join(self.current["title_parts"]).split())
                date_text = " ".join(" ".join(self.current["date_parts"]).split())
                link = self.current["link"]
                if title and date_text and link:
                    try:
                        day = datetime.strptime(date_text, "%d/%m/%Y").date()
                    except ValueError:
                        self.current = None
                        return
                    self.items.append((day, title, link))
                self.current = None


def parse_items(page_html):
    parser = RegulationsParser()
    parser.feed(page_html)
    return parser.items


def write_items(items):
    with OUTPUT.open("w", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(HEADERS)
        for day, title, link in items:
            writer.writerow([
                day.strftime("%d/%m/%Y"),
                "TRAI",
                title,
                link,
                "Regulations",
            ])


def main():
    try:
        response = requests.get(
            URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=60,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        write_items([])
        raise SystemExit(f"TRAI Regulations source failed: {error}") from error

    items = parse_items(response.text)
    print(f"TRAI Regulations: found {len(items)} items")
    for index, (day, title, link) in enumerate(items[:3], start=1):
        print(
            f"TRAI Regulations item {index}: "
            f"Date={day.strftime('%d/%m/%Y')} | Title={title} | Link={link}"
        )
    write_items(items)
    print(f"Saved {len(items)} TRAI items to {OUTPUT.name}")
    if not items:
        raise SystemExit("TRAI Regulations source returned no parseable items.")


if __name__ == "__main__":
    main()
