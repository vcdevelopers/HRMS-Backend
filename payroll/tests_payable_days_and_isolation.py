import datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from admin_org.models import Organization
from attendance.models import DailyAttendance, Holiday as AttHoliday
from employees.models import Employee
from leaves.models import LeavePolicyConfiguration
from organisation.models import Department, Designation, Entity, Role, Site
from payroll.models import ComponentRule, PayrollRun, SalaryStructure
from payroll.service import PayrollService
from payroll.views import PayrollPreviewAPIView


class PayableDaysAndEntityIsolationTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name="Org Alpha")
        self.org_b = Organization.objects.create(name="Org Beta")

        self.entity_a = Entity.objects.create(
            name="Alpha Entity", code="ALP", organization=self.org_a
        )
        self.entity_b = Entity.objects.create(
            name="Beta Entity", code="BET", organization=self.org_b
        )

        self.site_a = Site.objects.create(
            name="Alpha Site", organization=self.org_a, contact_email="alpha_admin@test.com"
        )
        self.site_b = Site.objects.create(
            name="Beta Site", organization=self.org_b, contact_email="beta_admin@test.com"
        )

        self.dept = Department.objects.create(name="Engineering", entity=self.entity_a)
        self.desg = Designation.objects.create(title="Engineer", department=self.dept)

        self.role_a = Role.objects.create(
            name="Alpha HR",
            code="ALPHA_HR",
            access_scope="Corporate",
            site=self.site_a,
            organization=self.org_a,
            permissions={"Run Payroll": {"view": True, "create": True, "update": True}},
        )

        self.struct = SalaryStructure.objects.create(name="Base Struct", status="Active")
        ComponentRule.objects.create(
            structure=self.struct,
            name="Basic Pay",
            variable_code="BASIC",
            type="Earning",
            calc="% of CTC",
            value=Decimal("100.00"),
            prorate=True,
            effective_from=datetime.date(2026, 1, 1),
        )

        self.user_a = User.objects.create_user(
            username="alpha_admin@test.com", email="alpha_admin@test.com", password="123"
        )
        self.emp_a = Employee.objects.create(
            user=self.user_a,
            code="ALP001",
            first_name="Alice",
            last_name="Alpha",
            email="alpha_admin@test.com",
            status="Active",
            ctc=372000,  # 31,000 / month
            salary_structure=self.struct,
            entity=self.entity_a,
            site=self.site_a,
            organization=self.org_a,
            dynamic_role=self.role_a,
            department=self.dept,
            designation=self.desg,
            doj=datetime.date(2026, 1, 1),
        )

        self.emp_a2 = Employee.objects.create(
            code="ALP002",
            first_name="Zero",
            last_name="Punch",
            email="zero_punch@test.com",
            status="Active",
            ctc=372000,
            salary_structure=self.struct,
            entity=self.entity_a,
            site=self.site_a,
            organization=self.org_a,
            department=self.dept,
            designation=self.desg,
            doj=datetime.date(2026, 1, 1),
        )

        self.user_b = User.objects.create_user(
            username="beta_admin@test.com", email="beta_admin@test.com", password="123"
        )
        self.emp_b = Employee.objects.create(
            user=self.user_b,
            code="BET001",
            first_name="Bob",
            last_name="Beta",
            email="beta_admin@test.com",
            status="Active",
            ctc=372000,
            salary_structure=self.struct,
            entity=self.entity_b,
            site=self.site_b,
            organization=self.org_b,
            doj=datetime.date(2026, 1, 1),
        )

        cfg = LeavePolicyConfiguration.get_settings()
        cfg.is_saturday_working = True
        cfg.is_sunday_working = False
        cfg.save()

    @patch("django.utils.timezone.localdate", return_value=datetime.date(2026, 12, 26))
    def test_payable_days_active_month_present_plus_holidays_and_zero_for_no_punches(self, _mock_today):
        # Create 17 Present punches for Alice in Dec 2026 (non-Sunday, non-Dec 25)
        punched_days = [
            1, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18, 19
        ]
        for day in punched_days:
            DailyAttendance.objects.create(
                employee=self.emp_a,
                entity=self.entity_a,
                site=self.site_a,
                organization=self.org_a,
                attendance_date=datetime.date(2026, 12, day),
                attendance_status="Present",
                is_approved=True,
            )

        # Add Christmas Holiday on Dec 25, 2026
        AttHoliday.objects.create(
            name="Christmas",
            date=datetime.date(2026, 12, 25),
            site=self.site_a,
            status="Active",
        )

        run = PayrollRun(period="2026-12", entity=self.entity_a, status="Draft")
        precomputed = PayrollService._precompute_payroll_data(run)

        # Alice: 17 worked + 3 Sundays (Dec 6, 13, 20 up to Dec 26) + 1 Holiday (Dec 25) = 21 payable days
        ctx_a = PayrollService._get_context_for_employee(self.emp_a, precomputed)
        self.assertEqual(ctx_a["total_days"], Decimal("31"))
        self.assertEqual(ctx_a["actual_present_days"], Decimal("17.0"))
        self.assertEqual(ctx_a["paid_days"], Decimal("21.0"))

        # Zero Punch employee: 0 worked and 0 paid leave => 0 payable days (never 31!)
        ctx_zero = PayrollService._get_context_for_employee(self.emp_a2, precomputed)
        self.assertEqual(ctx_zero["actual_present_days"], Decimal("0.0"))
        self.assertEqual(ctx_zero["paid_days"], Decimal("0.0"))

    @patch("django.utils.timezone.localdate", return_value=datetime.date(2026, 12, 26))
    def test_preview_isolates_entities_to_user_site(self, _mock_today):
        factory = APIRequestFactory()
        view = PayrollPreviewAPIView.as_view()

        # Request with no entity param (simulating __all__)
        req = factory.get("/api/payroll/preview/", {"period": "2026-12"})
        force_authenticate(req, user=self.user_a)
        resp = view(req)

        self.assertEqual(resp.status_code, 200)
        entity_names = [d["entity"] for d in resp.data["data"]]
        self.assertEqual(entity_names, ["Alpha Entity"])
        self.assertNotIn("Beta Entity", entity_names)

        # Request passing Beta Entity ID explicitly must also be blocked/excluded
        req_tampered = factory.get(
            "/api/payroll/preview/",
            {"period": "2026-12", "entity": f"{self.entity_a.id},{self.entity_b.id}"},
        )
        force_authenticate(req_tampered, user=self.user_a)
        resp_tampered = view(req_tampered)

        self.assertEqual(resp_tampered.status_code, 200)
        entity_names_tampered = [d["entity"] for d in resp_tampered.data["data"]]
        self.assertEqual(entity_names_tampered, ["Alpha Entity"])
        self.assertNotIn("Beta Entity", entity_names_tampered)
