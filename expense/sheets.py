"""
expense/sheets.py

Writes expense claims to the "Portal Claims" tab of the expense Google Sheet,
one row per claim, in the currency each was paid in. The Sheet converts them
to CAD (Google Finance) and the separate payroll Sheet reads each employee's
CAD total by company email.

A claim is found by its Claim ID in column A: its row is updated in place, and
only a claim not there yet gets a new row, so syncing again never duplicates.
Rows are never removed: a paid claim stays as history with Status "Paid".

    Status        meaning for the Sheet's totals
    Approved      to be paid: the only one to count
    Paid          already paid; history
    Withdrawn     its run was cancelled; not to be paid now
    Check email   two employees share this email; not counted until fixed

Horilla writes only columns A to N of this tab. Everything goes in one request
that Google applies whole or not at all, so a claim is never half written.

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
CLAIM_ID_COLUMN = f"'{TAB}'!A:A"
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

    def tab(self):
        """The claims tab's id and row count, adding the tab if missing."""
        data = self._call(
            "GET", "?fields=sheets.properties(sheetId,title,gridProperties.rowCount)"
        )
        for sheet in data.get("sheets", []):
            if sheet["properties"]["title"] == TAB:
                return sheet["properties"]
        added = self.update([{"addSheet": {"properties": {"title": TAB}}}])
        return added["replies"][0]["addSheet"]["properties"]

    def claim_ids(self):
        """Column A, top to bottom."""
        data = self._call("GET", f"/values/{quote(CLAIM_ID_COLUMN)}")
        return [row[0].strip() if row else "" for row in data.get("values", [])]

    def update(self, requests):
        return self._call("POST", ":batchUpdate", json={"requests": requests})


def _cell(value):
    """
    A typed cell. Text is stored as text, so nothing an employee typed runs as
    a formula; dates and amounts stay real dates and numbers for the Sheet.
    """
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


def write_claims(rows, client=None):
    """
    Bring the claims tab to ``rows`` (lists in HEADERS order): known Claim IDs
    are updated where they are, new ones added below. Raises SheetSyncError.
    """
    client = client or SheetClient()
    tab = client.tab()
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

    requests = []
    have = tab["gridProperties"]["rowCount"]
    if end > have:
        requests.append(
            {
                "appendDimension": {
                    "sheetId": tab["sheetId"],
                    "dimension": "ROWS",
                    "length": end - have,
                }
            }
        )
    for index, row in writes:
        requests.append(
            {
                "updateCells": {
                    "start": {
                        "sheetId": tab["sheetId"],
                        "rowIndex": index,
                        "columnIndex": 0,
                    },
                    "rows": [{"values": [_cell(value) for value in row]}],
                    "fields": "userEnteredValue,userEnteredFormat.numberFormat",
                }
            }
        )
    client.update(requests)
