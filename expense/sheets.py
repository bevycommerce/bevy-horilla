"""
expense/sheets.py

Writes two tabs of the expense Google Sheet:

- "Portal Claims": one row per claim, in the currency it was paid in.
- "Portal Summary": the layout of HR's sample Summary. One row per employee
  with formulas that add up their unpaid claims and convert each currency to
  CAD with live Google Finance rates. The separate payroll Sheet reads each
  employee's CAD total from here by company email.

A claim is found by its Claim ID in column A: its row is updated in place, and
only a claim not there yet gets a new row, so syncing again never duplicates.
Rows are never removed: a paid claim stays as history with Status "Paid".

    Status        meaning for the Sheet's totals
    Approved      to be paid: the only one to count
    Paid          already paid; history
    Withdrawn     its run was cancelled; not to be paid now
    Check email   two employees share this email; not counted until fixed

Horilla writes only columns A to N of the claims tab and A to H of the summary.
Everything goes in one request that Google applies whole or not at all, so a
claim is never half written.

Configuration lives in the server .env, never in the repository:
    PAYROLL_EXPENSE_SHEET_ID      the sheet's ID (or its full link)
    and the Google service account key, one of:
    GOOGLE_SERVICE_ACCOUNT_JSON   the key itself (JSON, one line)
    PAYROLL_SHEET_KEY_FILE        path to the key file
    LEAVE_APPROVER_SHEET_KEY_FILE (already used by leave; reused if set)
The sheet must be shared with the service account's email as Editor.
"""

import json
import logging
import os
import re
from datetime import date
from decimal import Decimal
from urllib.parse import quote

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"
TAB = "Portal Claims"
SUMMARY_TAB = "Portal Summary"
CLAIM_ID_COLUMN = f"'{TAB}'!A:A"
# Where HR's sample Summary has them, so payroll reads the same cells.
SUMMARY_FIRST_ROW = 9
SUMMARY_WIDTH = 8
READY = "Ready"
CHECK_RATE = "CHECK RATE"
TIMEOUT = 20
HEADERS = [
    "Claim ID",
    "Company Email",
    "Employee",
    "Employee ID",
    "Expense Date",
    "Category",
    "Vendor",
    "Work Purpose",
    "Amount",
    "Currency",
    "Status",
    "Payout ID",
    "Approved On",
    "Paid On",
]
STATUS_COLUMN = HEADERS.index("Status")
APPROVED = "Approved"
PAID = "Paid"
WITHDRAWN = "Withdrawn"
CHECK_EMAIL = "Check email"


class SheetSyncError(Exception):
    """The sheet could not be written; the message is safe to show HR."""


def sheet_id():
    """The configured sheet ID (a full link is accepted too), or ""."""
    value = (os.environ.get("PAYROLL_EXPENSE_SHEET_ID") or "").strip()
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
    return match.group(1) if match else value


def _parse_key(read, source):
    """The key as a dict, or None: a broken key must not break the pages."""
    try:
        info = read()
    except (OSError, ValueError):
        info = None
    if not isinstance(info, dict):
        logger.error("The payroll sheet key in %s is not a valid key", source)
        return None
    return info


def _key_info():
    """
    The service account key: inline JSON, or a key file. Without a payroll
    key file, the leave approvers' key file is reused, so one Google service
    account can serve both sheets.
    """
    raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if raw:
        return _parse_key(lambda: json.loads(raw), "GOOGLE_SERVICE_ACCOUNT_JSON")
    path = (
        os.environ.get("PAYROLL_SHEET_KEY_FILE")
        or os.environ.get("LEAVE_APPROVER_SHEET_KEY_FILE")
        or ""
    ).strip()
    if not path or not os.path.isfile(path):
        return None

    def read():
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    return _parse_key(read, path)


def is_configured():
    return bool(sheet_id() and _key_info())


def service_account_email():
    """The address HR must share the sheet with, if a key is set."""
    info = _key_info() or {}
    return info.get("client_email", "")


def sheet_url():
    return (
        f"https://docs.google.com/spreadsheets/d/{sheet_id()}/edit"
        if sheet_id()
        else ""
    )


class SheetClient:
    """The few Sheets API calls the sync needs, over one authorised session."""

    def __init__(self):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        info = _key_info()
        if not info or not sheet_id():
            raise SheetSyncError("The Google Sheet connection is not set up.")
        try:
            credentials = service_account.Credentials.from_service_account_info(
                info, scopes=SCOPES
            )
        except Exception as error:
            raise SheetSyncError(
                "The Google service account key is invalid."
            ) from error
        self.session = AuthorizedSession(credentials)
        self.base = f"{API}/{sheet_id()}"

    def _call(self, method, path, **kwargs):
        try:
            response = self.session.request(
                method, self.base + path, timeout=TIMEOUT, **kwargs
            )
        except Exception as error:
            logger.exception("Google Sheets request failed")
            raise SheetSyncError(
                "Google Sheets could not be reached. Try again."
            ) from error
        if response.status_code in (401, 403):
            raise SheetSyncError(
                "Google refused access. Share the sheet with %s as Editor."
                % (service_account_email() or "the service account")
            )
        if response.status_code == 404:
            raise SheetSyncError(
                "The expense Google Sheet was not found. Check its ID."
            )
        if response.status_code >= 400:
            logger.error(
                "Google Sheets error %s: %s", response.status_code, response.text[:500]
            )
            raise SheetSyncError("Google Sheets returned an error. Try again.")
        return response.json() if response.content else {}

    def tab(self, title):
        """A tab's id and row count, adding the tab if missing."""
        data = self._call(
            "GET", "?fields=sheets.properties(sheetId,title,gridProperties.rowCount)"
        )
        for sheet in data.get("sheets", []):
            if sheet["properties"]["title"] == title:
                return sheet["properties"]
        added = self.update([{"addSheet": {"properties": {"title": title}}}])
        return added["replies"][0]["addSheet"]["properties"]

    def values(self, cell_range):
        """The results shown in ``cell_range``; numbers come as numbers."""
        data = self._call(
            "GET",
            f"/values/{quote(cell_range)}",
            params={"valueRenderOption": "UNFORMATTED_VALUE"},
        )
        return data.get("values", [])

    def claim_ids(self):
        """Column A, top to bottom."""
        return [
            str(row[0]).strip() if row else "" for row in self.values(CLAIM_ID_COLUMN)
        ]

    def update(self, requests):
        return self._call("POST", ":batchUpdate", json={"requests": requests})


class Formula(str):
    """A formula written by this module; every other text is stored as text."""


def _cell(value):
    """
    A typed cell. Text is stored as text, so nothing an employee typed runs as
    a formula; dates and amounts stay real dates and numbers for the Sheet.
    """
    if isinstance(value, Formula):
        return {
            "userEnteredValue": {"formulaValue": str(value)},
            "userEnteredFormat": {
                "numberFormat": {"type": "NUMBER", "pattern": "#,##0.00##"}
            },
        }
    if value is None or value == "":
        return {}
    if isinstance(value, date):
        # Sheets counts days from 1899-12-30.
        return {
            "userEnteredValue": {"numberValue": (value - date(1899, 12, 30)).days},
            "userEnteredFormat": {
                "numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}
            },
        }
    if isinstance(value, (int, Decimal)):
        return {
            "userEnteredValue": {"numberValue": float(value)},
            "userEnteredFormat": {
                "numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"}
            },
        }
    return {"userEnteredValue": {"stringValue": str(value)}}


def _cells_request(tab, row_index, rows):
    return {
        "updateCells": {
            "start": {
                "sheetId": tab["sheetId"],
                "rowIndex": row_index,
                "columnIndex": 0,
            },
            "rows": [{"values": [_cell(value) for value in row]} for row in rows],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }
    }


def _grow_requests(tab, needed):
    """Google refuses cells below a tab's last row, so add rows first."""
    missing = needed - tab["gridProperties"]["rowCount"]
    if missing <= 0:
        return []
    return [
        {
            "appendDimension": {
                "sheetId": tab["sheetId"],
                "dimension": "ROWS",
                "length": missing,
            }
        }
    ]


def summary_rows(run, emails, shared, currencies):
    """
    The summary tab, row by row: what ``run`` covers (None: no run yet), the
    live rates (columns F to H), and one line per email. An email in
    ``shared`` gets a warning instead of a total. A currency without a rate
    turns the totals that need it into a warning, never into zero.
    """
    rate_rows = range(SUMMARY_FIRST_ROW, SUMMARY_FIRST_ROW + len(currencies))
    email, amount, currency, status = (
        f"'{TAB}'!${letter}:${letter}" for letter in ("B", "I", "J", "K")
    )
    rows = [
        ["Bevy expenses"],
        ["Summary (written by the HR portal, do not edit)"],
        [],
        [
            "Period from",
            run.period_start if run else "",
            "Period to",
            run.period_end if run else "",
        ],
        [
            "Payment date",
            (run.paid_on or "Not paid yet") if run else "",
            "Include late unpaid",
            ("Yes" if run.include_older else "No") if run else "",
        ],
        ["Expense-only totals. Payroll and salary stay in a separate file."],
        [],
        ["Employee email", "Expense CAD", "Check", "", "", "Currency", "CAD rate", ""],
    ]
    for offset in range(max(len(emails), len(currencies))):
        line = SUMMARY_FIRST_ROW + offset
        row = ["", "", "", "", "", "", "", ""]
        if offset < len(emails):
            row[0] = emails[offset]
            if emails[offset] in shared:
                row[1] = row[2] = CHECK_EMAIL.upper()
            else:
                mine = f'{email},$A{line},{status},"{APPROVED}"'
                converted = "+".join(
                    f"COUNTIFS({mine},{currency},$F${r})*($G${r}>0)" for r in rate_rows
                )
                total = "+".join(
                    f"SUMIFS({amount},{mine},{currency},$F${r})*$G${r}"
                    for r in rate_rows
                )
                row[1] = Formula(
                    f'=IF($C{line}="{READY}",ROUND({total},2),"{CHECK_RATE}")'
                )
                row[2] = Formula(
                    f'=IF(COUNTIFS({mine})={converted},"{READY}","{CHECK_RATE}")'
                )
        if offset < len(currencies):
            code = currencies[offset]
            row[5] = code
            row[6] = (
                1
                if code == "CAD"
                else Formula(f'=IFERROR(GOOGLEFINANCE("CURRENCY:{code}CAD"),0)')
            )
            row[7] = Formula(f'=IF($G{line}>0,"OK","NO RATE")')
        rows.append(row)
    return rows


def read_summary():
    """
    {email: (CAD total, Check)} as the summary shows them now. The total is
    text with two decimals when Check is Ready, else None. Raises
    SheetSyncError.
    """
    found = {}
    cells = f"'{SUMMARY_TAB}'!A{SUMMARY_FIRST_ROW}:C"
    for row in SheetClient().values(cells):
        if not row or not str(row[0]).strip():
            continue
        row = list(row) + ["", "", ""]
        check = str(row[2]).strip()
        ready = check == READY and isinstance(row[1], (int, float))
        found[str(row[0]).strip()] = (f"{row[1]:.2f}" if ready else None, check)
    return found


def write_claims(rows, summary, client=None):
    """
    Bring the claims tab to ``rows`` (lists in HEADERS order): known Claim IDs
    are updated where they are, new ones added below. ``summary`` (from
    summary_rows) replaces the summary tab. Raises SheetSyncError.
    """
    client = client or SheetClient()
    tab = client.tab(TAB)
    ids = client.claim_ids()
    if ids and ids[0] not in ("", HEADERS[0]):
        raise SheetSyncError(
            f"The first row of the {TAB} tab must be its headings. Put it back, "
            "then try again."
        )
    where = {}
    for index, claim_id in enumerate(ids):
        if claim_id and claim_id in where:
            raise SheetSyncError(
                f"{claim_id} is on the {TAB} tab twice. Delete the extra row, "
                "then try again."
            )
        where[claim_id] = index

    end = max(len(ids), 1)
    writes = [(0, HEADERS)]
    for row in rows:
        index = where.get(row[0])
        if index is None:
            if row[STATUS_COLUMN] == WITHDRAWN:
                continue  # never reached the Sheet, so nothing to withdraw
            index, end = end, end + 1
        writes.append((index, row))

    requests = _grow_requests(tab, end)
    requests += [_cells_request(tab, index, [row]) for index, row in writes]

    tab = client.tab(SUMMARY_TAB)
    requests += _grow_requests(tab, len(summary))
    requests.append(  # clear first: the list of employees may be shorter now
        {
            "updateCells": {
                "range": {
                    "sheetId": tab["sheetId"],
                    "startColumnIndex": 0,
                    "endColumnIndex": SUMMARY_WIDTH,
                },
                "fields": "userEnteredValue",
            }
        }
    )
    requests.append(_cells_request(tab, 0, summary))
    client.update(requests)
