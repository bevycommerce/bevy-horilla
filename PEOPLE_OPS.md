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
- `expense.0005_payroll_checks`: the CAD amounts kept with a paid run, and the "Approval undone" history step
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
   - `GOOGLE_SERVICE_ACCOUNT_JSON='<the key JSON on one line>'` (simplest: no file to place)
   - `PAYROLL_SHEET_KEY_FILE=/app/secrets/<key>.json`, if that folder is available inside the container (`docker-compose.prod.yml` does not mount it)
   - nothing extra: if `LEAVE_APPROVER_SHEET_KEY_FILE` is already set, that key is reused
4. Deploy again, or recreate the container (a plain restart does not reread `.env`). **Expenses → Payroll Handoff** now shows **● Connected**.

Until this is done, everything works the same, except HR use **Download Excel/CSV** instead of the automatic sheet.

### d. Point the payroll Sheet at the portal (HR or Finance, once)

```
Horilla ──claims + summary──► expense Sheet ──CAD total per email──► payroll Sheet (salaries)
```

Horilla adds and fills two tabs in the expense Sheet. HR write no formulas there.

**`Portal Summary`**: same layout as the HR sample Summary, with the headings in row 8 and people from row 9.

| A | B | C |
|---|---|---|
| Employee email | Expense CAD | Check |

- Every active employee has a row; no claims means 0.00.
- Period, payment date and "Include late unpaid" at the top come from the payroll run.
- The CAD rates are in columns F to H, live from Google Finance.
- `Check` says whether the amount can be used:

| Check | Meaning |
|---|---|
| `Ready` | The CAD total is complete |
| `CHECK RATE` | Google has no rate for one of the currencies right now. The total shows the warning too, never a zero |
| `CHECK EMAIL` | Two employees share this email; fix their profiles |

**`Portal Claims`**: one row per claim, in its original currency (Claim ID, Company Email, Employee, Employee ID, Expense Date, Category, Vendor, Work Purpose, Amount, Currency, Status, Payout ID, Approved On, Paid On). Only `Approved` rows are counted:

| Status | Meaning |
|---|---|
| `Approved` | In the open payroll run, to be paid |
| `Paid` | Already paid; kept as history |
| `Withdrawn` | Its run was cancelled; not to be paid now |
| `Check email` | Two employees share this email; not counted until fixed |

Do not edit these two tabs: the next sync overwrites them. Any other tab is never touched.

**In the payroll Sheet**, read `Portal Summary` instead of the sample `Summary`. If it has no import yet:

1. Add a tab `Portal`, and in `A1` (then click **Allow access**):
   ```
   =IMPORTRANGE("<link of the expense Sheet>","'Portal Summary'!A9:C")
   ```
2. Expense CAD, with the company email in `A2`:
   ```
   =IFERROR(VLOOKUP(A2,Portal!A:B,2,FALSE),"NOT FOUND")
   ```
3. Final pay, with the salary in `B2` and Expense CAD in `C2`:
   ```
   =IF(ISNUMBER(C2),B2+C2,"CHECK")
   ```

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

Approved, not yet paid ──HR undoes the approval, with a note──► Submitted again
```

- Expenses from before part 2 show **Recorded before review** and never enter review or payroll.
- In **Review Expenses**:
  - an expense with the same employee, date, amount and currency as another is tagged **Possible duplicate**; its page links to the other one(s)
  - the **Paid** tab lists what has been paid

- **Approved by mistake?** On the expense page, HR open **Undo approval** and write why. It goes back to review, leaves the open payroll run, shows `Withdrawn` on the Sheet, and the employee is notified. A paid expense keeps its approval.
- An expense approved before the currency was asked cannot be converted, so it is held out of payroll. **Payroll Handoff** lists these; HR reject them with a note, and the employee adds the currency and resubmits.

### Payroll, once per pay period (**Expenses → Payroll Handoff**)

1. **Preview.**
   - The dates start the day after the last run ended, so nothing is skipped.
   - Older approved expenses that were never paid are included by default, so a late approval is never lost.
   - You see every claim and each employee's total, per currency.
2. **Create payroll run.** Its expenses are reserved, so they cannot be paid twice, and are written to the expense Sheet as `Approved`. The Sheet converts them to CAD and the payroll Sheet picks them up.
3. Check that everyone says `Ready`, then pay salaries as usual from the payroll Sheet. Keep a copy of the final payroll: it is a live view, and step 4 sets its expenses back to zero.
   - Someone paid on another date? Click **Hold for later** on their row first. Their claims leave this run, show `Withdrawn` on the Sheet, and wait for the next run (they are not offered back to this one). If the run was downloaded, the confirmation also asks HR to make sure payroll won't pay them from that file.
4. **Mark as paid**, the same day. Enter the payment date and an optional reference. The claims become `Paid` on the Sheet and drop out of the next payout. Each person's CAD amount is saved with the run. Each employee gets a notification.
   - The run page checks the Sheet first. While anyone shows `CHECK RATE` or `CHECK EMAIL`, is missing from `Portal Summary`, or has no work email, the button is off and the names are listed.
   - If the Sheet can't be read (not connected, the last update failed, or Google did not answer), a warning says so, and HR must tick "Close it without the CAD amounts" to go on.
5. Before payment you may **Cancel run**, with a reason.
   - If payroll may already have it (sent to the Sheet or downloaded), you also confirm that payroll will not pay it.
   - Its claims show `Withdrawn` on the Sheet and go back to waiting.

On the run page you can also:
- **Add to this run** expenses approved since it was created. If someone's work email changed since the run was prepared, adding is refused for them: hold them for later so the next run uses the new email.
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
- **The work email is the match key, checked before anything is sent.** Only case and outer spaces are normalised. The personal email is never used, because the payroll Sheet lists work emails. An employee being paid who has no work email, or shares one with any active employee, blocks the run with the names shown.
- **Mark as paid can't be undone, so it waits for a clean Sheet.** It is refused while anyone is not `Ready`. When the Sheet can't be read at all, HR may still close the run after confirming they keep the record, so payroll is never stuck on Google.
- **One run, one payment date.** Someone paid on another day is held for a later run instead of giving one run several dates, so every claim's paid date stays true.
- **Safe sheet writes.**
  - Everything goes in one request that Google applies whole or not at all, and syncs run one at a time.
  - Every sync rewrites the state of all claims, so it also repairs whatever an earlier failed sync missed.
  - A run is recorded as sent before anything goes to Google, so cancelling after a failed write still asks HR to confirm.
  - Text is stored as text, so a vendor named `=IMPORTXML(...)` cannot run as a formula.
  - A claim that appears twice in the tab, or missing headings, stops the sync with a message instead of guessing.
- **No receipt PDF reading.** Amounts come from what the employee entered and HR approved. Reading receipts automatically is unreliable and would not save HR a step.

- **The period and Paid are set in Horilla only.** The Sheet shows them but cannot change them, so the two never disagree.
- **Horilla writes the summary formulas.** HR have nothing to build or copy, and a new employee or currency appears by itself.
- **The CAD paid is kept.** Rates are live, so last month's CAD could not be looked up later. Mark as paid reads each `Ready` total from the Sheet and saves it with the run. It is the value at that moment, so mark on the day of payment. If Google cannot be reached, HR confirm before the run is marked paid without CAD amounts.
- **A service account, not a person's login.** It can open only the files shared with it, works when people leave, and can be revoked at any time. Only the expense Sheet is shared with it.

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
| Payroll needs only email + expense-total column; no Run ID in payroll | `Portal Summary` totals the claims per email; payroll reads that total |
| No silent zero: a missing rate shows a warning | `CHECK RATE` in `Portal Summary` |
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
| Payroll runs + sync | `expense/payroll.py`, `expense/sheets.py`, `expense/models.py` (`PayoutRun`, `PayoutRunItem`), `expense/migrations/0004_*`, `0005_*`, templates `payroll_*` |
| People Ops page | `people_ops/` (views, models, sidebar, templates, migrations) |
| Wiring | `horilla/settings/base.py`: `people_ops` added to `INSTALLED_APPS` and `SIDEBARS`. `horilla/urls.py`: real `/people-ops/`, redirects for retired routes. `expense/apps.py` and `people_ops/apps.py`: list them on the permission screen. `.env.dist`: the payroll sheet settings |
| Retired routes | `horilla/urls.py` no longer routes `/hr/`, `/expenses/`, `/insurance/` to `horilla/people_operations_preview.py`; they redirect. The file stays because the prototype CI check (`tests/test_django_preview.py`) still tests it |

---

## 6. How to test

### Automated

```bash
python manage.py test expense people_ops base.tests.test_protected_media_access
```

150 tests: expense form, drafts and their privacy, review, payroll runs, mixed currencies, repeated syncs, paid-claim exclusion, claims without a currency, one open run, work-email checks, Mark as paid held on CHECK RATE / CHECK EMAIL or an unreadable Sheet, hold for later, undo approval, a bill the server cannot store, a three-period replay, duplicates, retired routes, People Ops page, and private files. The Sheet is a fake that stores cells like Google would; tests never touch a real one. The summary formulas were also calculated in a separate spreadsheet engine, with made-up rates, for mixed currencies, a missing rate, a shared email and paid claims.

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
| 7 | HR | **Open sheet**, then **Update sheet again** | Tab `Portal Claims`: one row per claim, original amount and currency, `Approved`. Still one row each after the second sync. Tab `Portal Summary`: one CAD total per employee, `Ready` |
| 8 | HR | Try **Preview** again | "Run … is still open"; the create button is disabled |
| 9 | Employee | Open an approved expense | "Included in payroll run PAY-…" |
| 10a | HR | On the run, **Hold for later** one person | Their rows say `Withdrawn`; "Held for a later run" lists them; the next run picks them up |
| 10b | HR | Open an approved claim in the run, **Undo approval** with a note | Back in **To review**; its row says `Withdrawn`; the employee is notified |
| 10c | HR | In the Sheet, if anyone shows `CHECK RATE` | **Mark as paid** is off and names them |
| 10 | HR | **Mark as paid** with today's date | Status Paid; the employee is notified; the Sheet rows say `Paid` and the CAD totals drop them; the run page shows **CAD when paid** |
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

- **Staging uploads folder.** On 24 Dec 2026 a bill upload on staging failed with `Permission denied: '/app/media/expense'`: the media volume belongs to root (likely from the v1 copy), and the app runs as `appuser` (uid 1000). Horilla shows such errors as a 404 page. Fix once on the server: `docker exec -u 0 <web container> chown -R 1000:1000 /app/media`. The expense form now says when a bill can't be saved instead of a 404.

- **Connect the Google Sheet on staging** (setup step c). It needs a service account key, so it can only be done on the server. The sync was tested against a fake Google API; the first real run should be checked by eye (click-test steps 6–7).
- **Point the payroll Sheet at `Portal Summary`** (setup step d). Google Finance rates and `IMPORTRANGE` only run inside Google, so they have not been tried yet.
- **Insurance portal reachability.** `https://www.bilil.net:7090/` did not answer from the developer machine (it may only allow certain networks). Open it once from the office network.
- **Docker build.** The local image build failed because Docker could not reach the Debian package mirror. The app was verified natively against PostgreSQL instead.
- **PM/Finance decisions:** spending limits, receipt retention, malware scanning.
- **Known limits from part 1:** S3 storage would bypass the file checks (staging uses local disk); the old Google Drive backup secret still sits in the media folder.
