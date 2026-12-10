"""
protected_media serves a private file only to the people who may see the
record that holds it (base.media_access). Before, any logged-in user could
download any file whose URL they had.

Each test stores a file on disk under a temporary MEDIA_ROOT, points a record
at it, and asks for /media/<path> as different people. A refusal is a 404, the
same answer as for a file that does not exist.
"""

import datetime
import os
import shutil
import tempfile

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from rest_framework_simplejwt.tokens import RefreshToken

from employee.models import EmployeeWorkInformation
from horilla.testkit.factories import (
    make_attendance,
    make_candidate,
    make_company,
    make_contract,
    make_employee,
    make_leave_request,
    make_leave_type,
    make_recruitment,
    make_stage,
    make_user,
)

TODAY = datetime.date.today()


def grant(user, dotted):
    app_label, codename = dotted.split(".")
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label=app_label, codename=codename)
    )


class MediaAccessBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = make_company("Media Co")
        cls.owner_user = make_user("media-owner")
        cls.owner = make_employee(
            company=cls.company, email="media-owner@test.horilla", user=cls.owner_user
        )
        cls.manager_user = make_user("media-manager")
        cls.manager = make_employee(
            company=cls.company,
            email="media-manager@test.horilla",
            user=cls.manager_user,
        )
        cls.stranger_user = make_user("media-stranger")
        cls.stranger = make_employee(
            company=cls.company,
            email="media-stranger@test.horilla",
            user=cls.stranger_user,
        )
        cls.hr_user = make_user("media-hr")
        cls.hr = make_employee(
            company=cls.company, email="media-hr@test.horilla", user=cls.hr_user
        )
        cls.admin_user = make_user("media-admin", is_superuser=True)
        make_employee(
            company=cls.company, email="media-admin@test.horilla", user=cls.admin_user
        )
        EmployeeWorkInformation.objects.filter(employee_id=cls.owner).update(
            reporting_manager_id=cls.manager
        )

    def setUp(self):
        self.client.raise_request_exception = True
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        settings_override = override_settings(MEDIA_ROOT=media_root)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.media_root = media_root

    def make_person(self, username):
        """A signed-in-capable user; Horilla signs out users with no employee."""
        user = make_user(username)
        make_employee(company=self.company, email=f"{username}@test.horilla", user=user)
        return user

    def put(self, name, content=b"private"):
        """Write a file under MEDIA_ROOT and return its stored name."""
        full = os.path.join(self.media_root, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(content)
        return name

    def fetch(self, user, name, **extra):
        self.client.logout()
        if user is not None:
            self.client.force_login(user)
        return self.client.get(f"/media/{name}", **extra)

    def assertServed(self, user, name):
        response = self.fetch(user, name)
        self.assertEqual(
            response.status_code,
            200,
            f"{user} should be able to open {name} ({response.get('Location')})",
        )
        self.assertEqual(b"".join(response.streaming_content), b"private")

    def assertHidden(self, user, name):
        response = self.fetch(user, name)
        self.assertEqual(
            response.status_code, 404, f"{user} must not be able to open {name}"
        )


class ExpenseProofTests(MediaAccessBase):
    def setUp(self):
        super().setUp()
        from expense.models import Expense, ExpenseProof

        expense = Expense.objects.create(
            employee_id=self.owner,
            expense_date=TODAY,
            vendor="Cafe",
            description="Client lunch",
            amount=500,
        )
        self.name = self.put("expense/proofs/receipt.pdf")
        ExpenseProof.objects.create(
            expense=expense, file=self.name, original_name="receipt.pdf"
        )

    def test_owner_and_expense_reviewers_only(self):
        self.assertServed(self.owner_user, self.name)
        self.assertServed(self.admin_user, self.name)
        self.assertHidden(self.stranger_user, self.name)
        # The Expense Log does not show a manager their team's expenses.
        self.assertHidden(self.manager_user, self.name)

    def test_other_spellings_of_the_path_are_judged_as_the_stored_file(self):
        # "a//b" opens the same file as "a/b"; it must not escape the rule.
        for name in ("expense//proofs/receipt.pdf", "expense/proofs//receipt.pdf"):
            with self.subTest(name=name):
                self.assertHidden(self.stranger_user, name)
        self.assertServed(self.owner_user, "expense//proofs/receipt.pdf")

    def test_permission_counts_only_in_the_company_it_was_given_for(self):
        from django.contrib.auth.models import Group

        from base.models import CompanyGroupAssignment

        reviewers = Group.objects.create(name="Expense reviewers (media test)")
        reviewers.permissions.add(
            Permission.objects.get(
                content_type__app_label="expense", codename="view_expense"
            )
        )
        elsewhere = make_company("Elsewhere Co")
        outside_hr = make_user("media-hr-elsewhere")
        make_employee(
            company=elsewhere, email="media-hr-elsewhere@test.horilla", user=outside_hr
        )
        CompanyGroupAssignment.objects.create(
            user=outside_hr, company=elsewhere, group=reviewers
        )
        self.assertHidden(outside_hr, self.name)
        CompanyGroupAssignment.objects.create(
            user=outside_hr, company=self.company, group=reviewers
        )
        session = self.client.session
        session["selected_company"] = "all"
        session.save()
        response = self.client.get(f"/media/{self.name}")
        self.assertEqual(response.status_code, 200)

    def test_view_or_change_expense_permission(self):
        for perm in ("expense.view_expense", "expense.change_expense"):
            with self.subTest(perm=perm):
                user = self.make_person(f"hr-{perm.split('.')[1]}")
                grant(user, perm)
                self.assertServed(user, self.name)


class DocumentTests(MediaAccessBase):
    def setUp(self):
        super().setUp()
        from horilla_documents.models import Document

        self.name = self.put("horilla_documents/document/document/passport.pdf")
        Document.objects.create(
            title="Passport", employee_id=self.owner, document=self.name
        )

    def test_owner_manager_and_permission(self):
        self.assertServed(self.owner_user, self.name)
        self.assertServed(self.manager_user, self.name)
        self.assertHidden(self.stranger_user, self.name)
        grant(self.hr_user, "horilla_documents.view_document")
        self.assertServed(self.hr_user, self.name)

    def test_legacy_path_is_matched_by_record_not_prefix(self):
        """Files copied from v1 keep older folders; the record still guards them."""
        from horilla_documents.models import Document

        legacy = self.put("employee/documents/old-contract.pdf")
        Document.objects.create(title="Old", employee_id=self.owner, document=legacy)
        self.assertServed(self.owner_user, legacy)
        self.assertHidden(self.stranger_user, legacy)


class LeaveTests(MediaAccessBase):
    def setUp(self):
        super().setUp()
        from leave.models import LeaveRequest

        self.leave = make_leave_request(
            employee=self.owner,
            leave_type=make_leave_type(),
            start_date=TODAY,
            end_date=TODAY,
            status="requested",
        )
        self.name = self.put("leave/leaverequest/attachment/medical.pdf")
        LeaveRequest.objects.filter(pk=self.leave.pk).update(attachment=self.name)

    def test_owner_manager_and_permission(self):
        self.assertServed(self.owner_user, self.name)
        self.assertServed(self.manager_user, self.name)
        self.assertHidden(self.stranger_user, self.name)
        grant(self.hr_user, "leave.view_leaverequest")
        self.assertServed(self.hr_user, self.name)

    def test_assigned_approver_can_open(self):
        from leave.models import LeaveApprover

        self.assertHidden(self.stranger_user, self.name)
        LeaveApprover.objects.create(leave_request=self.leave, approver=self.stranger)
        self.assertServed(self.stranger_user, self.name)

    def test_multiple_approval_manager_can_open(self):
        from leave.models import LeaveRequestConditionApproval

        LeaveRequestConditionApproval.objects.create(
            sequence=1, leave_request_id=self.leave, manager_id=self.stranger
        )
        self.assertServed(self.stranger_user, self.name)

    def test_comment_file_follows_the_leave_request(self):
        from leave.models import LeaverequestComment, LeaverequestFile

        name = self.put("leave/leaverequestfile/file/note.pdf")
        comment = LeaverequestComment.objects.create(
            request_id=self.leave, employee_id=self.owner, comment="See attached"
        )
        comment.files.add(LeaverequestFile.objects.create(file=name))
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)


class PayrollFileTests(MediaAccessBase):
    def test_reimbursement_attachment(self):
        from payroll.models.models import Reimbursement

        name = self.put("payroll/reimbursement/attachment/taxi.pdf")
        # bulk_create skips Reimbursement.save(), which creates allowances.
        Reimbursement.objects.bulk_create(
            [
                Reimbursement(
                    title="Taxi",
                    employee_id=self.owner,
                    allowance_on=TODAY,
                    type="reimbursement",
                    attachment=name,
                )
            ]
        )
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)
        grant(self.hr_user, "payroll.view_reimbursement")
        self.assertServed(self.hr_user, name)

    def _reimbursement(self):
        from payroll.models.models import Reimbursement

        [reimbursement] = Reimbursement.objects.bulk_create(
            [
                Reimbursement(
                    title="Hotel",
                    employee_id=self.owner,
                    allowance_on=TODAY,
                    type="reimbursement",
                )
            ]
        )
        return reimbursement

    def test_reimbursement_extra_and_comment_files(self):
        from payroll.models.models import (
            ReimbursementFile,
            ReimbursementMultipleAttachment,
            ReimbursementrequestComment,
        )

        reimbursement = self._reimbursement()
        extra = self.put("payroll/reimbursementmultipleattachment/attachment/b.pdf")
        reimbursement.other_attachments.add(
            ReimbursementMultipleAttachment.objects.create(attachment=extra)
        )
        commented = self.put("payroll/reimbursementfile/file/c.pdf")
        comment = ReimbursementrequestComment.objects.create(
            request_id=reimbursement, employee_id=self.owner, comment="x"
        )
        comment.files.add(ReimbursementFile.objects.create(file=commented))
        for name in (extra, commented):
            with self.subTest(name=name):
                self.assertServed(self.owner_user, name)
                self.assertServed(self.manager_user, name)
                self.assertHidden(self.stranger_user, name)

    def test_contract_document(self):
        from payroll.models.models import Contract

        contract = make_contract(employee=self.owner, start_date=TODAY)
        name = self.put("payroll/contract/contract_document/signed.pdf")
        Contract.objects.filter(pk=contract.pk).update(contract_document=name)
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)


class EmployeeFileTests(MediaAccessBase):
    def test_disciplinary_attachment(self):
        from employee.models import Actiontype, DisciplinaryAction

        name = self.put("employee/disciplinaryaction/attachment/warning.pdf")
        action_type = Actiontype.objects.create(title="Warning", action_type="warning")
        [action] = DisciplinaryAction.objects.bulk_create(
            [
                DisciplinaryAction(
                    action=action_type, description="Late", attachment=name
                )
            ]
        )
        action.employee_id.add(self.owner)
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)

    def test_note_file_is_for_managers_and_hr(self):
        from employee.models import EmployeeNote, NoteFiles

        name = self.put("employee/notefiles/files/review.pdf")
        [note] = EmployeeNote.objects.bulk_create(
            [EmployeeNote(employee_id=self.owner, updated_by=self.hr, description="x")]
        )
        note.note_files.add(NoteFiles.objects.create(files=name))
        self.assertServed(self.manager_user, name)
        self.assertServed(self.hr_user, name)  # wrote the note
        self.assertHidden(self.stranger_user, name)
        # The notes tab is not shown to the employee the note is about.
        self.assertHidden(self.owner_user, name)

    def test_face_image_at_media_root(self):
        from facedetection.models import EmployeeFaceDetection

        name = self.put("face-owner.jpg")
        EmployeeFaceDetection.objects.create(employee_id=self.owner, image=name)
        self.assertServed(self.owner_user, name)
        self.assertHidden(self.stranger_user, name)

    def test_shift_request_comment_file(self):
        from base.models import (
            BaserequestFile,
            EmployeeShift,
            ShiftRequest,
            ShiftRequestComment,
        )

        shift_request = ShiftRequest.objects.create(
            employee_id=self.owner,
            shift_id=EmployeeShift.objects.create(employee_shift="Night"),
            requested_date=TODAY,
            requested_till=TODAY + datetime.timedelta(days=2),
            description="x",
        )
        name = self.put("base/baserequestfile/file/roster.pdf")
        comment = ShiftRequestComment.objects.create(
            request_id=shift_request, employee_id=self.owner, comment="x"
        )
        comment.files.add(BaserequestFile.objects.create(file=name))
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)


class AttendanceFileTests(MediaAccessBase):
    def test_attendance_request_comment_file(self):
        from attendance.models import AttendanceRequestComment, AttendanceRequestFile

        attendance = make_attendance(employee=self.owner, attendance_date=TODAY)
        name = self.put("attendance/attendancerequestfile/file/proof.pdf")
        comment = AttendanceRequestComment.objects.create(
            request_id=attendance, employee_id=self.owner, comment="x"
        )
        comment.files.add(AttendanceRequestFile.objects.create(file=name))
        self.assertServed(self.owner_user, name)
        self.assertServed(self.manager_user, name)
        self.assertHidden(self.stranger_user, name)
        grant(self.hr_user, "attendance.view_attendance")
        self.assertServed(self.hr_user, name)


class ImportAndSecretTests(MediaAccessBase):
    def test_import_file_only_for_its_uploader(self):
        from master_import.models import ImportJob

        name = self.put("master_import/employee/salaries.xlsx")
        ImportJob.objects.create(
            dataset="employee",
            original_name="salaries.xlsx",
            file=name,
            created_by=self.hr_user,
        )
        self.assertServed(self.hr_user, name)
        self.assertServed(self.admin_user, name)
        self.assertHidden(self.stranger_user, name)

    def test_oauth_credentials_never_served(self):
        from horilla_backup.models import GoogleDriveBackup

        name = self.put("gdrive_oauth_credentials_file/client.json")
        GoogleDriveBackup.objects.create(
            gdrive_folder_id="folder", oauth_credentials_file=name
        )
        self.assertHidden(self.admin_user, name)
        orphan = self.put("gdrive_oauth_credentials_file/old-client.json")
        self.assertHidden(self.admin_user, orphan)


class HelpdeskTests(MediaAccessBase):
    def test_ticket_attachment(self):
        from helpdesk.models import Attachment, Ticket, TicketType

        ticket = Ticket.objects.create(
            title="Payslip question",
            employee_id=self.owner,
            ticket_type=TicketType.objects.create(
                title="Payroll", type="complaint", prefix="PAY"
            ),
            description="x",
            priority="low",
            assigning_type="individual",
            raised_on=str(self.hr.pk),
        )
        name = self.put("helpdesk/attachment/file/payslip.pdf")
        Attachment.objects.create(file=name, ticket=ticket)
        self.assertServed(self.owner_user, name)
        self.assertServed(self.hr_user, name)  # the ticket is raised on them
        self.assertHidden(self.stranger_user, name)


class OffboardingTests(MediaAccessBase):
    def test_exit_reason_attachment(self):
        from offboarding.models import (
            ExitReason,
            Offboarding,
            OffboardingEmployee,
            OffboardingStage,
            OffboardingStageMultipleFile,
        )

        offboarding = Offboarding.objects.create(
            title="Exits", description="x", company_id=self.company
        )
        offboarding.managers.add(self.hr)
        stage = OffboardingStage.objects.create(
            title="Notice", type="notice_period", offboarding_id=offboarding
        )
        leaver = OffboardingEmployee.objects.create(
            employee_id=self.owner, stage_id=stage
        )
        name = self.put(
            "offboarding/offboardingstagemultiplefile/attachment/letter.pdf"
        )
        reason = ExitReason.objects.create(
            title="Relocation", description="x", offboarding_employee_id=leaver
        )
        reason.attachments.add(
            OffboardingStageMultipleFile.objects.create(attachment=name)
        )
        self.assertServed(self.owner_user, name)
        self.assertServed(self.hr_user, name)
        self.assertHidden(self.stranger_user, name)

        # Whoever wrote a note on the leaver can open its attachment.
        from offboarding.models import OffboardingNote

        note_file = self.put(
            "offboarding/offboardingstagemultiplefile/attachment/n.pdf"
        )
        [note] = OffboardingNote.objects.bulk_create(
            [
                OffboardingNote(
                    description="Handover", note_by=self.manager, employee_id=leaver
                )
            ]
        )
        note.attachments.add(
            OffboardingStageMultipleFile.objects.create(attachment=note_file)
        )
        self.assertServed(self.manager_user, note_file)
        self.assertHidden(self.stranger_user, note_file)


class RecruitmentTests(MediaAccessBase):
    def test_candidate_resume(self):
        from recruitment.models import Candidate, InterviewSchedule

        recruitment = make_recruitment(company=self.company)
        candidate = make_candidate(recruitment=recruitment, email="cand@test.horilla")
        name = self.put("recruitment/candidate/resume/cv.pdf")
        Candidate.objects.filter(pk=candidate.pk).update(resume=name)
        self.assertHidden(self.stranger_user, name)

        recruitment.recruitment_managers.add(self.hr)
        self.assertServed(self.hr_user, name)

        [interview] = InterviewSchedule.objects.bulk_create(
            [
                InterviewSchedule(
                    candidate_id=candidate,
                    interview_date=TODAY,
                    interview_time=datetime.time(10, 0),
                )
            ]
        )
        interview.employee_id.add(self.manager)
        self.assertServed(self.manager_user, name)

        grant(self.stranger_user, "recruitment.view_candidate")
        self.assertServed(self.stranger_user, name)

    def test_stage_note_survey_and_resume_pool_files(self):
        from recruitment.models import (
            RecruitmentSurveyAnswer,
            Resume,
            StageFiles,
            StageNote,
        )

        recruitment = make_recruitment(company=self.company)
        stage = make_stage(recruitment=recruitment)
        candidate = make_candidate(
            recruitment=recruitment, email="cand2@test.horilla", stage=stage
        )
        stage.stage_managers.add(self.hr)

        stage_file = self.put("recruitment/stagefiles/files/test.pdf")
        [note] = StageNote.objects.bulk_create(
            [StageNote(candidate_id=candidate, stage_id=stage, description="x")]
        )
        note.stage_files.add(StageFiles.objects.create(files=stage_file))

        survey_file = self.put("recruitment_attachment/abc_portfolio.pdf")
        RecruitmentSurveyAnswer.objects.bulk_create(
            [
                RecruitmentSurveyAnswer(
                    candidate_id=candidate,
                    recruitment_id=recruitment,
                    answer_json={},
                    attachment=survey_file,
                )
            ]
        )

        pool_file = self.put("recruitment/resume/file/pool.pdf")
        Resume.objects.create(file=pool_file, recruitment_id=recruitment)

        for name in (stage_file, survey_file, pool_file):
            with self.subTest(name=name):
                self.assertServed(self.hr_user, name)  # stage manager
                self.assertHidden(self.stranger_user, name)


class GeneralRulesTests(MediaAccessBase):
    def test_file_without_private_record_keeps_logged_in_rule(self):
        name = self.put("employee/employee/employee_profile/avatar.png")
        self.assertServed(self.stranger_user, name)

    def test_signed_out_gets_same_answer_for_existing_and_missing(self):
        existing = self.put("horilla_documents/document/document/exists.pdf")
        for name in (existing, "horilla_documents/document/document/missing.pdf"):
            with self.subTest(name=name):
                response = self.fetch(None, name)
                self.assertEqual(response.status_code, 302)
                self.assertIn("login", response["Location"])

    def test_public_icon_served_signed_out(self):
        name = self.put("base/company/icon/logo.png")
        self.assertServed(None, name)

    def test_jwt_follows_the_same_rules(self):
        from horilla_documents.models import Document

        name = self.put("horilla_documents/document/document/id.pdf")
        Document.objects.create(title="ID", employee_id=self.owner, document=name)
        self.client.logout()
        for user, status in ((self.owner_user, 200), (self.stranger_user, 404)):
            with self.subTest(user=user.username):
                token = RefreshToken.for_user(user).access_token
                response = self.client.get(
                    f"/media/{name}", HTTP_AUTHORIZATION=f"Bearer {token}"
                )
                self.assertEqual(response.status_code, status)

    def test_user_without_employee_is_refused_not_crashed(self):
        """Only a JWT can reach the check without an employee record."""
        from django.test import RequestFactory

        from base.media_access import may_download
        from horilla_documents.models import Document

        name = self.put("horilla_documents/document/document/visa.pdf")
        Document.objects.create(title="Visa", employee_id=self.owner, document=name)
        request = RequestFactory().get(f"/media/{name}")
        request.user = make_user("no-employee")
        self.assertFalse(may_download(request, name, request.user))

    def test_one_query_finds_the_records_holding_a_file(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from base.media_access import _matching_records

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(_matching_records("employee/employee/x/avatar.png"), [])
        self.assertEqual(len(queries), 1)

    def test_record_in_another_company_is_still_guarded(self):
        from horilla_documents.models import Document

        other = make_company("Other Co")
        outsider = make_employee(company=other, email="outsider@test.horilla")
        name = self.put("horilla_documents/document/document/outsider.pdf")
        Document.objects.create(title="X", employee_id=outsider, document=name)
        self.assertHidden(self.stranger_user, name)
