# People Ops in Horilla

This file covers all People Ops work in the internal HR app: what shipped, one-time setup, how HR uses it, how to test it, and how to roll it back. It replaces `PHASE1_MEDIA_ACCESS.md` and `PHASE2_EXPENSE_REVIEW.md`.

| Part | What it gives HR | Status |
|---|---|---|
| 1. Private files | Uploaded files (passports, receipts, CVs…) open only for people allowed to see the record | On staging (PR #42) |
| 2. Expense review | HR approves or rejects expenses with a note; employees fix and resubmit; full history | On staging (PR #42) |
| 3. People Ops page + payroll handoff | One overview page for HR and employees; approved expenses go to payroll as one Excel/CSV file and are marked paid; link to the insurance claims portal | This branch: `feat/people-ops-hub-payroll-handoff` |

---

## 1. Setup (one time, after deploying part 3)

1. **Deploy.** Staging runs `migrate` on boot, which applies `expense.0003_payout_runs` and `people_ops.0001_initial`. Nothing else is needed on the server: no new environment variables, no Google credentials, no new packages.
2. **HR group permissions**, in the right company (Settings → Permissions, or the group's permission screen). Permissions count per company.
   - **Expense → Can change expense**: review expenses, and run the payroll handoff.
   - **Expense → Can view expense**: see every employee in the Expense Log.
   - **People Ops → Can change People Ops settings**: set the insurance portal link. Superusers can always do this.
3. **Insurance link.** As HR, open **People Ops → Overview**. Under **Page settings (HR)**, paste the insurance dashboard link (the Google Apps Script `https://script.google.com/.../exec` address) and click **Save**. Employees then see an **Insurance claims** button and an **Insurance Claims** sidebar item. Leave the field empty to hide both.

---

## 2. What HR and employees see

### People Ops page (`/people-ops/`, sidebar **People Ops → Overview**)

One page that answers "what needs me today?":

- **HR** (with *Can change expense*) see four tiles, each linking to the place to act:
  - expenses to review, with the total and how many days the oldest has waited
  - approved expenses waiting for payroll
  - payroll runs not yet marked paid
  - amount reimbursed this month
- **Everyone** sees their own expenses in plain words:
  - rejected ones that need a fix, each with a **Fix and resubmit** link
  - how many are waiting for HR
  - how many go in the next payroll
  - what is in the current payroll run
  - what was reimbursed in the last 90 days
- **Quick actions**: submit an expense, expense log, daily updates, and insurance claims (once the link is set).

### Expense review (part 2)

```
Employee submits ──► Submitted ──HR approves──► Approved ──payroll run──► Paid
                         ▲  │
                         │  └──HR rejects with a note──► Rejected
                         └──── employee edits & resubmits ◄──┘
```

- **Submitted:** waiting for HR. The employee can still edit it.
- **Approved:** locked. Nobody can change it. It waits for the next payroll run.
- **Rejected:** HR wrote what to fix. The employee edits and resubmits it, which makes it Submitted again.
- **Paid** (new in part 3): paid with payroll. Final.
- **Recorded before review:** every expense that existed before part 2. These never enter review or payroll.

Every step is kept in a **history**, which is never overwritten. Both the employee and HR see it on the expense page.

### Payroll handoff (part 3, sidebar **Expenses → Payroll Handoff**)

```
Approved ──Create payroll run──► in run (Ready for payroll) ──Mark as paid──► Paid
                                        │
                                        └──Cancel run (with reason)──► Approved again
```

1. **Preview.**
   - Choose the period. The dates start the day after the last run ended, so nothing is skipped.
   - Older approved expenses that are still unpaid are included by default, so a late approval is never lost. Untick the box to leave them out.
   - The preview shows the totals per employee (exactly what goes to the salary sheet) and every expense.
   - It also warns about:
     - employees with no email in Horilla
     - expenses dated after the period, which wait for the next run
2. **Create payroll run.**
   - This reserves those expenses, so no other run can pay them twice.
   - The run gets an ID such as `EXP-202612-0007`.
3. **Download.**
   - **Excel** has two tabs:
     - `Payroll_Summary`, one row per employee: Run ID, Employee ID, Employee, Company Email, Period From/To, Expenses, Reimbursement, Status `READY`
     - `Expenses`, every expense with who approved it
   - **CSV** contains the summary only.
   - Paste the summary into the salary workbook and match employees by company email. The salary workbook stays outside Horilla, and no salary data enters Horilla.
4. **Mark as paid** after salaries are sent.
   - Enter the payment date and an optional reference (e.g. bank batch).
   - Every expense in the run becomes **Paid** and gets a history entry. Each employee gets a bell notification.
5. **Cancel run** (only before it is marked paid).
   - A reason is required.
   - If the file was already downloaded, HR must also confirm that payroll will not pay it.
   - The expenses go back to waiting for payroll.

The expense page shows each employee where their money is: "added to the next payroll run", then "included in payroll run EXP-…", then "Paid with payroll on …". The **Review Expenses** queue has a **Paid** tab.

### Private files (part 1)

Every uploaded file is served by `base.views.protected_media`. A file that belongs to a private record opens only for people who can see that record in Horilla. Anyone else gets "not found", exactly as for a missing file.

| File | Who can open it |
|---|---|
| Employee documents | the employee, their manager, `view_document` |
| Expense receipts | the employee, `view_expense` or `change_expense` |
| Leave attachments and comment files | the employee, their manager, that request's leave approvers, `view_leaverequest` |
| Reimbursement attachments | the employee, their manager, `view_reimbursement` |
| Contract documents | the employee, their manager, `view_contract` |
| Disciplinary attachments | the employees named, their managers, `view_disciplinaryaction` |
| Employee note files | the note's author, the employee's manager, `view_employeenote` |
| Attendance, shift and work-type request comment files | the employee, their manager, the comment's author, the module's view permission |
| Face-detection photos | the employee, `view_employeefacedetection` |
| Helpdesk attachments | whoever can open the ticket |
| Offboarding files | the leaver, the note's author, managers of that offboarding, `view_offboarding` |
| CVs, candidate documents, stage notes, survey uploads | recruitment and stage managers of that job, interviewers, onboarding managers, `view_candidate` |
| Master-import uploads and error files | only the uploader |
| Google Drive backup OAuth secret | nobody, over the web |

These stay open to anyone signed in, on purpose, because they are shared company files: profile photos, company and leave-type icons, announcement and policy attachments, and asset and project files. The company logo and candidate photos still load on the login and careers pages.

---

## 3. Key decisions

### Payroll and Google Sheets

- **Payroll gets a downloaded file, not a live Google Sheets sync.**
  - A download needs no Google credentials on the server, and no service account with write access to payroll files.
  - It works with the salary workbook as it is today.
  - Nothing can be written to the wrong sheet automatically.
  - The prototype's own runbook already called CSV import "the working recommended path".
  - The columns and Run ID are designed so a Sheets sync can be added later without changing the data. See Next steps.
- **No receipt-PDF reading (OCR).** Amounts come from what the employee typed and what HR approved. Reading PDFs automatically is unreliable for receipts and would add a dependency without saving HR a real step.
- **One expense can be in only one active run.** The database enforces this with a unique constraint, not only the code. Creating a run also re-checks the list under a row lock. If anything changed since the preview (a new approval, another run), nothing is created and HR sees the updated list.
- **Runs keep a snapshot of who they pay**: name, Employee ID and email as they were when the run was prepared. A later profile change cannot move money to someone else. Totals are kept even after a cancellation.
- **Mark paid is one step.** The run status, every expense status, the history entries and the notifications are saved together, or not at all.
- **Spreadsheet safety.** Every text cell in the export is guarded, so a vendor name like `=HYPERLINK(...)` opens as text, not as a formula. This uses the shared `horilla/export_safety.py`.
- **Amounts are whole numbers in local currency**, as employees enter them. There is no currency conversion.

### Access

- **Who does what.** Reviewing expenses and running payroll both use **Can change expense**, so the same HR role handles both and no new role was created. It is per company: HR see and pay only expenses of employees in their selected company.
- **Insurance stays in Google.** The insurance dashboard (Apps Script reading the claims Sheet) remains the source of truth. Horilla links to it and does not copy claim data. HR set the link in Horilla, so changing it needs no deploy.

### Expense review rules (part 2)

- **Rejecting needs a note.** A rejection with a note is the request for changes; there is no separate "needs changes" state.
- **No reviewing your own expense.** Another reviewer must decide it; only superusers are exempt.
- **Receipts are kept.** When editing, an employee can add receipts (10 in total) but cannot delete earlier ones.
- **No decisions from an old page.** If the expense changed after a page was opened, the action is refused with a clear message.
- **Notifications.** The employee is told when an expense is approved, rejected or paid. The HR person who rejected an expense is told when it is resubmitted.
- **Old expenses stay out.** The part-2 migration marked every existing expense "Recorded before review", so nothing old lands in review or payroll.

### Private files (part 1)

- **Match by record, not folder.** The rules reuse each module's own permissions, so nobody loses access they had through normal screens.
- **Fail closed.** If a rule hits an error, the file is refused and the error is logged.
- **No existence leaks.** A refusal looks like "not found", and signed-out visitors go to login whether or not the file exists.

---

## 4. What changed (code map)

| Area | Files |
|---|---|
| Private files | `base/media_access.py`, `base/views.py` (`protected_media`), `base/tests/test_protected_media_access.py` |
| Expense review | `expense/models.py` (`Expense.status`, `ExpenseReview`), `expense/views.py`, `expense/access.py` (company scope), `expense/migrations/0002_*`, templates `expense_detail`, `expense_review`, `expense_form`, `expense_log` |
| Payroll handoff | `expense/payroll.py`, `expense/models.py` (`PayoutRun`, `PayoutRunItem`, `Expense.PAID`), `expense/migrations/0003_payout_runs.py`, templates `payroll_home`, `payroll_prepare`, `payroll_run`, `_payroll_styles` |
| People Ops page | new app `people_ops/`: `views.py`, `models.py` (`PeopleOpsSettings`), `sidebar.py`, `urls.py`, `templates/people_ops/overview.html`, `migrations/0001_initial.py` |
| Wiring | `horilla/settings/base.py`: `people_ops` added to `INSTALLED_APPS` and `SIDEBARS`. `horilla/urls.py`: `/people-ops/` now serves the real page instead of the prototype launcher |

**Schema changes** (committed migrations, applied by `migrate` on boot):
- `expense.0003_payout_runs` adds the `PayoutRun` and `PayoutRunItem` tables, and the `paid` choice on expense status and history.
- `people_ops.0001_initial` adds the `PeopleOpsSettings` table.

Payroll calculation, login and the existing permission checks are untouched.

---

## 5. How to test

### Automated

```bash
python manage.py test expense people_ops base.tests.test_protected_media_access
```

- `expense`: 54 tests (review workflow, payroll runs, exports, company scope, migration).
- `people_ops`: 8 tests.
- Media access: 31 tests.

All pass on SQLite and on PostgreSQL.

Wider runs on PostgreSQL:
- `expense people_ops horilla_crumbs employee payroll`: 1,106 tests pass.
- `horilla base daily_updates horilla_documents`: everything passes except `base.tests.test_demo_date_windows.test_inventory_covers_every_sidebar_app`. That test already fails on `staging`, because `expense` was never added to the demo-data inventory; it now trips on `people_ops` first, for the same reason.

`makemigrations --check` reports nothing missing.

### Click-test on staging (about 15 minutes)

You need **Employee** (a normal account), **HR** (the permissions in Setup), and optionally a **third employee**.

| # | Who | Do this | You should see |
|---|---|---|---|
| 1 | Employee | Sidebar → **People Ops → Overview** | A greeting, **Your expenses** ("Nothing open…" if none), Quick actions. No "Waiting on HR" tiles. |
| 2 | HR | Same page. Paste the insurance link under **Page settings**, **Save**. | Four HR tiles. After saving: an **Insurance claims** button, and **Insurance Claims** in the sidebar. |
| 3 | HR | Try saving `http://example.com` as the link. | Refused: "Enter a full https:// link". |
| 4 | Employee | Submit two expenses with receipts. | The overview says 2 are waiting for HR review. |
| 5 | HR | Overview → **Expenses to review** tile → approve one, reject the other with a note. | The tile count drops. |
| 6 | Employee | Overview. | "Needs your fix" with a **Fix and resubmit** link, and "1 approved expense will go in the next payroll". |
| 7 | HR | **Expenses → Payroll Handoff** → **Preview**. | The approved expense, a per-employee total and the company email. |
| 8 | HR | In another tab, approve a second expense. Back in the first tab, click **Create payroll run**. | "The expenses waiting for payroll changed…" and the updated list. Click **Create payroll run** again: the run page opens. |
| 9 | HR | **Download Excel** and open it. | Two tabs, `Payroll_Summary` and `Expenses`, with correct totals. |
| 10 | Employee | Open the expense. | "Approved and included in payroll run EXP-…". |
| 11 | HR | **Payroll Handoff** → **Preview** again. | "Every approved expense is already in a payroll run." |
| 12 | HR | Open the run → **Mark as paid** with today's date and a reference. | The status is Paid, with the reference shown. |
| 13 | Employee | Bell icon, then open the expense. | A notification. The expense shows **Paid** with history ending "Paid… run EXP-…". There is no Edit button. |
| 14 | HR | Create a run, download it, then **Cancel this run** with a reason. | It asks you to confirm payroll will not pay it. After cancelling, the expenses are back in Preview. |
| 15 | Third employee | Paste the run link `/expense/payroll/<id>/` and an expense link. | Not allowed / not found. |
| 16 | Anyone | Glance at the overview and payroll pages on a phone. | Tables turn into cards. Nothing overflows. |

The part-2 review flow and the part-1 file checks keep their earlier click-tests. In short:
- a third employee gets "not found" for someone else's receipt link, and signed-out users are sent to login for both real and fake file links
- rejecting without a note is refused
- HR cannot decide their own expense
- approving from a page opened before the employee's edit is refused

---

## 6. Rollback

Order matters: reverse a migration **while its code is still deployed**.

- **Part 3:**
  1. Run `python manage.py migrate expense 0002` and `python manage.py migrate people_ops zero` from the deploy process. Do not run them by hand on the server.
  2. Then deploy the reverted code.
  - Before reversing, set any **Paid** expenses back to **Approved**, or they will hold a status the old code does not know.
  - Payroll runs and the insurance link setting are removed; expenses and their history stay.
- **Part 2:** `migrate expense 0001` while part 2 is deployed, then revert. Expense status and history are removed; expenses stay.
- **Part 1:** revert the commit. There is no data to undo.

---

## 7. Known limits and next steps

- **Google Sheets sync (optional, later).** If HR want payroll to read Horilla directly, add a "Send to Google Sheet" button on the run page. It would upsert the same `Payroll_Summary` rows, keyed by Run ID + email, into an expense-only Sheet that the salary workbook reads with `IMPORTRANGE`. That needs:
  - a Google service account
  - its key in the server `.env`
  - a chosen Sheet
  Payroll keeps working with the download in the meantime.
- **Prototype routes.** `/hr/`, `/expenses/` and `/insurance/` still serve the fictional People Operations prototype (from `prototypes/`). The prototype's launcher is no longer linked from `/people-ops/`. Remove these routes once nobody needs the demo.
- **S3 storage.** If files ever move to S3, links would bypass the part-1 check. Staging uses local disk.
- **OAuth secret file.** The Google Drive backup secret is refused over the web but still sits in the media folder. Moving it needs its own change.
- **Layout.** The pages were checked through automated rendering, not by eye in a browser. Please glance at them on desktop and phone during HR testing.
