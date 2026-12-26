import datetime
from decimal import Decimal
from django.test import TestCase
from django.contrib.auth.models import User
from rest_framework.test import APIRequestFactory, force_authenticate

from admin_org.models import Organization
from attendance.models import DailyAttendance
from employees.models import Employee
from employees.serializers import EmployeeSerializer
from leaves.models import LeavePolicyConfiguration
from organisation.models import Department, Designation, Entity, Role, Site
from payroll.models import (
    ComponentRule,
    EmployeeDisciplinaryMemo,
    Loan,
    PayrollRun,
    Reimbursement,
    SalaryStructure,
)
from payroll.views import PayrollPreviewAPIView


class BankHolderNameAndCalculationBreakdownTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Test Breakdown Org")
        self.entity = Entity.objects.create(
            name="Breakdown Entity", code="BRK", organization=self.org
        )
        self.site = Site.objects.create(
            name="HQ", organization=self.org, contact_email="ceo@breakdown.test"
        )
        self.dept = Department.objects.create(name="Engineering", entity=self.entity)
        self.desg = Designation.objects.create(title="Lead Engineer", department=self.dept)

        self.ceo_role = Role.objects.create(
            name="CEO",
            code="CEO_ROLE",
            access_scope="Corporate",
            site=self.site,
            organization=self.org,
            permissions={
                "Run Payroll": {"view": True, "create": True, "update": True},
                "can_view_confidential_payroll": True,
                "can_run_payroll": True,
            },
        )
        self.hr_role = Role.objects.create(
            name="HR Masked",
            code="HR_MASKED",
            access_scope="Corporate",
            site=self.site,
            organization=self.org,
            permissions={
                "Run Payroll": {"view": True, "create": True},
                "can_view_confidential_payroll": False,
                "can_run_payroll": True,
            },
        )

        self.struct = SalaryStructure.objects.create(name="Breakdown Struct", status="Active")
        ComponentRule.objects.create(
            structure=self.struct,
            name="Basic Pay",
            variable_code="BASIC_PAY",
            type="Earning",
            calc="% of CTC",
            value=Decimal("60.00"),
            formula="monthly_ctc * 0.60",
            prorate=True,
            effective_from=datetime.date(2026, 1, 1),
        )
        ComponentRule.objects.create(
            structure=self.struct,
            name="Special Allowance",
            variable_code="SPECIAL_ALLOWANCE",
            type="Earning",
            calc="Balancing",
            value=Decimal("0.00"),
            formula="0",
            prorate=True,
            effective_from=datetime.date(2026, 1, 1),
        )
        ComponentRule.objects.create(
            structure=self.struct,
            name="Provident Fund",
            variable_code="PF",
            type="Deduction",
            calc="% of Basic",
            value=Decimal("12.00"),
            formula="basic * 0.12",
            is_statutory=True,
            effective_from=datetime.date(2026, 1, 1),
        )

        self.ceo_user = User.objects.create_user(
            username="ceo@breakdown.test", email="ceo@breakdown.test", password="123"
        )
        self.emp = Employee.objects.create(
            user=self.ceo_user,
            code="BRK001",
            first_name="Aarav",
            last_name="Patel",
            email="ceo@breakdown.test",
            status="Active",
            ctc=1200000,
            salary_structure=self.struct,
            entity=self.entity,
            site=self.site,
            organization=self.org,
            dynamic_role=self.ceo_role,
            department=self.dept,
            designation=self.desg,
            doj=datetime.date(2026, 1, 1),
            pf_applicable=True,
            tds_applicable=True,
            pan="ABCDE1234F",
            bank_name="HDFC Bank",
            bank_account_holder_name="Aarav Rameshbhai Patel",
            bank_account="50100012345678",
            ifsc="HDFC0001234",
        )

        self.hr_user = User.objects.create_user(
            username="hr_masked@breakdown.test",
            email="hr_masked@breakdown.test",
            password="123",
        )
        self.hr_emp = Employee.objects.create(
            user=self.hr_user,
            code="BRK002",
            first_name="Maya",
            last_name="Singh",
            email="hr_masked@breakdown.test",
            status="Active",
            ctc=600000,
            salary_structure=self.struct,
            entity=self.entity,
            site=self.site,
            organization=self.org,
            dynamic_role=self.hr_role,
            doj=datetime.date(2026, 1, 1),
        )

        cfg = LeavePolicyConfiguration.get_settings()
        cfg.is_saturday_working = True
        cfg.is_sunday_working = False
        cfg.save()

    def test_bank_account_holder_name_serializer_roundtrip(self):
        ser = EmployeeSerializer(
            instance=self.emp,
            data={"bankAccountHolderName": "Aarav R Patel"},
            partial=True,
        )
        self.assertTrue(ser.is_valid(), ser.errors)
        updated = ser.save()
        self.assertEqual(updated.bank_account_holder_name, "Aarav R Patel")
        out = EmployeeSerializer(updated).data
        self.assertEqual(out["bankAccountHolderName"], "Aarav R Patel")

    def test_preview_calculation_breakdown_reasons_and_masking(self):
        # Record 20 Present days + 1 OT day + Reimbursement + Disciplinary Memo + Loan EMI in Nov 2026 (30 days, 5 Sundays => 25 paid)
        for day in range(2, 22):
            DailyAttendance.objects.create(
                employee=self.emp,
                entity=self.entity,
                site=self.site,
                organization=self.org,
                attendance_date=datetime.date(2026, 11, day),
                attendance_status="Present",
                total_work_hours=Decimal("10.00") if day == 2 else Decimal("8.00"),
                overtime_hours=Decimal("2.00") if day == 2 else Decimal("0.00"),
                is_approved=True,
            )

        Reimbursement.objects.create(
            employee=self.emp,
            title="Travel Claim",
            amount=Decimal("2500.00"),
            status="Approved",
        )
        EmployeeDisciplinaryMemo.objects.create(
            employee=self.emp,
            entity=self.entity,
            infraction_reason="Late Leave Notice",
            amount=Decimal("750.00"),
            status="PENDING",
            is_active=True,
        )
        loan = Loan.objects.create(
            employee=self.emp,
            type="Emergency Loan",
            amount=Decimal("20000.00"),
            outstanding=Decimal("20000.00"),
            tenure=4,
            emi=Decimal("5000.00"),
            start_period="2026-11",
            status="Active",
        )
        loan.generate_schedule("2026-11")

        factory = APIRequestFactory()
        view = PayrollPreviewAPIView.as_view()

        # 1. Confidential user sees full numbers + reasons + bank account holder name
        req = factory.get("/api/payroll/preview/", {"period": "2026-11"})
        force_authenticate(req, user=self.ceo_user)
        resp = view(req)
        self.assertEqual(resp.status_code, 200)
        row = next(r for r in resp.data["data"][0]["employee_details"] if r["id"] == self.emp.id)
        self.assertEqual(row["bankAccountHolderName"], "Aarav Rameshbhai Patel")
        bd = row["calculationBreakdown"]
        self.assertIsNotNone(bd)
        self.assertGreater(len(bd["baseEarnings"]), 0)
        self.assertTrue(any("Reimbursement" in a["name"] for a in bd["additions"]))
        self.assertTrue(any("Overtime" in a["name"] for a in bd["additions"]))
        self.assertTrue(
            any("Disciplinary Memo" in d["name"] and "Late Leave Notice" in d["reason"] for d in bd["deductions"])
        )
        self.assertTrue(any("Loan EMI" in d["name"] for d in bd["deductions"]))
        self.assertIsNotNone(bd["summary"]["netPay"])

        # 2. Non-confidential user sees reasons/counts, with monetary values masked as None
        req_masked = factory.get("/api/payroll/preview/", {"period": "2026-11"})
        force_authenticate(req_masked, user=self.hr_user)
        resp_masked = view(req_masked)
        self.assertEqual(resp_masked.status_code, 200)
        row_m = next(r for r in resp_masked.data["data"][0]["employee_details"] if r["id"] == self.emp.id)
        bd_m = row_m["calculationBreakdown"]
        self.assertIsNone(bd_m["summary"]["netPay"])
        self.assertTrue(
            any("Disciplinary Memo" in d["name"] and d["amount"] is None for d in bd_m["deductions"])
        )
