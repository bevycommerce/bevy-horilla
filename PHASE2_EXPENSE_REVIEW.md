# Phase 2: expense review workflow

Branch: `feat/people-ops-expense-workflow` (Phase 1 + Phase 2 together, for HR testing on staging)

## What this phase does

Employees still submit expenses in Horilla, with the same form as before. Now HR reviews them in Horilla too:

```
Employee submits ──► Submitted ──HR approves──► Approved (locked)
                         ▲  │
                         │  └──HR rejects with a note──► Rejected
                         └──── employee edits & resubmits ◄──┘
```

- **Submitted:** waiting for HR. The employee can still edit it.
- **Approved:** final. Nobody can change it any more.
- **Rejected:** HR wrote a note saying what to fix. The employee edits the expense and resubmits it, which makes it Submitted again.
- **Recorded before review** ("legacy"): every expense that existed before this change. It is never put in the review queue, and nobody can edit or decide it.

Every step is saved in a **history** that is never overwritten: who did it, when, any note, and the amount and receipts at that moment. Both the employee and HR see the history on the expense page.

The Google Sheets sync is **not** part of this phase (see "Not in this phase").

## What changed

| File | Change |
|---|---|
| `expense/models.py` | `Expense.status`, and a new `ExpenseReview` (the history, append-only) |
| `expense/migrations/0002_expense_status_expensereview.py` | Marks every existing expense "Recorded before review" and creates the history table |
| `expense/views.py` | Submit now records history. New pages: expense detail, edit, review queue, approve/reject |
| `expense/urls.py` | `/expense/<id>/`, `/expense/<id>/edit/`, `/expense/review/`, `/expense/<id>/decide/` |
| `expense/sidebar.py` | **Review Expenses** menu item, visible only to people who can review |
| `expense/templates/expense/` | Detail and review pages. The form gains edit mode; the log gains a Status column and links to each expense |
| `expense/access.py` | Which companies' expenses an HR user may see and decide |
| `expense/tests/` | 32 tests: the workflow, permissions, company scope, stale pages, locking, history, and the migration on old rows |

Payroll, reimbursements and every other module are untouched.

## Rules and key decisions

- **Who reviews.** Anyone with the **change expense** permission (`expense.change_expense`), i.e. the HR role. Giving the HR group **view expense** too lets them see everyone in the Expense Log. No new roles were added.
- **Rejecting requires a note.** The employee sees it on the expense and on the edit page. There is no separate "needs changes" state: a rejection with a note *is* the request for changes, which keeps it simple.
- **Receipts are kept.** When editing, the employee can **add** receipts (10 in total) but cannot delete earlier ones, so HR always sees what was submitted.
- **Approved is locked.** Any later correction to an approved expense is handled by HR outside Horilla, in the payroll sheet as today.
- **No reviewing your own expense.** A reviewer cannot approve or reject their own expense; another reviewer must. Superusers are the only exception.
- **Safe with two people at once.** If HR approves while the employee is editing, only one wins: the database row is locked and the status re-checked. Two HR users can't both decide the same expense.
- **No decisions from an old page.** Each form carries the version of the expense it showed. If the employee changed the expense after HR opened it, HR's Approve or Reject is refused with "This expense changed since you opened it". If HR rejected it while the employee had the edit page open, the save is refused and the page reloads with HR's note, so nothing is resubmitted unseen.
- **Per company.** A permission counts only in the company it was given for, as everywhere in Horilla. HR see, and can decide, only expenses of employees in the company they have selected (or in their companies under "All my companies"). The Expense Log and receipt files follow the same rule.
- **History can't be lost.** An expense that has history can't be deleted, and each entry keeps the person's name, even if their account is later removed.
- **Decision and notice together.** The status, the history entry and the notification are saved in one step. If any part fails, nothing changes and HR can just try again.
- **Notifications** use Horilla's bell:
  - the employee is told when an expense is approved or rejected
  - the HR person who rejected it is told when it is resubmitted
- **Who sees an expense page:** its owner, and HR with view or change expense. Anyone else gets "not found". Receipt files follow the same rule (Phase 1).
- **Old expenses are safe.** The migration marks every existing expense "Recorded before review", so nothing old suddenly lands in HR's queue or, later, in the sheet. Only expenses created after the deploy start as Submitted.

## Tested

- `python manage.py test expense`: 32 tests pass, including a real migration test (old row → "Recorded before review", new row → Submitted).
- **Wider run:** 1,437 tests (`base`, `employee`, `horilla_documents`, `expense`, `payroll`, `horilla_crumbs`) pass, except `test_demo_date_windows`, which already fails on `staging`.
- `makemigrations --check`: no missing migrations.
- **Real-app run** on a local copy, migrated the way staging will be (old expense first, then the migration). 25 end-to-end checks over HTTP as an employee, an HR reviewer and an unrelated employee all pass:
  - submit
  - queue
  - reject without a note is refused
  - reject with a note
  - employee sees the note
  - edit and resubmit with an extra receipt
  - approve
  - history order
  - locked after approval
  - no reviewing your own expense
  - menu item only for HR
  - receipts hidden from others
- **Not checked:** I verified the pages' content and behaviour, but did not look at the layout in a browser. Please glance at the new pages on a phone during HR testing; they use the same phone layout as the Expense Log.

## Not in this phase (Phase 3, separate PR)

- **People Ops page** at `/people-ops/`, with a sidebar link and the insurance portal link.
- **Google Sheets sync** of approved expenses. It stays blocked until the live `.xlsx` files (tabs, formulas, ledger layout) are reviewed and a cut-over date is chosen. Nothing in this phase writes to Google.

## Before HR tests on staging (one-time setup)

1. Deploy the branch. Staging runs `migrate` on boot, which applies `expense.0002`.
2. In Horilla, give the **HR group** these two permissions for the Expense module: **Can change expense** (to review) and **Can view expense** (to see everyone in the log).
   - Path: Settings → Permissions, or the group's permission screen.
   - Permissions are per company, so set them in the right company.

## HR testing guide (about 10 minutes)

You need two people: **Employee** (a normal account) and **HR** (has the two permissions above).

| # | Who | Do this | You should see |
|---|---|---|---|
| 1 | HR | Open the sidebar → **Expenses**. | A **Review Expenses** item. (Employee should *not* see it.) |
| 2 | HR | Open **Expense Log**. | Expenses from before the deploy show the status **Recorded before review**. They are not in Review Expenses. |
| 3 | Employee | Expenses → **Submit Expense**: fill it in, attach a receipt, Submit. | The Expense Log shows it as **Submitted**. |
| 4 | Employee | Click the vendor name in the log → **Edit**, change the amount, **Save changes**. | It's still Submitted. The History shows **Submitted** then **Edited**. |
| 5 | HR | **Review Expenses** → find it → **Open** → click **Reject** with the note box empty. | It won't reject without a note. |
| 6 | HR | Write a note, e.g. "Please attach the itemised bill", then **Reject**. | The status is **Rejected**. |
| 7 | Employee | Check the bell icon, then open the expense. | A notification. The expense shows **Rejected** with HR's note and an **Edit and resubmit** button. |
| 8 | Employee | **Edit and resubmit**: the note is shown at the top. Add a second receipt → **Resubmit for review**. | Back to **Submitted**, with two receipts. |
| 9 | HR | Bell icon, then **Review Expenses** → **Approve** on that row. | A notification that it was resubmitted. After approving, the expense moves to the **Approved** tab. |
| 10 | Employee | Open the expense. | **Approved**, no Edit button. The History shows Submitted → Edited → Rejected (with the note) → Resubmitted → Approved. |
| 11 | HR | Submit an expense of your own, then open it. | "Another reviewer must approve or reject it". You can't decide your own expense. |
| 12 | A third employee | Paste the link of the employee's expense (e.g. `/expense/12/`) or of its receipt. | **Not found** for both. |
| 13 | HR + Employee | HR opens a Submitted expense and leaves the tab open. The employee edits its amount. HR then clicks **Approve** in the old tab. | "This expense changed since you opened it". The expense is still Submitted and shows the new amount. Approve again from the refreshed page works. |
| 14 | HR of another company | If you have a second company: open **Review Expenses** and the Expense Log. | Only that company's expenses. |

Anything different: note the step number and the expense link.

## Rollback

Order matters: the migration must be reversed **while its file is still deployed**. If the code is reverted first, Django can no longer undo the migration and the `status` column stays, which breaks new submissions.

1. Pause expense submissions (e.g. tell staff, or deploy during a quiet window).
2. With the Phase 2 code still deployed, run `python manage.py migrate expense 0001` from the deploy process, not by hand on the server.
3. Then deploy the reverted code.

Expenses stay; only the status and history are removed. The reverse migration was checked locally.
