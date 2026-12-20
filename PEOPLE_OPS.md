# People Ops in Horilla

The single document for People Ops in the internal HR app: what shipped, setup, how HR uses it, how to test it, the key decisions, and rollback.

| Part | What it gives HR | Where |
|---|---|---|
| 1. Private files | Uploaded files (passports, receipts, CVs…) open only for people allowed to see the record | On staging (PR #42) |
| 2. Expense review | HR approve or reject expenses with a note; employees fix and resubmit; full history | On staging (PR #42) |
| 3. People Ops page, expense form, payroll handoff, insurance link | One overview page; categories, original currency, drafts and My Expenses; approved claims pushed to the expense Google Sheet and marked paid; insurance portal link; old demo pages retired | Branch `feat/people-ops-hub-payroll-handoff` |

---

## 1. Setup (one time)

### a. Deploy

Staging runs `migrate` on boot. It applies:
- `expense.0003_categories_currency_draft`: categories, currency, amounts with cents, drafts. Old expenses keep their amount; their currency stays blank.
- `expense.0004_payout_runs`: payroll runs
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

### c. Connect the expense Google Sheet (a developer, once)

This lets Horilla fill the expense Sheet by itself, so HR never uploads or copies a file.

1. In Google Cloud, create a **service account** (or reuse the one leave approvers already use) and download its JSON key. Enable the **Google Sheets API** for the project.
2. Pick the **expense** Google Sheet (not the payroll one; Horilla must never have access to salaries). **Share** it with the service account's email (`…@….iam.gserviceaccount.com`) as **Editor**.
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

### d. Set up the two Sheets (HR or Finance, once)

```
Horilla ──claims, original currency──► expense Sheet ──CAD total per email──► payroll Sheet (salaries)
```

Horilla adds a tab called **`Portal Claims`** to the expense Sheet, one row per claim:

| A | B | C | D | E | F | G |
|---|---|---|---|---|---|---|
| Claim ID | Company Email | Employee | Employee ID | Expense Date | Category | Vendor |

| H | I | J | K | L | M | N |
|---|---|---|---|---|---|---|
| Work Purpose | Amount | Currency | Status | Payout ID | Approved On | Paid On |

**Status decides what is paid.** Totals must count only `Approved`:

| Status | Meaning |
|---|---|
| `Approved` | In the open payroll run, to be paid |
| `Paid` | Already paid; kept as history |
| `Withdrawn` | Its run was cancelled; not to be paid now |
| `Check email` | Two employees share this email; not counted until fixed |

Do not edit, sort or delete rows in this tab. Columns to the right of N are free to use.

The HR expense Sheet can read this tab instead of its sample claims. If it needs formulas, these do it (not yet tried in a live Sheet):

1. Tab `Rates`: currencies in `A2:A5` (`BDT`, `PKR`, `USD`, `CAD`). In `B2`, copied down to `B4`, and `1` in `B5`:
   ```
   =IFERROR(GOOGLEFINANCE("CURRENCY:"&A2&"CAD"),"NO RATE")
   ```
2. Summary, company email in `A2`. Expense CAD, or a warning if any claim has no rate:
   ```
   =IF(COUNTIFS('Portal Claims'!B:B,A2,'Portal Claims'!K:K,"Approved")<>SUMPRODUCT(COUNTIFS('Portal Claims'!B:B,A2,'Portal Claims'!K:K,"Approved",'Portal Claims'!J:J,Rates!$A$2:$A$5)*ISNUMBER(Rates!$B$2:$B$5)),"CHECK RATE",ROUND(SUMPRODUCT(SUMIFS('Portal Claims'!I:I,'Portal Claims'!B:B,A2,'Portal Claims'!K:K,"Approved",'Portal Claims'!J:J,Rates!$A$2:$A$5),Rates!$B$2:$B$5),2))
   ```
3. The payroll Sheet reads the Summary with `IMPORTRANGE` and looks each person up by company email.

**The period is chosen in Horilla.** Every `Approved` row belongs to the open run, so the Summary should not filter by date again. If it does, its dates must match the run, or a claim could be marked paid without being in anyone's salary.

---

## 2. How HR use it

### People Ops page (`/people-ops/`, sidebar **People Ops → Overview**)

- **HR** see four tiles, each linking to where to act:
  - expenses to review, with the total and how many days the oldest has waited
  - approved expenses waiting for payroll
  - payroll runs not yet marked paid
  - reimbursed this month, per currency
- **Every employee** sees their own expenses:
  - rejected ones with a **Fix and resubmit** link
  - what is waiting for HR
  - what goes in the next payroll
  - what is in the current payroll
  - what was reimbursed in the last 90 days
- **Quick actions**: submit an expense, my expenses, daily updates, **Insurance claims** (opens `https://www.bilil.net:7090/`).
- **Page settings (HR)**: change or remove the insurance link. Only `https://` links are accepted.

### Submitting an expense

- Category, date, vendor, amount, **currency paid in** (BDT, PKR, USD, CAD), purpose and the bill. AI Subscriptions also asks for the plan and billing cycle.
- **Save draft** keeps it private to the employee, bill included. HR cannot see it.
- **My Expenses** lists all of the employee's claims, drafts included, with search and a status filter.

### Expense life cycle

```
Employee submits ──► Submitted ──HR approves──► Approved ──payroll run──► Paid
                         ▲  │
                         │  └──HR rejects with a note──► Rejected
                         └──── employee edits & resubmits ◄──┘
```

- Expenses from before part 2 show **Recorded before review** and never enter review or payroll.
- In **Review Expenses**:
  - an expense with the same employee, date, amount and currency as another is tagged **Possible duplicate**; its page links to the other one(s)
  - the **Paid** tab lists what has been paid

- An expense approved before the currency was asked cannot be converted, so it is held out of payroll. **Payroll Handoff** lists these; HR reject them with a note, and the employee adds the currency and resubmits.

### Payroll, once per pay period (**Expenses → Payroll Handoff**)

1. **Preview.**
   - The dates start the day after the last run ended, so nothing is skipped.
   - Older approved expenses that were never paid are included by default, so a late approval is never lost.
   - You see every claim and each employee's total, per currency.
2. **Create payroll run.** Its expenses are reserved, so they cannot be paid twice, and are written to the expense Sheet as `Approved`. The Sheet converts them to CAD and the payroll Sheet picks them up.
3. Pay salaries as usual from the payroll Sheet.
4. **Mark as paid.** Enter the payment date and an optional reference. The claims become `Paid` on the Sheet and drop out of the next payout. Each employee gets a notification.
5. Before payment you may **Cancel run**, with a reason.
   - If payroll may already have it (sent to the Sheet or downloaded), you also confirm that payroll will not pay it.
   - Its claims show `Withdrawn` on the Sheet and go back to waiting.

On the run page you can also:
- **Add to this run** expenses approved since it was created
- **Update sheet again**, which is safe to repeat
- **Open sheet**
- **Download Excel** or **CSV**, with the same columns as the Sheet

If the sheet can't be written (e.g. Google is down, or the sheet isn't shared), the run is still created, the reason is shown on the run page, and **Update sheet again** retries it.

---

## 3. Key decisions and why

### Payroll

- **Sync, not uploads, and one row per claim.** Horilla pushes claims when a run is created, changed, paid or cancelled. A claim is found by its Claim ID and updated in place, so repeated syncs never duplicate it. A download stays available as a backup.
- **No exchange rates in Horilla.** Amounts keep their original currency and are never added across currencies. The Sheet converts with live Google Finance rates; nothing is locked.
- **Runs, not "whatever is approved today".** A run records exactly which claims payroll was given. So:
  - exporting is not paying; only **Mark as paid** makes a claim Paid, and only for claims in that run
  - the database allows one active run per expense, so it cannot be paid twice
  - a late approval goes into the next run, or the open one if HR add it
- **One run open at a time**, enforced by the database, so every `Approved` row on the Sheet belongs to the same payout.
- **Email is the match key, checked before anything is sent.** Only case and outer spaces are normalised. An employee being paid who has no email, or shares one with any active employee, blocks the run with the names shown.
- **Safe sheet writes.**
  - Everything goes in one request that Google applies whole or not at all, and syncs run one at a time.
  - Every sync rewrites the state of all claims, so it also repairs whatever an earlier failed sync missed.
  - A run is recorded as sent before anything goes to Google, so cancelling after a failed write still asks HR to confirm.
  - Text is stored as text, so a vendor named `=IMPORTXML(...)` cannot run as a formula.
  - A claim that appears twice in the tab, or missing headings, stops the sync with a message instead of guessing.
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
| Payroll needs only email + expense-total column; no Run ID in payroll | The expense Sheet totals `Portal Claims` per email; payroll reads that total |
| No silent zero: a missing rate shows a warning | `CHECK RATE` formula in setup step d |
| Upsert, never append duplicates; safe retries | Rows updated in place by Claim ID |
| CAD conversion | In the Sheet, with live Google Finance rates. HR decided no rate locking is needed |
| Salary data stays outside the portal | Horilla only writes to the expense Sheet; salaries are in the separate payroll Sheet |
| Insurance: keep its own source of truth | Link only; no claim data copied |
| Secrets not in git; staging isolated | Keys and IDs only in the server `.env` |
| Duplicate / suspicious claim review | "Possible duplicate" hint (same employee, date, amount, currency) for HR; a double click on Submit sends one claim |

**Not covered here** (decisions for PM/Finance, or later work):
- receipt-content hashing and malware scanning of uploads
- spending limits per category
- retention policy

---

## 5. Code map

| Area | Files |
|---|---|
| Private files | `base/media_access.py`, `base/views.py` (`protected_media`) |
| Expense form, drafts, My Expenses, review | `expense/models.py`, `expense/views.py`, `expense/access.py`, `expense/migrations/0002_*`, `0003_*` |
| Payroll runs + sync | `expense/payroll.py`, `expense/sheets.py`, `expense/models.py` (`PayoutRun`, `PayoutRunItem`), `expense/migrations/0004_payout_runs.py`, templates `payroll_*` |
| People Ops page | `people_ops/` (views, models, sidebar, templates, migrations) |
| Wiring | `horilla/settings/base.py`: `people_ops` added to `INSTALLED_APPS` and `SIDEBARS`. `horilla/urls.py`: real `/people-ops/`, redirects for retired routes. `expense/apps.py` and `people_ops/apps.py`: list them on the permission screen. `.env.dist`: the payroll sheet settings |
| Retired routes | `horilla/urls.py` no longer routes `/hr/`, `/expenses/`, `/insurance/` to `horilla/people_operations_preview.py`; they redirect. The file stays because the prototype CI check (`tests/test_django_preview.py`) still tests it |

---

## 6. How to test

### Automated

```bash
python manage.py test expense people_ops base.tests.test_protected_media_access
```

127 tests: expense form, drafts and their privacy, review, payroll runs, mixed currencies, repeated syncs, paid-claim exclusion, claims without a currency, one open run, email checks, a three-period replay, duplicates, retired routes, People Ops page, and private files. The Sheet is a fake that stores cells like Google would; tests never touch a real one.

Also checked in Chrome against a running server with a fake Sheet: the whole flow below, on desktop and phone, and the upgrade and rollback with old expenses in the database.

### Click-test on staging (about 15 minutes)

You need **Employee**, **HR** (setup step b), and optionally a **third employee**.

| # | Who | Do this | You should see |
|---|---|---|---|
| 1 | Super Admin | Settings → User Group → HR group | **Expense Submission** and **People Ops** are listed; tick the three permissions |
| 2 | Employee | Sidebar → **People Ops** | Greeting, "Your expenses", Quick actions with **Insurance claims** (opens the bilil portal) |
| 3 | Employee | Submit claims in two currencies, two of them with the same date, amount and currency; save one more as a draft | **My Expenses** lists them all; the draft says Draft |
| 4 | HR | **Expenses to review** tile | The two lookalikes are tagged **Possible duplicate**; the draft is not there |
| 5 | HR | Approve all but one, reject one with a note | The employee's overview shows **Needs your fix** |
| 6 | HR | **Expenses → Payroll Handoff → Preview**, **Create payroll run** | Totals per currency; "The expense Google Sheet is updated" |
| 7 | HR | **Open sheet**, then **Update sheet again** | Tab `Portal Claims`: one row per claim, original amount and currency, `Approved`. Still one row each after the second sync |
| 8 | HR | Try **Preview** again | "Run … is still open"; the create button is disabled |
| 9 | Employee | Open an approved expense | "Included in payroll run PAY-…" |
| 10 | HR | **Mark as paid** with today's date | Status Paid; the employee is notified; the Sheet rows say `Paid` and the CAD totals drop them |
| 11 | HR | Make another run, then **Cancel this run** | It asks you to confirm payroll won't pay it; its rows say `Withdrawn` |
| 12 | Anyone | Open `/hr/`, `/expenses/`, `/insurance/` | Redirect to People Ops, Expense Log, insurance portal |
| 13 | Third employee | Paste a payroll run link | Not allowed |
| 14 | Anyone | The pages on a phone | They stack into cards; nothing scrolls sideways |

---

## 7. Rollback

Reverse migrations **while the code is still deployed**, from the deploy process (not by hand on the server):

1. Set any **Paid** expenses back to **Approved**, and delete or submit **drafts**, first. Currencies, categories and cents are lost.
2. Run `migrate people_ops zero` and `migrate expense 0002`.
3. Then deploy the reverted code.

This path was rehearsed locally (reverse, then reapply).

To undo part 2: run `migrate expense 0001`, then revert. To undo part 1: revert the commit.

---

## 8. Remaining / next

- **Connect the Google Sheet on staging** (setup step c). It needs a service account key, so it can only be done on the server. The sync was tested against a fake Google API; the first real run should be checked by eye (click-test steps 6–7).
- **Point the HR expense Sheet at `Portal Claims`** (setup step d) and agree that the period is chosen in Horilla only.
- **Insurance portal reachability.** `https://www.bilil.net:7090/` did not answer from the developer machine (it may only allow certain networks). Open it once from the office network.
- **Docker build.** The local image build failed because Docker could not reach the Debian package mirror. The app was verified natively against PostgreSQL instead.
- **PM/Finance decisions:** spending limits, receipt retention, malware scanning.
- **Known limits from part 1:** S3 storage would bypass the file checks (staging uses local disk); the old Google Drive backup secret still sits in the media folder.
