# Phase 1: private files open only for the right people

Branch: `feat/people-ops-expense-workflow` (commit `3111de717`; shipped to staging together with Phase 2, see `PHASE2_EXPENSE_REVIEW.md`)

## The problem

Every uploaded file is served from `/media/...` by one view, `base.views.protected_media`.

Before this change, that view only checked that someone was **signed in**. Anyone signed in could open any file if they had its link, including:
- another employee's passport or contract
- expense receipts
- medical leave attachments
- warning letters
- CVs

The link was the only protection.

A signed-out visitor could also tell whether a file existed: they got "not found" for a missing file and a login redirect for a real one.

## What changed

| File | Change |
|---|---|
| `base/media_access.py` (new) | Decides who may open a file. |
| `base/views.py` (`protected_media`) | Checks sign-in **before** looking for the file. Then asks `media_access` whether this person may open it. A refusal looks exactly like a missing file (404). |
| `base/tests/test_protected_media_access.py` (new) | 31 automated tests: every private file type, tried by every kind of person. |

No database changes, no migrations, no settings changes, and no template changes.

## How it decides

1. Find the database record that holds the requested file, for example the Document whose file is `.../passport.pdf`. One query covers all private file types.
2. If no private record holds it (avatars, company logos, policy files), keep the old rule: anyone signed in.
3. If a private record holds it, allow the file only to people who may see **that record** in Horilla. Superusers are always allowed, except for the OAuth secret.

Every rule copies what the module's own pages already allow. Anyone who can open the record in Horilla can still open its file, so nobody should lose access they had through the normal screens.

## Who can open what

"Manager" means the employee's reporting manager (all levels if `NESTED_SUBORDINATE_VISIBILITY` is on). "HR permission" means the Django permission named.

| File | Who can open it |
|---|---|
| Employee documents | the employee, their manager, `view_document` |
| Expense receipts | the employee, `view_expense` or `change_expense` (the same people as the Expense Log; managers don't see team expenses there) |
| Leave attachments and leave comment files | the employee, their manager, the leave approvers chosen for that request, multiple-approval managers, `view_leaverequest` (allocation and compensatory leave use their own view permission) |
| Reimbursement attachments and comment files | the employee, their manager, `view_reimbursement` |
| Contract documents | the employee, their manager, `view_contract` |
| Disciplinary attachments | the employees named, their managers, `view_disciplinaryaction` |
| Employee note files | the note's author, the employee's manager, `view_employeenote` (not the employee; the notes tab is not shown to them) |
| Attendance, shift and work-type request comment files | the employee, their manager, the comment's author, the module's view permission |
| Face-detection photos | the employee, `view_employeefacedetection` |
| Helpdesk attachments | the same people who can open the ticket (owner, assignees, manager, department manager, `view_ticket`) |
| Offboarding files | the leaver, the note's author, managers of that offboarding (process, stage or task), `view_offboarding` |
| CVs, candidate documents, stage notes, survey uploads | recruitment and stage managers of that job, the candidate's interviewers, onboarding managers, `view_candidate` |
| Master-import uploads and error files | only the person who uploaded them |
| Google Drive backup OAuth secret | **nobody** over the web |

**Still open to anyone signed in, on purpose** (shared company files, not one person's private file):
- profile photos
- company and leave-type icons
- announcement and policy attachments
- asset and project files

The public files are unchanged: the company logo and candidate photos still load on the login and careers pages.

## Key decisions

- **Match by record, not by folder name.** Records copied from Horilla v1 kept older folders (e.g. `employee/documents/...`). A folder-based rule would have missed them; a record lookup does not.
- **Reuse Horilla's own rules.** These include `get_subordinate_employee_ids`, helpdesk's `can_access_ticket`, the leave approver rows, and each module's view permission. No new permissions or roles are added.
- **Company switcher can't hide a record.** Lookups ignore the selected-company filter, so switching company can never make a private file look unprotected.
- **Errors fail closed.** If a rule hits a broken relation, the file is refused and the error is logged. A refused request is logged as `Refused media file … to user …`.
- **Mobile app (JWT) gets the same rules** as a browser session.
- **Refusal = 404,** so nobody can confirm that a private file exists.
- **Fast.** One database query per file request, so pages with many avatars stay fast.

## Known limits (not in this PR)

- **S3 storage.** If staging stored files on S3 (`AWS_ACCESS_KEY_ID` set), file links would go straight to S3 and skip this check. The repo points to local disk.
  - To confirm on staging, open any document link. It should start with `https://hr-portal.bevy.dev/media/`.
- **OAuth secret on disk.** It is now refused over the web, but the file still sits in the media folder. Moving it to a non-web folder needs a migration, so that is a separate change.
  - Note: Google Drive backup looks broken already. `horilla_backup/scheduler.py:93` reads a field that doesn't exist.
- **Onboarding portal photo.** The token-only onboarding page shows a profile photo from `employee/profile/`, which was already broken for signed-out candidates before this change. Unchanged.

## How to test

### 1. Automated (2 minutes)

```bash
python manage.py test base.tests.test_protected_media_access base.tests.test_protected_media_hidden_paths
```

Expected: `Ran 31 tests … OK`.

### 2. By hand on staging or locally (about 10 minutes)

**Set up.** You need four accounts:
- **A**, an employee
- **M**, A's reporting manager
- **B**, an unrelated employee
- **HR**, with "view document" permission

**Steps**

| # | Do this | Expected |
|---|---|---|
| 1 | As **A**: Profile → Documents → upload a file. Click it, then copy the file link (the address starting with `/media/`). | A sees the file. |
| 2 | As **B** (another browser or a private window): paste the link. | **Page not found.** Before this change B could download it. |
| 3 | As **M**: paste the link. | The file opens. |
| 4 | As **HR**: paste the link. | The file opens. |
| 5 | Signed out: paste the link, then change the file name in it to nonsense and try again. | Both go to the **login page**: no difference between a real and a fake file. |
| 6 | As **A**: Expenses → Submit Expense with a receipt, then open it from the Expense Log. Paste that receipt link as **B**, then as **M**. | A: opens. B: not found. M: not found (managers don't see team expenses in the Expense Log either). HR with "view expense": opens. |
| 7 | As **A**: a leave request with an attachment. Open the attachment link as **B**, then as **M**. | B: not found. M: opens. |
| 8 | As anyone signed in: open any page with profile photos (Employees list) and the login page while signed out. | Photos and the company logo still load. |

If any step behaves differently, check the server log for `Refused media file`. It names the file and the user.

## Rollback

Revert the commit. Nothing else depends on it, and there is no data to undo.
