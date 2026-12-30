"""Refresh the latest TRAI telecom subscriber snapshot in Google Sheets."""

import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin

import requests
from pypdf import PdfReader

from push_to_sheet import SCOPES, create_gspread_client


REPORTS_URL = (
    "https://www.trai.gov.in/release-publication/reports/"
    "telecom-subscriptions-reports"
)
TAB_NAME = "Stats"
LOG_TAB_NAME = "Log"
ERROR_LOG_COLUMN = 19
ERROR_LOG_HEADER = "TRAI subscriber statistics errors (Asia/Kolkata)"
HEADERS = [
    "Data month",
    "Total subscribers (million)",
    "Private operators (%)",
    "PSU operators (%)",
    "Tele-density excluding M2M cellular mobile (%)",
    "Total wireless (Mobile + FWA) subscribers (million)",
    "Report release date",
    "Report title",
    "Source URL",
    "Updated at (IST)",
]
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; COAI digest)"}
PRIVATE_OPERATORS = {
    "Bharti Airtel",
    "Vodafone Idea",
    "Reliance Jio",
    "Quadrant",
    "Reliance Communications",
    "STPL",
    "Tata Tele",
}
PSU_OPERATORS = {"BSNL", "MTNL", "APSFL"}
MOBILE_OPERATORS = [
    "Bharti Airtel",
    "Vodafone Idea",
    "BSNL",
    "MTNL",
    "Reliance Jio",
]
M2M_OPERATORS = ["Bharti Airtel", "Vodafone Idea", "BSNL", "Reliance Jio"]
WIRELINE_OPERATORS = [
    "APSFL",
    "Bharti Airtel",
    "BSNL",
    "MTNL",
    "Quadrant",
    "Reliance Communications",
    "Reliance Jio",
    "STPL",
    "Tata Tele",
    "Vodafone Idea",
]


class ReportPageParser(HTMLParser):
    """Read report links and labels from TRAI's report listing cards."""

    def __init__(self):
        super().__init__()
        self.items = []
        self.item = None
        self.depth = 0
        self.active_link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if (
            tag == "div"
            and self.item is None
            and "views-view-grid__item" in attrs.get("class", "").split()
        ):
            self.item = {"text": [], "links": []}
            self.depth = 1
            return

        if self.item is None:
            return
        if tag == "div":
            self.depth += 1
        elif tag == "a":
            self.item["links"].append(
                {"href": attrs.get("href", ""), "text": []}
            )
            self.active_link = self.item["links"][-1]

    def handle_endtag(self, tag):
        if self.item is None:
            return
        if tag == "a":
            self.active_link = None
        elif tag == "div":
            self.depth -= 1
            if self.depth == 0:
                self.items.append(self.item)
                self.item = None

    def handle_data(self, data):
        if self.item is None:
            return
        self.item["text"].append(data)
        if self.active_link is not None:
            self.active_link["text"].append(data)


def latest_monthly_report(html):
    parser = ReportPageParser()
    parser.feed(html)
    reports = []
    for item in parser.items:
        text = " ".join(" ".join(item["text"]).split())
        report_match = re.search(
            r"Telecom\s+Subscription\s+Data\s+as\s+on\s+"
            r"([A-Za-z]+),?\s+(20\d{2})",
            text,
            flags=re.IGNORECASE,
        )
        if not report_match:
            continue

        release_match = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", text)
        pdf_links = [
            urljoin(REPORTS_URL, link["href"])
            for link in item["links"]
            if ".pdf" in link["href"].lower()
        ]
        if not release_match or not pdf_links:
            continue

        data_month = datetime.strptime(
            " ".join(report_match.groups()), "%B %Y"
        ).strftime("%B %Y")
        reports.append(
            (
                datetime.strptime(data_month, "%B %Y"),
                datetime.strptime(release_match.group(1), "%d/%m/%Y"),
                report_match.group(0),
                pdf_links[0],
                data_month,
                release_match.group(1),
            )
        )

    if not reports:
        raise ValueError("No monthly TRAI Telecom Subscription Data PDF was found.")
    latest = max(reports, key=lambda report: (report[0], report[1]))
    return latest[2:]


def find_pdf_page(reader, phrase, description):
    for page in reader.pages:
        page_text = page.extract_text() or ""
        normalized = re.sub(r"\s+", " ", page_text).casefold()
        if phrase.casefold() in normalized:
            return page_text
    raise ValueError("TRAI PDF is missing " + description + ".")


def latest_table_counts(page_text, table_name, expected_columns):
    expected_values = expected_columns * 2
    matching_rows = []
    for line in page_text.splitlines():
        if not re.search(r"\btotal\b", line, flags=re.IGNORECASE):
            continue
        tokens = re.findall(r"\d[\d,.]*", line)
        if len(tokens) == expected_values:
            matching_rows.append(tokens)

    if not matching_rows:
        raise ValueError(
            f"Could not read the latest-month totals row for {table_name}; "
            f"expected {expected_values} values."
        )

    tokens = matching_rows[-1]
    counts = [
        int(re.sub(r"\D", "", token))
        for token in tokens[1::2]
    ]
    if len(counts) != expected_columns:
        raise ValueError("Could not read the latest-month totals for " + table_name)
    return counts


def format_millions(value):
    millions = (Decimal(value) / Decimal(1_000_000)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return str(millions)


def format_percentage(value, total):
    percentage = (
        Decimal(value) * Decimal(100) / Decimal(total)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return str(percentage)


def parse_report_pdf(pdf_content, listed_data_month):
    reader = PdfReader(BytesIO(pdf_content), strict=False)
    summary = find_pdf_page(
        reader,
        "Total Telephone Subscribers (Million)",
        "the monthly subscriber summary",
    )
    normalized_summary = re.sub(r"\s+", " ", summary)
    as_on_match = re.search(
        r"\(As on\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(20\d{2})\)",
        normalized_summary,
        flags=re.IGNORECASE,
    )
    if not as_on_match:
        raise ValueError("Could not read the data month from the TRAI PDF.")
    pdf_data_month = datetime.strptime(
        " ".join(as_on_match.groups()[1:]), "%B %Y"
    ).strftime("%B %Y")
    if pdf_data_month != listed_data_month:
        raise ValueError(
            "The TRAI listing month does not match the month in its PDF."
        )

    subscriber_row = re.search(
        r"Total Telephone Subscribers\s*\(Million\)\s+"
        r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+"
        r"([\d.]+)\s+([\d.]+)\s+([\d.]+)",
        normalized_summary,
        flags=re.IGNORECASE,
    )
    if not subscriber_row:
        raise ValueError("TRAI PDF is missing the telephone subscriber totals.")
    summary_millions = [Decimal(value) for value in subscriber_row.groups()]

    mobile_page = find_pdf_page(
        reader, "State/ UT-wise Mobile Subscriber Base", "the mobile totals table"
    )
    m2m_page = find_pdf_page(
        reader, "State/ UT-wise M2M Subscriber Base", "the M2M totals table"
    )
    fwa_page = find_pdf_page(
        reader, "State/ UT-wise FWA telephone subscriber Base", "the FWA totals table"
    )
    wireline_page = find_pdf_page(
        reader,
        "State/ UT-wise Wireline Telephone Subscriber Base",
        "the wireline totals table",
    )

    mobile_counts = latest_table_counts(mobile_page, "mobile subscribers", 6)
    m2m_counts = latest_table_counts(m2m_page, "M2M subscribers", 5)
    fwa_counts = latest_table_counts(fwa_page, "FWA subscribers", 5)
    wireline_counts = latest_table_counts(
        wireline_page, "wireline subscribers", 11
    )

    mobile = dict(zip(MOBILE_OPERATORS, mobile_counts[:-1]))
    m2m = dict(zip(M2M_OPERATORS, m2m_counts[:-1]))
    fwa = {
        "Bharti Airtel": fwa_counts[0],
        "Reliance Jio": fwa_counts[1] + fwa_counts[3],
    }
    wireline = dict(zip(WIRELINE_OPERATORS, wireline_counts[:-1]))
    if sum(fwa.values()) != fwa_counts[-1]:
        raise ValueError("FWA operator counts do not match the TRAI total.")

    for table_name, counts in (
        ("mobile", mobile_counts),
        ("M2M", m2m_counts),
        ("wireline", wireline_counts),
    ):
        if sum(counts[:-1]) != counts[-1]:
            raise ValueError(
                f"The {table_name} operator counts do not match the TRAI total."
            )

    operators = set(mobile) | set(m2m) | set(fwa) | set(wireline)
    if operators != PRIVATE_OPERATORS | PSU_OPERATORS:
        raise ValueError(
            "The TRAI operator tables contain an unclassified or missing operator."
        )
    combined = {
        operator: (
            mobile.get(operator, 0)
            + m2m.get(operator, 0)
            + fwa.get(operator, 0)
            + wireline.get(operator, 0)
        )
        for operator in operators
    }
    mobile_total = mobile_counts[-1]
    m2m_total = m2m_counts[-1]
    fwa_total = fwa_counts[-1]
    wireline_total = wireline_counts[-1]
    wireless_total = mobile_total + m2m_total + fwa_total
    total_subscribers = wireless_total + wireline_total
    appendix_millions = [
        mobile_total,
        m2m_total,
        fwa_total,
        wireless_total,
        wireline_total,
        total_subscribers,
    ]
    if [
        Decimal(format_millions(value))
        for value in appendix_millions
    ] != summary_millions:
        raise ValueError(
            "The appendix operator totals do not match the PDF summary."
        )

    tele_density_match = re.search(
        r"After excluding M2M subscriber base,\s*"
        r"the wireless tele-density is\s*([\d.]+)\s*%",
        normalized_summary,
        flags=re.IGNORECASE,
    )
    overall_density_match = re.search(
        r"Overall Tele-density[^ ]*\s+"
        r"([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+"
        r"([\d.]+)%[^ ]*\s+([\d.]+)%\s+([\d.]+)%",
        normalized_summary,
        flags=re.IGNORECASE,
    )
    if not tele_density_match or not overall_density_match:
        raise ValueError("TRAI PDF is missing the tele-density values.")
    combined_tele_density = (
        Decimal(tele_density_match.group(1))
        + Decimal(overall_density_match.group(5))
    )
    private_total = sum(combined[operator] for operator in PRIVATE_OPERATORS)
    psu_total = sum(combined[operator] for operator in PSU_OPERATORS)
    if private_total + psu_total != total_subscribers:
        raise ValueError(
            "Private and PSU operator counts do not match total subscribers."
        )

    return {
        "data_month": pdf_data_month,
        "total_subscribers": format_millions(total_subscribers),
        "private_share": format_percentage(private_total, total_subscribers),
        "psu_share": format_percentage(psu_total, total_subscribers),
        "tele_density": f"{combined_tele_density:.2f}",
        "total_wireless": format_millions(mobile_total + fwa_total),
    }


def read_saved_data_month(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    existing_headers = worksheet.row_values(1)[:len(HEADERS)]
    if not any(value.strip() for value in existing_headers):
        existing_headers = []
    saved_values = worksheet.row_values(2)[:len(HEADERS)]
    if not any(value.strip() for value in saved_values):
        saved_values = []
    if not existing_headers:
        if saved_values:
            raise ValueError(
                f'The "{TAB_NAME}" tab has data but no header row.'
            )
        return None
    if existing_headers != HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected column headers.'
        )
    if not saved_values:
        return None

    saved_month = saved_values[0].strip()
    try:
        datetime.strptime(saved_month, "%B %Y")
    except ValueError as error:
        raise ValueError(
            f'The saved data month in the "{TAB_NAME}" tab is invalid.'
        ) from error
    return saved_month


def fetch_latest_stats(saved_data_month=None):
    page_response = requests.get(
        REPORTS_URL, headers=REQUEST_HEADERS, timeout=30
    )
    page_response.raise_for_status()
    title, pdf_url, data_month, release_date_text = latest_monthly_report(
        page_response.text
    )
    if saved_data_month and datetime.strptime(
        data_month, "%B %Y"
    ) <= datetime.strptime(saved_data_month, "%B %Y"):
        print(
            f"No newer TRAI report found; keeping saved values for "
            f"{saved_data_month}."
        )
        return None

    pdf_response = requests.get(pdf_url, headers=REQUEST_HEADERS, timeout=60)
    pdf_response.raise_for_status()
    stats = parse_report_pdf(pdf_response.content, data_month)
    stats.update(
        {
            "release_date": release_date_text,
            "report_title": title,
            "source_url": pdf_url,
            "updated_at": (
                datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
            ).strftime("%d/%m/%Y %H:%M:%S"),
        }
    )
    return stats


def write_stats_to_sheet(stats, spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=TAB_NAME, rows=2, cols=len(HEADERS)
        )

    existing_headers = worksheet.row_values(1)[:len(HEADERS)]
    if not any(value.strip() for value in existing_headers):
        existing_headers = []
    if existing_headers and existing_headers != HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected column headers.'
        )
    saved_values = worksheet.row_values(2)[:len(HEADERS)]
    if not any(value.strip() for value in saved_values):
        saved_values = []
    if not existing_headers and saved_values:
        raise ValueError(
            f'The "{TAB_NAME}" tab has data but no header row.'
        )

    if existing_headers and saved_values:
        saved_month = saved_values[0].strip()
        try:
            saved_period = datetime.strptime(saved_month, "%B %Y")
            new_period = datetime.strptime(stats["data_month"], "%B %Y")
        except ValueError as error:
            raise ValueError(
                f'The saved data month in the "{TAB_NAME}" tab is invalid.'
            ) from error
        if saved_period >= new_period:
            print(
                f"No newer TRAI report found; keeping saved values for "
                f"{saved_month}."
            )
            return

    values = [
        stats["data_month"],
        stats["total_subscribers"],
        stats["private_share"],
        stats["psu_share"],
        stats["tele_density"],
        stats["total_wireless"],
        stats["release_date"],
        stats["report_title"],
        stats["source_url"],
        stats["updated_at"],
    ]
    updates = []
    if not existing_headers:
        updates.append(
            {"range": f"A1:J1", "values": [HEADERS]}
        )
    updates.append({"range": "A2:J2", "values": [values]})
    worksheet.batch_update(updates, value_input_option="RAW")
    print(
        "Updated TRAI subscriber stats for "
        + stats["data_month"]
        + "."
    )


def log_source_error(error, spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(LOG_TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=LOG_TAB_NAME, rows=100, cols=ERROR_LOG_COLUMN
        )

    if worksheet.col_count < ERROR_LOG_COLUMN:
        worksheet.add_cols(ERROR_LOG_COLUMN - worksheet.col_count)
    log_values = worksheet.col_values(ERROR_LOG_COLUMN)
    if log_values and log_values[0] != ERROR_LOG_HEADER:
        raise ValueError(
            'The "Log" tab column S is in use; expected header: '
            + ERROR_LOG_HEADER
        )
    if not log_values:
        worksheet.update_cell(1, ERROR_LOG_COLUMN, ERROR_LOG_HEADER)
        log_values = [ERROR_LOG_HEADER]

    timestamp = (
        datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    ).strftime("%d/%m/%Y %H:%M:%S")
    row_number = max(2, len(log_values) + 1)
    worksheet.update_cell(
        row_number,
        ERROR_LOG_COLUMN,
        f"{timestamp} IST - TRAI monthly subscription source: {error}",
    )
    print(f"Logged TRAI subscriber statistics source error in Log!S{row_number}.")


def main():
    spreadsheet_id = os.environ.get("GOOGLE_SHEET_ID")
    if not spreadsheet_id:
        raise ValueError("Set the GOOGLE_SHEET_ID environment variable.")
    try:
        saved_data_month = read_saved_data_month(spreadsheet_id)
        stats = fetch_latest_stats(saved_data_month)
        if stats is not None:
            write_stats_to_sheet(stats, spreadsheet_id)
    except Exception as error:
        try:
            log_source_error(error, spreadsheet_id)
        except Exception as log_error:
            raise RuntimeError(
                "TRAI monthly subscription source failed and its error could "
                f"not be written to the Log tab: {log_error}"
            ) from log_error
        print(
            "::warning::TRAI monthly subscription statistics failed; "
            "previous Stats values were kept. See Log tab column S."
        )
        print(
            "TRAI statistics collection skipped; the saved Stats values "
            "were not changed."
        )


if __name__ == "__main__":
    main()
