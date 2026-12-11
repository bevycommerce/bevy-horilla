"""
expense/sheets.py

Writes a payroll run to the "expenses for payroll" Google Sheet, so the
salary workbook reads each employee's expense total by company email (with
IMPORTRANGE) and nobody copies files by hand.

The sheet holds one tab Horilla owns, rewritten on every sync:

    A1  title
    A2  Sync status   B2  SYNCING while writing, COMPLETE when done
    A3  Run ID        B3  EXP-202612-0007
    A4  Expense period
    A5  Run status    B5  READY / PAID / CANCELLED
    A6  CAD rate
    A7  Last synced
    row 9  headers: Company Email | Employee | Employee ID | Expenses (local) | Expenses CAD | Expenses
    row 10+ one row per employee

Payroll formulas check B2 = COMPLETE and that the email matches exactly one
row, so a half-written sync, a missing or a duplicate email shows CHECK DATA
instead of a silent zero. A second tab keeps one row per run (upserted by Run
ID) as a history.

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
from urllib.parse import quote

from django.utils import timezone

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"
TAB = "Horilla Expenses"
HISTORY_TAB = "Horilla Run History"
FIRST_DATA_ROW = 10
TIMEOUT = 20
HEADERS = [
    "Company Email",
    "Employee",
    "Employee ID",
    "Expenses (local)",
    "Expenses CAD",
    "Expenses",
]
HISTORY_HEADERS = [
    "Run ID",
    "Period From",
    "Period To",
    "Employees",
    "Expenses",
    "Total (local)",
    "CAD rate",
    "Total CAD",
    "Status",
    "Paid On",
    "Reference",
    "Synced At",
]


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
                "The payroll Google Sheet was not found. Check its ID."
            )
        if response.status_code >= 400:
            logger.error(
                "Google Sheets error %s: %s", response.status_code, response.text[:500]
            )
            raise SheetSyncError("Google Sheets returned an error. Try again.")
        return response.json() if response.content else {}

    def tabs(self):
        data = self._call("GET", "?fields=sheets.properties.title")
        return {s["properties"]["title"] for s in data.get("sheets", [])}

    def add_tabs(self, titles):
        if titles:
            self._call(
                "POST",
                ":batchUpdate",
                json={
                    "requests": [
                        {"addSheet": {"properties": {"title": t}}} for t in titles
                    ]
                },
            )

    def clear(self, cell_range):
        self._call("POST", f"/values/{quote(cell_range)}:clear", json={})

    def write(self, cell_range, rows):
        self._call(
            "PUT",
            f"/values/{quote(cell_range)}",
            params={"valueInputOption": "RAW"},
            json={"values": rows},
        )

    def read(self, cell_range):
        return self._call("GET", f"/values/{quote(cell_range)}").get("values", [])


def _cell(value):
    """Text as RAW so nothing an employee typed runs as a formula."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    return str(value)


def write_run(run, rows, client=None, on_publish=None):
    """
    Rewrite the Horilla tab with ``run`` and its ``rows`` (dicts with
    employee_email, employee_name, employee_badge, total, total_cad, count),
    upsert the run's history row, and only then mark the tab COMPLETE, so any
    earlier failure leaves it unreadable to payroll. ``on_publish`` is called
    just before that last step. Raises SheetSyncError.
    """
    client = client or SheetClient()
    missing = [t for t in (TAB, HISTORY_TAB) if t not in client.tabs()]
    client.add_tabs(missing)

    now = timezone.localtime().strftime("%Y-%m-%d %H:%M")
    status = {"prepared": "READY", "paid": "PAID", "cancelled": "CANCELLED"}[run.status]
    period = f"{run.period_start:%d %b %Y} – {run.period_end:%d %b %Y}"

    # Mark the tab as being written first: payroll shows CHECK DATA until the
    # last step sets COMPLETE, so a sync cut off half way is never read.
    client.write(f"'{TAB}'!A2:B2", [["Sync status", "SYNCING"]])
    client.clear(f"'{TAB}'!A{FIRST_DATA_ROW}:F")
    header = [
        ["BEVY COMMERCE | Expenses for payroll (written by Horilla, do not edit)", ""],
        ["Sync status", "SYNCING"],
        ["Run ID", run.code],
        ["Expense period", period],
        ["Run status", status],
        ["CAD rate", f"1 CAD = {run.cad_rate} local currency"],
        ["Last synced", now],
        ["", ""],
    ]
    client.write(f"'{TAB}'!A1:B8", header)
    body = [HEADERS] + [
        [
            _cell(r["employee_email"]),
            _cell(r["employee_name"]),
            _cell(r["employee_badge"]),
            r["total"],
            float(r["total_cad"]),
            r["count"],
        ]
        for r in (rows if run.status != "cancelled" else [])
    ]
    client.write(
        f"'{TAB}'!A{FIRST_DATA_ROW - 1}:F{FIRST_DATA_ROW - 1 + len(body) - 1}", body
    )
    _upsert_history(client, run, status, now)

    if run.status == "cancelled":
        client.write(f"'{TAB}'!A2:B2", [["Sync status", "CANCELLED"]])
    else:
        if on_publish:
            on_publish()
        client.write(f"'{TAB}'!A2:B2", [["Sync status", "COMPLETE"]])


def _upsert_history(client, run, status, now):
    existing = client.read(f"'{HISTORY_TAB}'!A:A")
    if not existing:
        client.write(f"'{HISTORY_TAB}'!A1:L1", [HISTORY_HEADERS])
        existing = [HISTORY_HEADERS[:1]]
    codes = [row[0] if row else "" for row in existing]
    line = codes.index(run.code) + 1 if run.code in codes else len(codes) + 1
    client.write(
        f"'{HISTORY_TAB}'!A{line}:L{line}",
        [
            [
                run.code,
                run.period_start.isoformat(),
                run.period_end.isoformat(),
                run.employee_count,
                run.expense_count,
                run.total_amount,
                float(run.cad_rate),
                float(run.total_cad),
                status,
                run.paid_on.isoformat() if run.paid_on else "",
                _cell(run.payment_reference),
                now,
            ]
        ],
    )
