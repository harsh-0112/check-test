"""Refresh the latest TRAI telecom subscriber snapshot in Google Sheets."""

import calendar
import os
import re
from datetime import date, datetime, timedelta, timezone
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
PERFORMANCE_INDICATOR_REPORTS_URL = (
    "https://www.trai.gov.in/release-publication/reports/"
    "performance-indicators-reports"
)
TAB_NAME = "Stats"
LOG_TAB_NAME = "Log"
ERROR_LOG_COLUMN = 19
ERROR_LOG_HEADER = "TRAI subscriber statistics errors (Asia/Kolkata)"
FWA_COLUMN = 11
FWA_HEADERS = [
    "FWA quarter end",
    "Wireless (FWA) Subscribers (million)",
    "FWA PDF link",
]
WIRELESS_PUBLISHED_COLUMN = 14
WIRELESS_PUBLISHED_HEADER = (
    "Total Wireless (Mobile + FWA) Subscribers (million)"
)
LEGACY_WIRELESS_HEADER = (
    "Total Wireless (Mobile + FWA) subscribers excluding M2M (million)"
)
WIRELESS_DATA_USAGE_COLUMN = 15
WIRELESS_DATA_USAGE_HEADERS = [
    "Wireless data usage quarter end",
    "Average wireless data usage per wireless data subscriber per month (GB)",
    "Average revenue realization per GB of wireless data during the quarter (INR)",
    "Wireless data usage PDF link",
]
HEADERS = [
    "Data month",
    "Total subscribers (million)",  
    "Private operators (%)",
    "PSU operators (%)",
    "Overall tele-density (%)",
    "Total wireless (Mobile + FWA + M2M) subscribers (million)",
    "Report release date",
    "Report title",
    "Source URL",
    "Updated at (IST)",
]
LEGACY_TELE_DENSITY_HEADER = (
    "Tele-density excluding M2M cellular mobile (%)"
)
LEGACY_HEADERS = list(HEADERS)
LEGACY_HEADERS[4] = LEGACY_TELE_DENSITY_HEADER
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


def latest_quarterly_performance_report(html):
    parser = ReportPageParser()
    parser.feed(html)
    month_names = (
        "January|February|March|April|May|June|July|August|September|"
        "October|November|December"
    )
    period_pattern = re.compile(
        rf"\b({month_names})\s*[–—-]\s*({month_names}),?\s+(20\d{{2}})\b",
        flags=re.IGNORECASE,
    )
    reports = []
    for item in parser.items:
        title = " ".join(" ".join(item["text"]).split())
        if not re.search(r"Performance\s+Indicators", title, flags=re.IGNORECASE):
            continue
        if re.search(r"\bYearly\b", title, flags=re.IGNORECASE):
            continue
        period_match = period_pattern.search(title)
        pdf_links = [
            urljoin(PERFORMANCE_INDICATOR_REPORTS_URL, link["href"])
            for link in item["links"]
            if ".pdf" in link["href"].lower()
        ]
        if not period_match or not pdf_links:
            continue

        start_month, end_month, year = period_match.groups()
        period_end_month = datetime.strptime(end_month, "%B").month
        period_end_year = int(year)
        quarter_end = date(
            period_end_year,
            period_end_month,
            calendar.monthrange(period_end_year, period_end_month)[1],
        )
        reports.append((quarter_end, title, pdf_links[0]))

    if not reports:
        raise ValueError(
            "No quarterly TRAI Performance Indicators PDF was found."
        )
    return max(reports, key=lambda report: report[0])


def parse_performance_indicator_fwa_pdf(pdf_content, listed_quarter_end):
    reader = PdfReader(BytesIO(pdf_content), strict=False)
    matches = []
    for page_number, page in enumerate(reader.pages, start=1):
        page_text = page.extract_text() or ""
        normalized = re.sub(r"\s+", " ", page_text)
        fwa_match = re.search(
            r"Wireless\s*\(FWA\)\s*Subscribers\s+([\d,]+(?:\.\d+)?)\s+million",
            normalized,
            flags=re.IGNORECASE,
        )
        if not fwa_match:
            continue

        quarter_match = re.search(
            r"Quarter\s+ending\s+(\d{1,2})(?:st|nd|rd|th)?\s+"
            r"([A-Za-z]+)\s+(20\d{2})",
            normalized,
            flags=re.IGNORECASE,
        )
        if not quarter_match:
            raise ValueError(
                "The TRAI FWA snapshot page is missing its quarter-end date."
            )
        quarter_end = datetime.strptime(
            " ".join(quarter_match.groups()), "%d %B %Y"
        ).date()
        value = Decimal(fwa_match.group(1).replace(",", "")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        matches.append((page_number, quarter_end, str(value)))

    if len(matches) != 1:
        raise ValueError(
            "Expected one 'Wireless (FWA) Subscribers' total in the TRAI PDF; "
            f"found {len(matches)}."
        )
    page_number, quarter_end, subscribers = matches[0]
    if quarter_end != listed_quarter_end:
        raise ValueError(
            "The quarter end in the TRAI listing does not match the PDF."
        )
    return {
        "quarter_end": quarter_end,
        "subscribers": subscribers,
        "pdf_page": page_number,
    }


def parse_wireless_data_usage_pdf(pdf_content):
    reader = PdfReader(BytesIO(pdf_content), strict=False)
    usage_pattern = re.compile(
        r"Average\s+Wireless\s+Data\s+Usage\s+per\s+wireless\s+data\s+"
        r"subscriber\s+per\s+month\s+([\d,]+(?:\.\d+)?)\s*GB",
        flags=re.IGNORECASE,
    )
    revenue_pattern = re.compile(
        r"Average\s+revenue\s+realization\s+per\s+GB\s+for\s+wireless\s+"
        r"data\s+usage\s+during\s+the\s+quarter\s*(?:\u20b9\s*)?"
        r"([\d,]+(?:\.\d+)?)",
        flags=re.IGNORECASE,
    )
    matches = []
    for page_number, page in enumerate(reader.pages, start=1):
        normalized = re.sub(r"\s+", " ", page.extract_text() or "")
        usage_match = usage_pattern.search(normalized)
        revenue_match = revenue_pattern.search(normalized)
        if not usage_match and not revenue_match:
            continue
        if not usage_match or not revenue_match:
            raise ValueError(
                "The TRAI wireless data usage snapshot is incomplete."
            )
        matches.append(
            (
                page_number,
                usage_match.group(1).replace(",", ""),
                revenue_match.group(1).replace(",", ""),
            )
        )

    if len(matches) != 1:
        raise ValueError(
            "Expected one complete TRAI wireless data usage snapshot; "
            f"found {len(matches)}."
        )
    page_number, usage, revenue = matches[0]
    return {
        "average_wireless_data_usage": str(
            Decimal(usage).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
        "average_revenue_realization_per_gb": str(
            Decimal(revenue).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
        "data_usage_page": page_number,
    }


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

    overall_density_match = re.search(
        r"Overall Tele-density[^ ]*\s+"
        r"([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+"
        r"([\d.]+)%[^ ]*\s+([\d.]+)%\s+([\d.]+)%",
        normalized_summary,
        flags=re.IGNORECASE,
    )
    if not overall_density_match:
        raise ValueError("TRAI PDF is missing the overall tele-density value.")
    overall_tele_density = Decimal(overall_density_match.group(6))
    private_total = sum(combined[operator] for operator in PRIVATE_OPERATORS)
    psu_total = sum(combined[operator] for operator in PSU_OPERATORS)
    if private_total + psu_total != total_subscribers:
        raise ValueError(
            "Private and PSU operator counts do not match total subscribers."
        )

    return {
        "data_month": pdf_data_month,
        "total_subscribers": str(
            summary_millions[5].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
        "private_share": format_percentage(private_total, total_subscribers),
        "psu_share": format_percentage(psu_total, total_subscribers),
        "tele_density": f"{overall_tele_density:.2f}",
        "total_wireless": format_millions(wireless_total),
        "total_wireless_published": str(
            summary_millions[3].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
    }


def read_saved_wireless_published(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    headers = worksheet.row_values(1)
    values = worksheet.row_values(2)
    header = (
        headers[WIRELESS_PUBLISHED_COLUMN - 1]
        if len(headers) >= WIRELESS_PUBLISHED_COLUMN
        else ""
    )
    value = (
        values[WIRELESS_PUBLISHED_COLUMN - 1]
        if len(values) >= WIRELESS_PUBLISHED_COLUMN
        else ""
    )
    if header and header not in (WIRELESS_PUBLISHED_HEADER, LEGACY_WIRELESS_HEADER):
        raise ValueError(
            f'The "{TAB_NAME}" tab has an unexpected wireless subscriber header.'
        )
    if not header and value:
        raise ValueError(
            f'The "{TAB_NAME}" tab has wireless subscriber data without a header.'
        )
    if header != WIRELESS_PUBLISHED_HEADER:
        return None
    return str(value).strip() if value else None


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
    if existing_headers != HEADERS and existing_headers != LEGACY_HEADERS:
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


def read_saved_tele_density(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    headers = worksheet.row_values(1)
    values = worksheet.row_values(2)
    header = headers[4] if len(headers) >= 5 else ""
    value = values[4] if len(values) >= 5 else ""
    if header and header not in (HEADERS[4], LEGACY_TELE_DENSITY_HEADER):
        raise ValueError(
            f'The "{TAB_NAME}" tab has an unexpected tele-density header.'
        )
    if not header and value:
        raise ValueError(
            f'The "{TAB_NAME}" tab has tele-density data without a header.'
        )
    if header != HEADERS[4]:
        return None
    return str(value).strip() if value else None


def read_saved_source_url(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    headers = worksheet.row_values(1)
    values = worksheet.row_values(2)
    header = headers[8] if len(headers) >= 9 else ""
    value = values[8] if len(values) >= 9 else ""
    if header and header != HEADERS[8]:
        raise ValueError(
            f'The "{TAB_NAME}" tab has an unexpected source URL header.'
        )
    if not header and value:
        raise ValueError(
            f'The "{TAB_NAME}" tab has a source URL without a header.'
        )
    return str(value).strip() if header == HEADERS[8] and value else None


def fetch_latest_stats(
    saved_data_month=None,
    saved_source_url=None,
    wireless_published_missing=False,
    tele_density_missing=False,
):
    page_response = requests.get(
        REPORTS_URL, headers=REQUEST_HEADERS, timeout=30
    )
    page_response.raise_for_status()
    title, pdf_url, data_month, release_date_text = latest_monthly_report(
        page_response.text
    )
    if saved_data_month:
        saved_period = datetime.strptime(saved_data_month, "%B %Y")
        report_period = datetime.strptime(data_month, "%B %Y")
        if report_period < saved_period:
            print(
                f"No newer TRAI report found; keeping saved values for "
                f"{saved_data_month}."
            )
            return None
        if report_period == saved_period:
            link_unchanged = bool(saved_source_url) and pdf_url == saved_source_url
            if (
                link_unchanged
                and not wireless_published_missing
                and not tele_density_missing
            ):
                print(
                    f"No newer TRAI report found; keeping saved values for "
                    f"{saved_data_month}."
                )
                return None
            if not link_unchanged:
                print(
                    "TRAI monthly report PDF link changed or was missing for "
                    f"{data_month}; reading the PDF from the page link."
                )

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


def read_saved_fwa_quarter(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    headers = worksheet.row_values(1)
    values = worksheet.row_values(2)
    fwa_headers = headers[FWA_COLUMN - 1:FWA_COLUMN - 1 + len(FWA_HEADERS)]
    fwa_values = values[FWA_COLUMN - 1:FWA_COLUMN - 1 + len(FWA_HEADERS)]
    if not any(value.strip() for value in fwa_headers):
        if any(value.strip() for value in fwa_values):
            raise ValueError(
                f'The "{TAB_NAME}" tab has FWA values but no FWA header row.'
            )
        return None
    if fwa_headers != FWA_HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected FWA column headers.'
        )
    if not any(value.strip() for value in fwa_values):
        return None
    if len(fwa_values) < len(FWA_HEADERS) or not all(
        value.strip() for value in fwa_values
    ):
        raise ValueError(
            f'The latest FWA statistics row in "{TAB_NAME}" is incomplete.'
        )
    try:
        return datetime.strptime(fwa_values[0], "%d %B %Y").date()
    except ValueError as error:
        raise ValueError(
            f'The saved FWA quarter end in "{TAB_NAME}" is invalid.'
        ) from error


def read_saved_wireless_data_usage_quarter(spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        return None

    headers = worksheet.row_values(1)
    values = worksheet.row_values(2)
    usage_headers = headers[
        WIRELESS_DATA_USAGE_COLUMN - 1:
        WIRELESS_DATA_USAGE_COLUMN - 1 + len(WIRELESS_DATA_USAGE_HEADERS)
    ]
    usage_values = values[
        WIRELESS_DATA_USAGE_COLUMN - 1:
        WIRELESS_DATA_USAGE_COLUMN - 1 + len(WIRELESS_DATA_USAGE_HEADERS)
    ]
    if not any(value.strip() for value in usage_headers):
        if any(value.strip() for value in usage_values):
            raise ValueError(
                f'The "{TAB_NAME}" tab has wireless data usage values '
                "but no header row."
            )
        return None
    if usage_headers != WIRELESS_DATA_USAGE_HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected wireless data usage headers.'
        )
    if not any(value.strip() for value in usage_values):
        return None
    if len(usage_values) < len(WIRELESS_DATA_USAGE_HEADERS) or not all(
        value.strip() for value in usage_values
    ):
        raise ValueError(
            f'The latest wireless data usage row in "{TAB_NAME}" is incomplete.'
        )
    try:
        return datetime.strptime(usage_values[0], "%d %B %Y").date()
    except ValueError as error:
        raise ValueError(
            f'The saved wireless data usage quarter in "{TAB_NAME}" is invalid.'
        ) from error


def fetch_latest_fwa_stats(
    saved_quarter_end=None,
    saved_usage_quarter_end=None,
):
    page_response = requests.get(
        PERFORMANCE_INDICATOR_REPORTS_URL,
        headers=REQUEST_HEADERS,
        timeout=30,
    )
    page_response.raise_for_status()
    quarter_end, title, pdf_url = latest_quarterly_performance_report(
        page_response.text
    )
    if (
        saved_quarter_end
        and saved_usage_quarter_end
        and quarter_end <= saved_quarter_end
        and quarter_end <= saved_usage_quarter_end
    ):
        print(
            "No newer TRAI Performance Indicators quarter found; keeping "
            f"the saved values for {quarter_end:%d %B %Y}."
        )
        return None

    pdf_response = requests.get(pdf_url, headers=REQUEST_HEADERS, timeout=60)
    pdf_response.raise_for_status()
    stats = parse_performance_indicator_fwa_pdf(
        pdf_response.content, quarter_end
    )
    if not saved_usage_quarter_end or quarter_end > saved_usage_quarter_end:
        try:
            stats.update(parse_wireless_data_usage_pdf(pdf_response.content))
        except Exception as error:
            stats["wireless_data_usage_error"] = str(error)
    stats.update(
        {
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
            title=TAB_NAME,
            rows=2,
            cols=WIRELESS_PUBLISHED_COLUMN,
        )

    required_columns = WIRELESS_PUBLISHED_COLUMN
    if worksheet.col_count < required_columns:
        worksheet.add_cols(required_columns - worksheet.col_count)

    all_headers = worksheet.row_values(1)
    existing_headers = all_headers[:len(HEADERS)]
    wireless_header = (
        all_headers[WIRELESS_PUBLISHED_COLUMN - 1]
        if len(all_headers) >= WIRELESS_PUBLISHED_COLUMN
        else ""
    )
    if not any(value.strip() for value in existing_headers):
        existing_headers = []
    if (
        existing_headers
        and existing_headers != HEADERS
        and existing_headers != LEGACY_HEADERS
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected column headers.'
        )
    tele_density_header = (
        all_headers[4] if len(all_headers) >= 5 else ""
    )
    if tele_density_header and tele_density_header not in (
        HEADERS[4],
        LEGACY_TELE_DENSITY_HEADER,
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has an unexpected tele-density header.'
        )
    saved_row = worksheet.row_values(2)
    saved_values = saved_row[:len(HEADERS)]
    saved_tele_density = (
        saved_row[4]
        if len(saved_row) >= 5 and tele_density_header == HEADERS[4]
        else ""
    )
    saved_wireless = (
        saved_row[WIRELESS_PUBLISHED_COLUMN - 1]
        if len(saved_row) >= WIRELESS_PUBLISHED_COLUMN
        and wireless_header == WIRELESS_PUBLISHED_HEADER
        else ""
    )
    if wireless_header and wireless_header not in (
        WIRELESS_PUBLISHED_HEADER,
        LEGACY_WIRELESS_HEADER,
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has an unexpected wireless subscriber header.'
        )
    if not wireless_header and saved_wireless:
        raise ValueError(
            f'The "{TAB_NAME}" tab has wireless subscriber data without a header.'
        )
    if not any(value.strip() for value in saved_values):
        saved_values = []
    if not existing_headers and saved_values:
        raise ValueError(
            f'The "{TAB_NAME}" tab has data but no header row.'
        )
    saved_source_url = saved_row[8] if len(saved_row) >= 9 else ""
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
            link_changed = (
                saved_period == new_period
                and saved_source_url != stats["source_url"]
            )
            need_update = saved_period == new_period and (
                link_changed
                or tele_density_header != HEADERS[4]
                or not saved_tele_density
                or wireless_header != WIRELESS_PUBLISHED_HEADER
                or not saved_wireless
            )
            if need_update:
                updates = []
                if tele_density_header != HEADERS[4]:
                    updates.append(
                        {
                            "range": "E1",
                            "values": [[HEADERS[4]]],
                        }
                    )
                if wireless_header != WIRELESS_PUBLISHED_HEADER:
                    updates.append(
                        {
                            "range": "N1",
                            "values": [[WIRELESS_PUBLISHED_HEADER]],
                        }
                    )
                updates.append({"range": "A2:J2", "values": [values]})
                updates.append(
                    {
                        "range": "N2",
                        "values": [[stats["total_wireless_published"]]],
                    }
                )
                worksheet.batch_update(updates, value_input_option="RAW")
                print(
                    ("Updated TRAI monthly report link and numbers for "
                     if link_changed else
                     "Saved published TRAI monthly statistics for ")
                    + stats["data_month"]
                    + "."
                )
                return
            print(
                f"No newer TRAI report found; keeping saved values for "
                f"{saved_month}."
            )
            return

    updates = []
    if not existing_headers:
        updates.append(
            {"range": f"A1:J1", "values": [HEADERS]}
        )
    elif tele_density_header != HEADERS[4]:
        updates.append(
            {
                "range": "E1",
                "values": [[HEADERS[4]]],
            }
        )
    if wireless_header != WIRELESS_PUBLISHED_HEADER:
        updates.append(
            {
                "range": "N1",
                "values": [[WIRELESS_PUBLISHED_HEADER]],
            }
        )
    updates.append({"range": "A2:J2", "values": [values]})
    updates.append(
        {
            "range": "N2",
            "values": [[stats["total_wireless_published"]]],
        }
    )
    worksheet.batch_update(updates, value_input_option="RAW")
    print(
        "Updated TRAI subscriber stats for "
        + stats["data_month"]
        + "."
    )


def write_fwa_stats_to_sheet(stats, spreadsheet_id):
    import gspread

    credentials_path = Path(__file__).resolve().parent / "service_account.json"
    client = create_gspread_client(gspread, credentials_path, SCOPES)
    spreadsheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=TAB_NAME,
            rows=2,
            cols=(
                WIRELESS_DATA_USAGE_COLUMN
                + len(WIRELESS_DATA_USAGE_HEADERS)
                - 1
            ),
        )

    required_columns = (
        WIRELESS_DATA_USAGE_COLUMN + len(WIRELESS_DATA_USAGE_HEADERS) - 1
    )
    if worksheet.col_count < required_columns:
        worksheet.add_cols(required_columns - worksheet.col_count)

    all_headers = worksheet.row_values(1)
    monthly_headers = all_headers[:len(HEADERS)]
    if (
        any(value.strip() for value in monthly_headers)
        and monthly_headers != HEADERS
        and monthly_headers != LEGACY_HEADERS
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected subscriber-statistics headers.'
        )
    saved_monthly_values = worksheet.row_values(2)[:len(HEADERS)]
    if not any(value.strip() for value in monthly_headers) and any(
        value.strip() for value in saved_monthly_values
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has subscriber values but no header row.'
        )

    saved_row = worksheet.row_values(2)
    fwa_headers = all_headers[FWA_COLUMN - 1:FWA_COLUMN - 1 + len(FWA_HEADERS)]
    saved_values = saved_row[FWA_COLUMN - 1:FWA_COLUMN - 1 + len(FWA_HEADERS)]
    if any(value.strip() for value in fwa_headers) and fwa_headers != FWA_HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected FWA column headers.'
        )
    if not any(value.strip() for value in fwa_headers) and any(
        value.strip() for value in saved_values
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has FWA values but no FWA header row.'
        )
    saved_fwa_quarter_end = None
    if saved_values and any(value.strip() for value in saved_values):
        if len(saved_values) < len(FWA_HEADERS) or not all(
            value.strip() for value in saved_values
        ):
            raise ValueError(
                f'The latest FWA statistics row in "{TAB_NAME}" is incomplete.'
            )
        try:
            saved_fwa_quarter_end = datetime.strptime(
                saved_values[0], "%d %B %Y"
            ).date()
        except ValueError as error:
            raise ValueError(
                f'The saved FWA quarter end in "{TAB_NAME}" is invalid.'
            ) from error

    usage_headers = all_headers[
        WIRELESS_DATA_USAGE_COLUMN - 1:required_columns
    ]
    saved_usage_values = saved_row[
        WIRELESS_DATA_USAGE_COLUMN - 1:required_columns
    ]
    if (
        any(value.strip() for value in usage_headers)
        and usage_headers != WIRELESS_DATA_USAGE_HEADERS
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has unexpected wireless data usage headers.'
        )
    if not any(value.strip() for value in usage_headers) and any(
        value.strip() for value in saved_usage_values
    ):
        raise ValueError(
            f'The "{TAB_NAME}" tab has wireless data usage values '
            "but no header row."
        )
    saved_usage_quarter_end = None
    if saved_usage_values and any(value.strip() for value in saved_usage_values):
        if len(saved_usage_values) < len(WIRELESS_DATA_USAGE_HEADERS) or not all(
            value.strip() for value in saved_usage_values
        ):
            raise ValueError(
                f'The latest wireless data usage row in "{TAB_NAME}" is incomplete.'
            )
        try:
            saved_usage_quarter_end = datetime.strptime(
                saved_usage_values[0], "%d %B %Y"
            ).date()
        except ValueError as error:
            raise ValueError(
                f'The saved wireless data usage quarter in "{TAB_NAME}" is invalid.'
            ) from error

    updates = []
    if not any(value.strip() for value in monthly_headers):
        updates.append({"range": "A1:J1", "values": [HEADERS]})
    if not any(value.strip() for value in fwa_headers):
        updates.append({"range": "K1:M1", "values": [FWA_HEADERS]})
    if (
        saved_fwa_quarter_end is None
        or saved_fwa_quarter_end < stats["quarter_end"]
    ):
        updates.append(
            {
                "range": "K2:M2",
                "values": [[
                    stats["quarter_end"].strftime("%d %B %Y"),
                    stats["subscribers"],
                    stats["source_url"],
                ]],
            }
        )
    if "average_wireless_data_usage" in stats:
        if not any(value.strip() for value in usage_headers):
            updates.append(
                {
                    "range": "O1:R1",
                    "values": [WIRELESS_DATA_USAGE_HEADERS],
                }
            )
        if (
            saved_usage_quarter_end is None
            or saved_usage_quarter_end < stats["quarter_end"]
        ):
            updates.append(
                {
                    "range": "O2:R2",
                    "values": [[
                        stats["quarter_end"].strftime("%d %B %Y"),
                        stats["average_wireless_data_usage"],
                        stats["average_revenue_realization_per_gb"],
                        stats["source_url"],
                    ]],
                }
            )
    if updates:
        worksheet.batch_update(updates, value_input_option="RAW")
    if saved_fwa_quarter_end is None or saved_fwa_quarter_end < stats["quarter_end"]:
        print(
            "Updated TRAI FWA subscribers for "
            + stats["quarter_end"].strftime("%d %B %Y")
            + "."
        )
    if "average_wireless_data_usage" in stats and (
        saved_usage_quarter_end is None
        or saved_usage_quarter_end < stats["quarter_end"]
    ):
        print(
            "Updated TRAI wireless data usage for "
            + stats["quarter_end"].strftime("%d %B %Y")
            + "."
        )


def log_source_error(error, spreadsheet_id, source_name="TRAI monthly subscription"):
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
        f"{timestamp} IST - {source_name} source: {error}",
    )
    print(f"Logged TRAI subscriber statistics source error in Log!S{row_number}.")


def update_fwa_without_failing_workflow(spreadsheet_id):
    try:
        saved_quarter_end = read_saved_fwa_quarter(spreadsheet_id)
        saved_usage_quarter_end = read_saved_wireless_data_usage_quarter(
            spreadsheet_id
        )
        stats = fetch_latest_fwa_stats(
            saved_quarter_end,
            saved_usage_quarter_end,
        )
        if stats is not None:
            write_fwa_stats_to_sheet(stats, spreadsheet_id)
            if stats.get("wireless_data_usage_error"):
                log_source_error(
                    stats["wireless_data_usage_error"],
                    spreadsheet_id,
                    source_name="TRAI wireless data usage",
                )
    except Exception as error:
        try:
            log_source_error(
                error,
                spreadsheet_id,
                source_name="TRAI quarterly FWA subscriber",
            )
        except Exception as log_error:
            print(
                "::warning::TRAI quarterly FWA reading failed and could not "
                f"be logged to the Sheet: {log_error}"
            )
        print(
            "::warning::TRAI quarterly FWA reading failed; the saved FWA "
            "value was kept. See Log tab column S."
        )


def main():
    spreadsheet_id = os.environ.get("GOOGLE_SHEET_ID")
    if not spreadsheet_id:
        raise ValueError("Set the GOOGLE_SHEET_ID environment variable.")
    try:
        saved_data_month = read_saved_data_month(spreadsheet_id)
        saved_wireless_published = read_saved_wireless_published(
            spreadsheet_id
        )
        saved_tele_density = read_saved_tele_density(spreadsheet_id)
        saved_source_url = read_saved_source_url(spreadsheet_id)
        stats = fetch_latest_stats(
            saved_data_month,
            saved_source_url=saved_source_url,
            wireless_published_missing=not saved_wireless_published,
            tele_density_missing=not saved_tele_density,
        )
        if stats is not None:
            write_stats_to_sheet(stats, spreadsheet_id)
    except Exception as error:
        try:
            log_source_error(error, spreadsheet_id)
        except Exception as log_error:
            print(
                "::warning::TRAI monthly subscription error could not be "
                f"written to the Log tab: {log_error}"
            )
        print(
            "::warning::TRAI monthly subscription statistics failed; "
            "previous Stats values were kept. See Log tab column S."
        )
        print(
            "TRAI statistics collection skipped; the saved Stats values "
            "were not changed."
        )
    update_fwa_without_failing_workflow(spreadsheet_id)


if __name__ == "__main__":
    main()
