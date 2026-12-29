"""Append DoT/MeitY items and extracted PDF text to their Google Sheet tabs."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from pathlib import Path


TAB_NAME = "Add items"
HEADERS = ["Date", "Ministry", "Title", "Link"]
LOG_TAB_NAME = "Log"
WORKFLOW_LOG_COLUMN = 18
WORKFLOW_LOG_HEADER = "Successful GitHub Actions run (Asia/Kolkata)"
PDF_TEXT_TAB = "PDF text"
PDF_TEXT_HEADERS = [
    "Link",
    "Page count",
    "First 1500 characters",
    "Consultation deadline",
    "Deadline sentence",
    "Status",
]
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
READONLY_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]


def read_items(csv_path):
    """Read the first four CSV columns as rows for the sheet."""
    items = []
    with csv_path.open("r", newline="", encoding="utf-8-sig") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames is None or reader.fieldnames[:4] != HEADERS:
            raise ValueError(
                "CSV must start with these columns: " + ", ".join(HEADERS)
            )

        for line_number, row in enumerate(reader, start=2):
            values = [str(row.get(header) or "").strip() for header in HEADERS]
            if not all(values):
                raise ValueError(
                    f"CSV line {line_number} has a blank Date, Ministry, "
                    "Title, or Link"
                )
            if not values[3].lower().startswith(("http://", "https://")):
                raise ValueError(
                    f"CSV line {line_number} Link must start with http:// "
                    "or https://"
                )
            items.append(values)
    return items


def read_pdf_text_items(csv_path):
    """Read extracted PDF text rows, omitting failed and linkless results."""
    if not csv_path.is_file():
        return []

    items = []
    with csv_path.open("r", newline="", encoding="utf-8-sig") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames is None or any(
            header not in reader.fieldnames for header in PDF_TEXT_HEADERS
        ):
            raise ValueError(
                "dot_text.csv must contain these columns: "
                + ", ".join(PDF_TEXT_HEADERS)
            )

        for line_number, row in enumerate(reader, start=2):
            values = [str(row.get(header) or "").strip()
                      for header in PDF_TEXT_HEADERS]
            if not values[0]:
                print(
                    f"Skipping dot_text.csv line {line_number}: missing Link")
                continue
            if values[-1].lower().startswith("error:"):
                print(f"Skipping PDF text upload for failed PDF: {values[0]}")
                continue
            items.append(values)
    return items


def get_pdf_text_worksheet(spreadsheet, gspread, create):
    try:
        worksheet = spreadsheet.worksheet(PDF_TEXT_TAB)
    except gspread.exceptions.WorksheetNotFound:
        if not create:
            return None
        worksheet = spreadsheet.add_worksheet(
            title=PDF_TEXT_TAB, rows=1000, cols=len(PDF_TEXT_HEADERS)
        )

    headers = worksheet.row_values(1)[:len(PDF_TEXT_HEADERS)]
    if not headers and create:
        worksheet.append_row(PDF_TEXT_HEADERS, value_input_option="RAW")
        headers = PDF_TEXT_HEADERS
    if headers and headers != PDF_TEXT_HEADERS:
        raise ValueError(
            f'The "{PDF_TEXT_TAB}" tab must have this header row: '
            + ", ".join(PDF_TEXT_HEADERS)
        )
    return worksheet


def create_gspread_client(gspread, credentials_path, scopes):
    credentials_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if credentials_json:
        from google.oauth2.service_account import Credentials

        service_account_info = json.loads(credentials_json)
        credentials = Credentials.from_service_account_info(
            service_account_info, scopes=scopes
        )
        return gspread.authorize(credentials)

    if not credentials_path.is_file():
        raise ValueError(
            "Set GOOGLE_SERVICE_ACCOUNT_JSON or provide service_account.json"
        )
    return gspread.service_account(filename=str(credentials_path), scopes=scopes)


def log_successful_run(spreadsheet):
    """Append the successful workflow time in the Log tab's column R."""
    worksheet = spreadsheet.worksheet(LOG_TAB_NAME)
    if worksheet.col_count < WORKFLOW_LOG_COLUMN:
        worksheet.add_cols(WORKFLOW_LOG_COLUMN - worksheet.col_count)

    log_values = worksheet.col_values(WORKFLOW_LOG_COLUMN)
    if log_values and log_values[0] != WORKFLOW_LOG_HEADER:
        raise ValueError(
            'The "Log" tab cell R1 is in use; expected header: '
            + WORKFLOW_LOG_HEADER
        )
    if not log_values:
        worksheet.update_cell(1, WORKFLOW_LOG_COLUMN, WORKFLOW_LOG_HEADER)
        log_values = [WORKFLOW_LOG_HEADER]

    timestamp = (
        datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    ).strftime("%d/%m/%Y %H:%M:%S")
    row_number = max(2, len(log_values) + 1)
    worksheet.update_cell(row_number, WORKFLOW_LOG_COLUMN, timestamp)
    print(
        f"Logged successful workflow run at {timestamp} IST "
        f"in Log!R{row_number}."
    )


def main():
    parser = argparse.ArgumentParser(
        description="Append DoT/MeitY items and PDF text to the Google Sheet."
    )
    parser.add_argument(
        "--spreadsheet-id",
        default=os.environ.get("GOOGLE_SHEET_ID"),
        help="Google Sheet ID (or set the GOOGLE_SHEET_ID environment variable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print rows that would be appended without changing the sheet",
    )
    parser.add_argument(
        "--dot-only",
        action="store_true",
        help="Upload DoT items only; skip MeitY items and PDF text",
    )
    parser.add_argument(
        "--items-only",
        action="store_true",
        help="Upload DoT and MeitY items; skip extracted PDF text",
    )
    parser.add_argument(
        "--log-success",
        action="store_true",
        help="Append the successful workflow time to the Log tab",
    )
    args = parser.parse_args()
    if not args.spreadsheet_id:
        parser.error(
            "provide --spreadsheet-id or set the GOOGLE_SHEET_ID environment variable"
        )
    if args.log_success and (args.dry_run or args.dot_only or args.items_only):
        parser.error("--log-success cannot be combined with upload options")

    script_dir = Path(__file__).resolve().parent
    credentials_path = script_dir / "service_account.json"
    if not args.log_success:
        csv_path = script_dir / "dot_items.csv"
        meity_csv_path = script_dir / "meity_items.csv"
        trai_csv_path = script_dir / "trai_items.csv"
        pdf_text_path = script_dir / "dot_text.csv"
        items = read_items(csv_path)
        if not args.dot_only and meity_csv_path.is_file():
            items.extend(read_items(meity_csv_path))
        if not args.dot_only and trai_csv_path.is_file():
            items.extend(read_items(trai_csv_path))
        pdf_text_items = (
            [] if args.dot_only or args.items_only
            else read_pdf_text_items(pdf_text_path)
        )

    import gspread

    scopes = READONLY_SCOPES if args.dry_run else SCOPES
    client = create_gspread_client(gspread, credentials_path, scopes)
    spreadsheet = client.open_by_key(args.spreadsheet_id)
    if args.log_success:
        log_successful_run(spreadsheet)
        return

    worksheet = spreadsheet.worksheet(TAB_NAME)

    headers = worksheet.row_values(1)[:len(HEADERS)]
    if headers != HEADERS:
        raise ValueError(
            f'The "{TAB_NAME}" tab must have this header row: '
            + ", ".join(HEADERS)
        )

    pdf_text_sheet = get_pdf_text_worksheet(
        spreadsheet, gspread, create=bool(pdf_text_items) and not args.dry_run
    ) if pdf_text_items else None
    pdf_text_values = (
        pdf_text_sheet.get_all_values()
        if pdf_text_sheet is not None
        else []
    )
    existing_pdf_text = {}
    for row in pdf_text_values[1:]:
        if row and row[0].strip():
            values = (row[:len(PDF_TEXT_HEADERS)]
                      + [""] * max(0, len(PDF_TEXT_HEADERS) - len(row)))
            existing_pdf_text[row[0].strip()] = values

    new_pdf_text_items = []
    for item in pdf_text_items:
        if existing_pdf_text.get(item[0]) != item:
            new_pdf_text_items.append(item)
            existing_pdf_text[item[0]] = item

    existing_links = {
        link.strip() for link in worksheet.col_values(4) if link.strip()
    }
    new_items = []
    for item in items:
        link = item[3]
        if link not in existing_links:
            new_items.append(item)
            existing_links.add(link)

    if args.dry_run:
        print(f"Would append {len(new_items)} row(s) to {TAB_NAME}:")
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerows(new_items)
        print(
            f"Would append {len(new_pdf_text_items)} row(s) to {PDF_TEXT_TAB}:")
        writer.writerows(new_pdf_text_items)
        return

    if new_items:
        worksheet.append_rows(
            new_items,
            value_input_option="RAW",
            insert_data_option="INSERT_ROWS",
        )
    if new_pdf_text_items:
        if pdf_text_sheet is None:
            pdf_text_sheet = get_pdf_text_worksheet(
                spreadsheet, gspread, create=True)
        pdf_text_sheet.append_rows(
            new_pdf_text_items,
            value_input_option="RAW",
            insert_data_option="INSERT_ROWS",
        )
    print(f"Appended {len(new_items)} row(s) to {TAB_NAME}.")
    print(f"Appended {len(new_pdf_text_items)} row(s) to {PDF_TEXT_TAB}.")


if __name__ == "__main__":
    main()
