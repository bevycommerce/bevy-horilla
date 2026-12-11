# People Ops in Horilla

The single document for People Ops in the internal HR app: what shipped, setup, how HR uses it, how to test it, the key decisions, and rollback.

| Part | What it gives HR | Where |
|---|---|---|
| 1. Private files | Uploaded files (passports, receipts, CVs…) open only for people allowed to see the record | On staging (PR #42) |
| 2. Expense review | HR approve or reject expenses with a note; employees fix and resubmit; full history | On staging (PR #42) |
| 3. People Ops page, payroll sync, insurance link | One overview page; approved expenses go to the payroll Google Sheet automatically and are marked paid; insurance portal link; old demo pages retired | Branch `feat/people-ops-hub-payroll-handoff` |

---

## 1. Setup (one time)

### a. Deploy

Staging runs `migrate` on boot. It applies:
- `expense.0003_payout_runs`
- `people_ops.0001_initial`
- `people_ops.0002_insurance_portal_link`, which sets the insurance link to `https://www.bilil.net:7090/`

### b. Give HR their permissions (in Horilla, about 2 minutes)

1. Sign in as a Super Admin. Open **Settings** (gear icon) → **User Group**.
2. Open the HR group, or create one (e.g. "HR"), and add the HR people to it.
3. In the group's permissions, tick:
   - **Expense Submission → Expense → View**: see every employee's expenses.
   - **Expense Submission → Expense → Change**: review expenses and run payroll.
   - **People Ops → People Ops settings → Change**: change the insurance link.
4. Save.

Permissions count per company: assign the group in the company HR works in. To give one person rights without a group, use **Settings → Employee Permissions** instead.

### c. Connect the payroll Google Sheet (a developer, once)

This lets Horilla fill the payroll sheet by itself, so HR never uploads or copies a file.

1. In Google Cloud, create a **service account** (or reuse the one leave approvers already use) and download its JSON key. Enable the **Google Sheets API** for the project.
2. Create (or pick) the **expenses-for-payroll** Google Sheet. **Share** it with the service account's email (`…@….iam.gserviceaccount.com`) as **Editor**.
3. In the **server `.env`** (never in git), set:
   ```
   PAYROLL_EXPENSE_SHEET_ID=<the sheet ID, or its full link>
   ```
   and make the key available in **one** of these ways:
   - `PAYROLL_SHEET_KEY_FILE=/app/secrets/<key>.json`
   - `GOOGLE_SERVICE_ACCOUNT_JSON=<the key JSON on one line>`
   - nothing extra: if `LEAVE_APPROVER_SHEET_KEY_FILE` is already set, that key is reused
4. Restart the app. **Expenses → Payroll Handoff** now shows **● Connected**.

Until this is done, everything works the same, except HR use **Download Excel/CSV** instead of the automatic sheet.

### d. Link the salary workbook to the sheet (HR or Finance, once)

Horilla writes a tab called **`Horilla Expenses`** into the expenses sheet:
- `B2`: sync status. `COMPLETE` when finished; `SYNCING` while writing; `CANCELLED` after a cancel.
- `B3`: Run ID.
- `B4`: expense period.
- `B5`: run status (`READY` / `PAID`).
- `B6`: CAD rate.
- From row 10: **Company Email | Employee | Employee ID | Expenses (local) | Expenses CAD | Expenses**. There is one row per active employee: zero if they had no expenses, so a missing row really means a problem.

In the **salary workbook**:

1. Add a tab `Expense_Import`. In `A1`:
   ```
   =IMPORTRANGE("<expenses sheet link>","'Horilla Expenses'!A1:F2000")
   ```
   Click **Allow access** once.
2. On the payroll tab (company email in `A2`, base salary in `B2`), the **Expenses CAD** cell `C2`:
   ```
   =IF(Expense_Import!$B$2<>"COMPLETE","CHECK DATA",IF(SUMPRODUCT(--(Expense_Import!$A$10:$A$2000=LOWER(TRIM(A2))))<>1,"CHECK DATA",SUMPRODUCT((Expense_Import!$A$10:$A$2000=LOWER(TRIM(A2)))*Expense_Import!$E$10:$E$2000)))
   ```
   **Total Payable** `D2`:
   ```
   =IF(ISNUMBER(C2),ROUND(B2+C2,2),"CHECK DATA")
   ```
3. Copy both formulas down.
   - A missing or duplicate email, or a sync that is still running or was cancelled, shows **CHECK DATA**, never a silent zero.
   - No period or Run ID is needed in payroll.
   - Base salaries stay only in the salary workbook.

---

## 2. How HR use it

### People Ops page (`/people-ops/`, sidebar **People Ops → Overview**)

- **HR** see four tiles, each linking to where to act:
  - expenses to review, with the total and how many days the oldest has waited
  - approved expenses waiting for payroll
  - payroll runs not yet marked paid
  - CAD reimbursed this month
- **Every employee** sees their own expenses:
  - rejected ones with a **Fix and resubmit** link
  - what is waiting for HR
  - what goes in the next payroll
  - what is in the current payroll
  - what was reimbursed in the last 90 days
- **Quick actions**: submit an expense, expense log, daily updates, **Insurance claims** (opens `https://www.bilil.net:7090/`).
- **Page settings (HR)**: change or remove the insurance link. Only `https://` links are accepted.

### Expense life cycle

```
Employee submits ──► Submitted ──HR approves──► Approved ──payroll run──► Paid
                         ▲  │
                         │  └──HR rejects with a note──► Rejected
                         └──── employee edits & resubmits ◄──┘
```

- Expenses from before part 2 show **Recorded before review** and never enter review or payroll.
- In **Review Expenses**:
  - an expense with the same employee, date and amount as another is tagged **Possible duplicate**; its page links to the other one(s)
  - the **Paid** tab lists what has been paid

### Payroll, once per pay period (**Expenses → Payroll Handoff**)

1. **Preview.**
   - The dates start the day after the last run ended, so nothing is skipped.
   - Older approved expenses that were never paid are included by default, so a late approval is never lost.
   - You see each employee's total and every expense.
2. **Enter the CAD rate** ("1 CAD = … local currency"). It is pre-filled from the last run, and the CAD total updates as you type.
3. **Create payroll run.** Its expenses are reserved, so they cannot be paid twice. Horilla writes the run to the payroll Google Sheet straight away, and the salary workbook fills in each employee's **Expenses CAD** by itself.
4. Pay salaries as usual from the salary workbook.
5. **Mark as paid.** Enter the payment date and an optional reference. Every expense becomes **Paid**, and each employee gets a notification.
6. Before payment you may **Cancel run**, with a reason.
   - If payroll may already have it (sent to the sheet or downloaded), you also confirm that payroll will not pay it.
   - The sheet then shows `CANCELLED`, so payroll shows CHECK DATA.
   - The expenses go back to waiting.

On the run page you can also:
- **Update sheet again**, which is safe to repeat
- **Open sheet**
- **Download Excel** (one row per employee, plus every expense) or **CSV**

If the sheet can't be written (e.g. Google is down, or the sheet isn't shared), the run is still created, the reason is shown on the run page, and **Update sheet again** retries it.

---

## 3. Key decisions and why

### Payroll

- **Payroll gets a Google Sheet sync, not uploads.**
  - This follows the PM's linked-sheet demo: the expenses source sheet gets totals per company email, and payroll reads them by email with CHECK DATA safeguards.
  - Horilla writes the sheet when a run is created, paid or cancelled. HR never upload or paste anything.
  - A download stays available as a backup.
- **Runs, not "whatever is approved today".** A run freezes exactly which expenses are paid. So:
  - two clicks, two HR users, or a retry cannot pay one expense twice; the database enforces one active run per expense
  - a late approval goes into the next run
  - this is the runbook's "exported is not paid; reserve, then mark paid" rule
- **One run open at a time**, enforced by the database. The sheet shows exactly one run, so payroll never reads a mix. The next run starts once the open one is paid or cancelled.
- **CAD rate per run, fixed.** Expenses are entered in local currency and payroll pays in CAD.
  - HR enter the rate when preparing the run. It is saved with the run.
  - Each employee's total is converted once and rounded to the cent.
  - A paid run is never recalculated.
- **A paid run stays frozen.** Marking paid only changes the status in the sheet; amounts never change after that. The run history tab keeps one row per run, updated in place, never duplicated.
- **Email is the match key, checked before anything is sent.** Only case and outer spaces are normalised; dots and plus signs are kept. An employee being paid who has no email, or shares one with any active employee, blocks the run with the names shown. A preview goes out of date if an email changes. If two people come to share an email after the run exists, neither is written to the sheet, so payroll shows CHECK DATA. Payroll never guesses who is who.
- **The sheet lists every active employee**, whichever company is selected on screen.
- **Safe sheet writes.**
  - Status `SYNCING` is written first and `COMPLETE` last, after the history row, so a half-written sheet always shows CHECK DATA.
  - Syncs run one at a time. A cancel or mark-paid waits for one in progress, so old amounts cannot overwrite a cancellation.
  - If the sheet cannot be updated after a cancel, the run page shows the error and **Update sheet again**.
  - A run is recorded as sent before anything goes to Google. So even after a failed or interrupted write, cancelling asks HR to confirm payroll will not pay it.
  - Values are written as plain text, so a name like `=IMPORTXML(...)` cannot run as a formula. Downloads are guarded the same way.
- **No receipt PDF reading.** Amounts come from what the employee entered and HR approved. Reading receipts automatically is unreliable and would not save HR a step.

### Access and settings

- **Who does what.**
  - Reviewing and payroll both use **Expense → Change**, so there is no new role.
  - It is per company: HR see and pay only their company's expenses.
  - Nobody reviews their own expense, except superusers.
- **Insurance stays in its own portal.** Horilla links to it (`/people-ops/insurance/` redirects there) and copies no claim data. HR can change the link without a deploy.
- **Secrets stay on the server.** The Google key and sheet ID live in the server `.env`, never in the repository. This is the same pattern as the leave approvers sheet.
- **The permission screen now lists Expense and People Ops.**
  - Before this branch, `expense` was missing from it, so the earlier setup step ("give HR Change expense") could not actually be done in Horilla's UI.
  - Only the Expense row is shown; the helper tables are hidden.

### Expense review rules (part 2)

- Rejecting needs a note.
- Receipts can be added but not deleted.
- Approved expenses are locked.
- Decisions from an outdated page are refused.
- Status, history and notification are saved together or not at all.
- Old expenses never enter review.

### Private files (part 1)

- A file opens only for people who can see its record.
- A refusal looks like "not found".
- Errors fail closed.
- Avatars, logos and policy files stay open to signed-in users.

### Retired demo routes

- `/hr/`, `/expenses/` and `/insurance/` served the fictional People Operations prototype. Their real versions now exist:
  - HR portal → Horilla's employee, leave and asset modules
  - Expenses → the expense app
  - Insurance → the portal link
  - Daily updates → the Daily Updates app
- Those routes are no longer served. Old bookmarks redirect to the real pages. The preview file and its test stay only for the prototype CI check.
- The `prototypes/` folder stays as reference only; nothing serves it.

---

## 4. The PM and developer guides: how each point is covered

| Guide requirement (prototype `STAGING_HANDOFF`, `PRODUCTION_ROADMAP`, `PAYROLL_RUNBOOK`, linked-sheet demo) | How it is handled |
|---|---|
| Authentication on server, outsiders denied | Every page needs sign-in; payroll needs Expense → Change in the expense's company; tested for employee, other company and signed-out |
| Employee cannot see others' expenses or receipts | Expense pages and receipt files return "not found" to others (parts 1 and 2) |
| HR-only approval, agreed self-approval rule | Expense → Change; no reviewing your own expense |
| Concurrency: no double allocation or payment | Database constraint (one active run per expense); row locks; stale previews refused; one open run |
| Approved, unpaid, unreserved claims only; late claims not lost | Eligibility rules; older unpaid claims included by default; three-period replay test |
| Fixed cycles; paid runs frozen; payment date separate | Period starts after the last run; paid runs never recalculate; paid date and reference recorded separately |
| Exported ≠ paid; cancel after handoff needs acknowledgement | Mark-paid is a separate step; cancelling a downloaded or synced run needs confirmation |
| Email normalisation, no alias guessing; duplicates and missing block | Lower case and trim only; missing or shared emails block the run |
| Payroll needs only email + expense-total column; no Run ID in payroll | `Horilla Expenses` tab + IMPORTRANGE formula above |
| No silent zero: missing, duplicate or incomplete sync shows CHECK DATA | Status cell + exact-one-match formula; zero rows for employees with no expenses |
| Upsert, never append duplicates; safe retries | Tab rewritten per sync; history upserted by Run ID; **Update sheet again** is idempotent |
| CAD: rate lock, rounding, no revaluation of paid claims | Rate stored per run; rounded half-up to the cent per employee |
| Salary data stays outside the portal | Only expense totals are written; base salary only in the workbook |
| Insurance: keep its own source of truth | Link only; no claim data copied |
| Secrets not in git; staging isolated | Keys and IDs only in the server `.env` |
| Duplicate / suspicious claim review | "Possible duplicate" hint (same employee, date, amount) for HR |

**Not covered here** (decisions for PM/Finance, or later work):
- receipt-content hashing and malware scanning of uploads
- an automatic FX source (HR enter the rate today)
- expense categories and limits
- retention policy

---

## 5. Code map

| Area | Files |
|---|---|
| Private files | `base/media_access.py`, `base/views.py` (`protected_media`) |
| Expense review | `expense/models.py`, `expense/views.py`, `expense/access.py`, `expense/migrations/0002_*` |
| Payroll runs + sync | `expense/payroll.py`, `expense/sheets.py`, `expense/models.py` (`PayoutRun`, `PayoutRunItem`), `expense/migrations/0003_payout_runs.py`, templates `payroll_*` |
| People Ops page | `people_ops/` (views, models, sidebar, templates, migrations) |
| Wiring | `horilla/settings/base.py`: `people_ops` added to `INSTALLED_APPS` and `SIDEBARS`. `horilla/urls.py`: real `/people-ops/`, redirects for retired routes. `expense/apps.py` and `people_ops/apps.py`: list them on the permission screen. `.env.dist`: the payroll sheet settings |
| Retired routes | `horilla/urls.py` no longer routes `/hr/`, `/expenses/`, `/insurance/` to `horilla/people_operations_preview.py`; they redirect. The file stays because the prototype CI check (`tests/test_django_preview.py`) still tests it |

---

## 6. How to test

### Automated

```bash
python manage.py test expense people_ops base.tests.test_protected_media_access
```

126 tests: review, payroll runs, CAD, one open run (enforced by the database), email checks against every employee, preview refresh when an email changes, sheet sync with a fake Google API (tests never touch a real sheet), a three-period replay, duplicates, retired routes, People Ops page and settings, and private files.

Also checked on a real running server (fresh PostgreSQL, all migrations, and the rollback rehearsed):
- 34 end-to-end checks over HTTP as two employees and HR: submit, duplicate hint, approve and reject, overview, preview, rate check, run, CAD totals, Excel and CSV, one open run, employee view, mark paid, cancel with confirmation, insurance redirect, retired routes, signed-out redirect, sidebar per role
- desktop and phone screenshots, with no sideways scrolling
- the real group-permission form lists Expense Submission and People Ops

### Click-test on staging (about 15 minutes)

You need **Employee**, **HR** (setup step b), and optionally a **third employee**.

| # | Who | Do this | You should see |
|---|---|---|---|
| 1 | Super Admin | Settings → User Group → HR group | **Expense Submission** and **People Ops** are listed; tick the three permissions |
| 2 | Employee | Sidebar → **People Ops** | Greeting, "Your expenses", Quick actions with **Insurance claims** (opens the bilil portal) |
| 3 | Employee | Submit three expenses, two with the same date and amount | The overview says they're waiting for HR |
| 4 | HR | **Expenses to review** tile | The two lookalikes are tagged **Possible duplicate** |
| 5 | HR | Approve two, reject one with a note | The employee's overview shows **Needs your fix** |
| 6 | HR | **Expenses → Payroll Handoff → Preview**, rate 88.5, **Create payroll run** | The run page shows local and CAD totals. If the sheet is connected: "The payroll Google Sheet is updated" |
| 7 | HR | **Open sheet** | Tab `Horilla Expenses`: B2 = COMPLETE; the employee's row has the CAD total; others show 0 |
| 8 | HR | Try **Preview** again | "Run … is still open"; the create button is disabled |
| 9 | Employee | Open an approved expense | "Included in payroll run EXP-…" |
| 10 | HR | **Mark as paid** with today's date | Status Paid; the employee is notified; the expense shows **Paid** |
| 11 | HR | Make another run, then **Cancel this run** | It asks you to confirm payroll won't pay it; the sheet shows CANCELLED |
| 12 | Anyone | Open `/hr/`, `/expenses/`, `/insurance/` | Redirect to People Ops, Expense Log, insurance portal |
| 13 | Third employee | Paste a payroll run link | Not allowed |
| 14 | Anyone | The pages on a phone | They stack into cards; nothing scrolls sideways |

---

## 7. Rollback

Reverse migrations **while the code is still deployed**, from the deploy process (not by hand on the server):

1. Set any **Paid** expenses back to **Approved** first.
2. Run `migrate people_ops zero` and `migrate expense 0002`.
3. Then deploy the reverted code.

This path was rehearsed locally (reverse, then reapply).

To undo part 2: run `migrate expense 0001`, then revert. To undo part 1: revert the commit.

---

## 8. Remaining / next

- **Connect the Google Sheet on staging** (setup step c). It needs a service account key, so it can only be done on the server. The sync was tested against a fake Google API; the first real run should be checked by eye (click-test steps 6–7).
- **Insurance portal reachability.** `https://www.bilil.net:7090/` did not answer from the developer machine (it may only allow certain networks). Open it once from the office network.
- **Docker build.** The local image build failed because Docker could not reach the Debian package mirror. The app was verified natively against PostgreSQL instead.
- **PM/Finance decisions:** an FX source (or keep entering the rate), expense categories and limits, receipt retention, malware scanning.
- **Known limits from part 1:** S3 storage would bypass the file checks (staging uses local disk); the old Google Drive backup secret still sits in the media folder.
