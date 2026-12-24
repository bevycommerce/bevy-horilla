"""
Who may download an uploaded file through ``base.views.protected_media``.

Before this module, any logged-in user could download any file under
MEDIA_ROOT by its URL. Now a requested path is first matched against the file
fields of the models that hold private employee or candidate files. If a
record holds that exact file, the file is served only to the people who may
see that record in Horilla. Every rule reuses the permission and the
manager/approver relations the module's own views already check, so anyone
who can open the record can still open its file.

The match is on the stored file name, not on the path prefix. Records copied
from v1 kept their old upload paths, and ``horilla.models.upload_path`` drops
the field name from the path in some cases, so a prefix would miss files.

Files that match no record here keep the old rule (any logged-in user):
avatars, company and leave-type icons, policy and announcement attachments,
asset and project files.
"""

import copy
import logging

from django.apps import apps
from django.conf import settings
from django.db.models import IntegerField, Value

logger = logging.getLogger(__name__)

# Paths nobody may download over the web, whether or not a record matches.
# Google Drive backup stores its OAuth client secret here.
DENIED_PREFIXES = ("gdrive_oauth_credentials_file/",)


class _Viewer:
    """The person asking for a file, with lazily computed relations."""

    def __init__(self, request):
        self.request = request
        self.user = request.user
        try:
            self.employee = self.user.employee_get
        except Exception:
            self.employee = None
        self._subordinates = None

    @property
    def employee_id(self):
        return self.employee.pk if self.employee else None

    def has_any_perm(self, *perms):
        return any(self.user.has_perm(perm) for perm in perms)

    def subordinate_ids(self):
        """Employees this viewer manages, as Horilla's list views compute them."""
        if self._subordinates is None:
            if self.employee is None:
                self._subordinates = set()
            else:
                from base.methods import get_subordinate_employee_ids

                self._subordinates = set(
                    get_subordinate_employee_ids(
                        self.request, nested=settings.NESTED_SUBORDINATE_VISIBILITY
                    )
                )
        return self._subordinates

    def is_employee(self, employee_id):
        """True if ``employee_id`` is the viewer's own employee record."""
        return self.employee is not None and employee_id == self.employee_id

    def is_or_manages(self, *employee_ids):
        """True if the viewer is, or manages, any of these employees."""
        ids = {pk for pk in employee_ids if pk is not None}
        if not ids or self.employee is None:
            return False
        return self.employee_id in ids or bool(ids & self.subordinate_ids())


def _m2m_ids(obj, field_name):
    """Ids on the far side of ``obj.<field_name>``, ignoring company filters."""
    field = obj._meta.get_field(field_name)
    through = field.remote_field.through
    return set(
        through._base_manager.filter(**{field.m2m_field_name(): obj.pk}).values_list(
            f"{field.m2m_reverse_field_name()}_id", flat=True
        )
    )


def _model(label):
    app_label, model_name = label.split(".")
    if not apps.is_installed(app_label):
        return None
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _holders(label, field_name, file_obj):
    """Records of ``label`` whose m2m ``field_name`` holds ``file_obj``."""
    model = _model(label)
    if model is None:
        return []
    return list(model._base_manager.filter(**{field_name: file_obj}))


# ---------------------------------------------------------------------------
# Record rules. Each takes (viewer, record) and returns True to allow.
# Superusers are allowed before any rule runs.
# ---------------------------------------------------------------------------


def _owned(viewer, employee_id, *perms):
    """The usual rule: the owner, their manager, or a holder of the permission."""
    return viewer.has_any_perm(*perms) or viewer.is_or_manages(employee_id)


def _expense_proof(viewer, proof):
    # Same people as the expense pages: the owner, or HR who hold an expense
    # permission in the owner's company. Reporting managers do not see their
    # team's expenses there, so not here.
    if viewer.is_employee(proof.expense.employee_id_id):
        return True
    if proof.expense.status == "draft":
        # A draft is the employee's own until it is submitted.
        return False
    from expense.access import hr_company_scope, within_scope

    scope = hr_company_scope(viewer.user, "view_expense", "change_expense")
    expenses = _model("expense.Expense")._base_manager.filter(pk=proof.expense_id)
    return within_scope(expenses, scope).exists()


def _document(viewer, document):
    # employee.views.can_access_document: owner, manager, or the permission.
    return _owned(viewer, document.employee_id_id, "horilla_documents.view_document")


def _import_job(viewer, job):
    # master_import.views._job_for: only the person who uploaded it.
    return job.created_by_id == viewer.user.pk


def _face_image(viewer, face):
    return viewer.has_any_perm(
        "facedetection.view_employeefacedetection"
    ) or viewer.is_employee(face.employee_id_id)


def _disciplinary(viewer, action):
    # employee.policies.disciplinary_actions lists the employee's own actions
    # and their subordinates' ones.
    return viewer.has_any_perm(
        "employee.view_disciplinaryaction"
    ) or viewer.is_or_manages(*_m2m_ids(action, "employee_id"))


def _note_file(viewer, note_file):
    # The notes tab is for managers and HR (manager_can_enter), not for the
    # employee the note is about.
    if viewer.has_any_perm("employee.view_employeenote"):
        return True
    for note in _holders("employee.EmployeeNote", "note_files", note_file):
        if viewer.is_employee(note.updated_by_id):
            return True
        if note.employee_id_id in viewer.subordinate_ids():
            return True
    return False


def _contract(viewer, contract):
    return _owned(viewer, contract.employee_id_id, "payroll.view_contract")


def _reimbursement_record(viewer, reimbursement):
    # payroll.views.component_views.reimbursement_attachments:
    # owner_can_enter("payroll.view_reimbursement", manager_access=True)
    return _owned(viewer, reimbursement.employee_id_id, "payroll.view_reimbursement")


def _reimbursement_extra_file(viewer, attachment):
    return any(
        _reimbursement_record(viewer, reimbursement)
        for reimbursement in _holders(
            "payroll.Reimbursement", "other_attachments", attachment
        )
    )


def _comment_file(viewer, file_obj, comment_labels, request_rule):
    """A file attached to a request comment: whoever may see the request."""
    for label in comment_labels:
        for comment in _holders(label, "files", file_obj):
            if viewer.is_employee(comment.employee_id_id):
                return True
            if request_rule(viewer, comment.request_id):
                return True
    return False


def _reimbursement_comment_file(viewer, file_obj):
    return _comment_file(
        viewer,
        file_obj,
        ["payroll.ReimbursementrequestComment"],
        _reimbursement_record,
    )


def _shift_or_work_type_file(viewer, file_obj):
    def rule(viewer, request_obj):
        perm = f"base.view_{request_obj._meta.model_name}"
        return _owned(viewer, request_obj.employee_id_id, perm)

    return _comment_file(
        viewer,
        file_obj,
        ["base.WorkTypeRequestComment", "base.ShiftRequestComment"],
        rule,
    )


def _attendance_file(viewer, file_obj):
    def rule(viewer, attendance):
        return _owned(viewer, attendance.employee_id_id, "attendance.view_attendance")

    return _comment_file(
        viewer, file_obj, ["attendance.AttendanceRequestComment"], rule
    )


def _leave_request_record(viewer, leave_request):
    # Leave requests are seen by the owner, their manager, HR, and everybody
    # asked to approve them (leave.approvals rows and multiple-approval rows).
    if _owned(viewer, leave_request.employee_id_id, "leave.view_leaverequest"):
        return True
    if viewer.employee is None:
        return False
    approver = _model("leave.LeaveApprover")
    if (
        approver is not None
        and approver._base_manager.filter(
            leave_request_id=leave_request.pk, approver_id=viewer.employee_id
        ).exists()
    ):
        return True
    condition = _model("leave.LeaveRequestConditionApproval")
    return (
        condition is not None
        and condition._base_manager.filter(
            leave_request_id_id=leave_request.pk, manager_id_id=viewer.employee_id
        ).exists()
    )


def _leave_allocation_record(viewer, allocation):
    return _owned(
        viewer, allocation.employee_id_id, "leave.view_leaveallocationrequest"
    )


def _compensatory_record(viewer, compensatory):
    return _owned(
        viewer, compensatory.employee_id_id, "leave.view_compensatoryleaverequest"
    )


def _leave_comment_file(viewer, file_obj):
    return (
        _comment_file(
            viewer, file_obj, ["leave.LeaverequestComment"], _leave_request_record
        )
        or _comment_file(
            viewer,
            file_obj,
            ["leave.LeaveallocationrequestComment"],
            _leave_allocation_record,
        )
        or _comment_file(
            viewer,
            file_obj,
            ["leave.CompensatoryLeaverequestComment"],
            _compensatory_record,
        )
    )


def _helpdesk_attachment(viewer, attachment):
    if viewer.employee is None:
        return viewer.has_any_perm("helpdesk.view_ticket")
    from helpdesk.views import can_access_ticket

    ticket = attachment.ticket or (
        attachment.comment.ticket if attachment.comment_id else None
    )
    return bool(ticket) and can_access_ticket(viewer.request, ticket)


def _offboarding_file(viewer, file_obj):
    if viewer.has_any_perm("offboarding.view_offboarding"):
        return True
    if viewer.employee is None:
        return False
    subjects = [
        reason.offboarding_employee_id
        for reason in _holders("offboarding.ExitReason", "attachments", file_obj)
    ]
    for note in _holders("offboarding.OffboardingNote", "attachments", file_obj):
        if viewer.is_employee(note.note_by_id):
            return True
        if note.employee_id_id:
            subjects.append(note.employee_id)
    for subject in subjects:
        if viewer.is_employee(subject.employee_id_id):
            return True
        stage = subject.stage_id
        if stage is None:
            continue
        offboarding = stage.offboarding_id
        if viewer.employee_id in _m2m_ids(offboarding, "managers"):
            return True
        stage_model = _model("offboarding.OffboardingStage")
        task_model = _model("offboarding.OffboardingTask")
        if stage_model._base_manager.filter(
            offboarding_id=offboarding, managers=viewer.employee_id
        ).exists():
            return True
        if task_model._base_manager.filter(
            stage_id__offboarding_id=offboarding, managers=viewer.employee_id
        ).exists():
            return True
    return False


def _candidate_record(viewer, candidate):
    """Recruitment and onboarding people who work on this candidate."""
    if viewer.has_any_perm("recruitment.view_candidate"):
        return True
    if viewer.employee is None:
        return False
    me = viewer.employee_id
    if candidate.converted_employee_id_id == me:
        return True
    recruitment = candidate.recruitment_id
    if recruitment is not None:
        if me in _m2m_ids(recruitment, "recruitment_managers"):
            return True
        if (
            _model("recruitment.Stage")
            ._base_manager.filter(recruitment_id=recruitment, stage_managers=me)
            .exists()
        ):
            return True
        onboarding_stage = _model("onboarding.OnboardingStage")
        if (
            onboarding_stage is not None
            and onboarding_stage._base_manager.filter(
                recruitment_id=recruitment, employee_id=me
            ).exists()
        ):
            return True
    if (
        _model("recruitment.InterviewSchedule")
        ._base_manager.filter(candidate_id=candidate, employee_id=me)
        .exists()
    ):
        return True
    onboarding_task = _model("onboarding.OnboardingTask")
    return (
        onboarding_task is not None
        and onboarding_task._base_manager.filter(
            candidates=candidate, employee_id=me
        ).exists()
    )


def _candidate_file(viewer, record):
    return _candidate_record(viewer, record.candidate_id)


def _stage_file(viewer, stage_file):
    return any(
        _candidate_record(viewer, note.candidate_id)
        for note in _holders("recruitment.StageNote", "stage_files", stage_file)
    )


def _resume_pool(viewer, resume):
    if viewer.has_any_perm(
        "recruitment.view_recruitment", "recruitment.view_candidate"
    ):
        return True
    if viewer.employee is None:
        return False
    recruitment = resume.recruitment_id
    return viewer.employee_id in _m2m_ids(recruitment, "recruitment_managers") or (
        _model("recruitment.Stage")
        ._base_manager.filter(
            recruitment_id=recruitment, stage_managers=viewer.employee_id
        )
        .exists()
    )


def _nobody(viewer, record):
    return False


# (model, file field, rule). A file held by several records is served if any
# of them allows it.
RULES = [
    ("expense.ExpenseProof", "file", _expense_proof),
    ("horilla_documents.Document", "document", _document),
    ("master_import.ImportJob", "file", _import_job),
    ("master_import.ImportJob", "error_file", _import_job),
    ("facedetection.EmployeeFaceDetection", "image", _face_image),
    ("employee.DisciplinaryAction", "attachment", _disciplinary),
    ("employee.NoteFiles", "files", _note_file),
    ("payroll.Contract", "contract_document", _contract),
    ("payroll.Reimbursement", "attachment", _reimbursement_record),
    (
        "payroll.ReimbursementMultipleAttachment",
        "attachment",
        _reimbursement_extra_file,
    ),
    ("payroll.ReimbursementFile", "file", _reimbursement_comment_file),
    ("base.BaserequestFile", "file", _shift_or_work_type_file),
    ("attendance.AttendanceRequestFile", "file", _attendance_file),
    ("leave.LeaveRequest", "attachment", _leave_request_record),
    ("leave.LeaveAllocationRequest", "attachment", _leave_allocation_record),
    ("leave.LeaverequestFile", "file", _leave_comment_file),
    ("helpdesk.Attachment", "file", _helpdesk_attachment),
    ("offboarding.OffboardingStageMultipleFile", "attachment", _offboarding_file),
    ("recruitment.Candidate", "resume", _candidate_record),
    ("recruitment.CandidateDocument", "document", _candidate_file),
    ("recruitment.RecruitmentSurveyAnswer", "attachment", _candidate_file),
    ("recruitment.StageFiles", "files", _stage_file),
    ("recruitment.Resume", "file", _resume_pool),
    ("horilla_backup.GoogleDriveBackup", "oauth_credentials_file", _nobody),
]


def _matching_records(path):
    """
    Every (model label, rule, record) whose file field stores exactly ``path``.

    One UNION query over all registered fields, so an image-heavy page costs
    one lookup per file, not one per rule.
    """
    queries = []
    for index, (label, field_name, _rule) in enumerate(RULES):
        model = _model(label)
        if model is None:
            continue
        queries.append(
            model._base_manager.filter(**{field_name: path})
            .order_by()
            .annotate(_rule=Value(index, output_field=IntegerField()))
            .values_list("_rule", "pk")
        )
    if not queries:
        return []
    union = queries[0].union(*queries[1:], all=True) if len(queries) > 1 else queries[0]
    matches = []
    for index, pk in union:
        label, _field_name, rule = RULES[index]
        record = _model(label)._base_manager.filter(pk=pk).first()
        if record is not None:
            matches.append((label, rule, record))
    return matches


def may_download(request, path, user):
    """
    Whether ``user`` (already authenticated) may download ``path``.

    ``user`` is the session user, or the JWT user for the mobile app. True for
    files no private record holds, so pages that show avatars and other shared
    files keep working.
    """
    if any(path.startswith(prefix) for prefix in DENIED_PREFIXES):
        return False
    matches = _matching_records(path)
    if not matches:
        return True
    if any(rule is _nobody for _label, rule, _record in matches):
        return False
    if user.is_superuser:
        return True
    if request.user != user:
        # Horilla's helpers read request.user. Give them the JWT user on a
        # copy, so the error page for this request still renders as before.
        request = copy.copy(request)
        request.user = user
    viewer = _Viewer(request)
    for label, rule, record in matches:
        try:
            if rule(viewer, record):
                return True
        except Exception:
            # A broken relation must never turn into a download.
            logger.exception("Media access rule for %s failed", label)
    logger.info("Refused media file %s to user %s", path, user.pk)
    return False
