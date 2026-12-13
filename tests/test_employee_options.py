from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.features.company.models import Company
from app.features.staff.models import Staff
from app.features.staff.router import update_staff
from app.features.staff.schema import StaffPayload
from app.features.users.model import TwoFactorChallenge, User
from app.features.users.router import admin_create_user, list_user_employee_options
from app.features.users.schema import UserAdminCreate
from app.main import app


class EmployeeOptionsTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Company.__table__.create(engine)
        Staff.__table__.create(engine)
        User.__table__.create(engine)
        TwoFactorChallenge.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.company = Company(
            name="First company", company_code="C000001",
            email="first@example.test", phone_number="123", contact_person="Contact",
        )
        self.other = Company(
            name="Second company", company_code="C000002",
            email="second@example.test", phone_number="456", contact_person="Contact",
        )
        self.db.add_all([self.company, self.other])
        self.db.flush()
        self.user = SimpleNamespace(
            id=uuid4(), company_id=self.company.id, is_superuser=True, username="company.admin",
        )

    def test_returns_only_employee_prefill_fields_from_selected_company(self):
        self.db.add_all([
            Staff(company_id=self.company.id, first_name="Alex", last_name="Demo",
                  phone_number="0700000001", designation="Driver", nin="Private"),
            Staff(company_id=self.other.id, first_name="Casey", last_name="Demo",
                  phone_number="0700000002", designation="Driver"),
        ])
        self.db.flush()

        response = list_user_employee_options(self.company.company_code, self.user, self.db)

        self.assertEqual(len(response["data"]), 1)
        employee = response["data"][0]
        self.assertEqual(employee["first_name"], "Alex")
        self.assertEqual(employee["phone_number"], "0700000001")
        self.assertEqual(set(employee), {"id", "first_name", "last_name", "phone_number", "designation"})

    def test_rejects_other_company(self):
        with self.assertRaises(HTTPException) as error:
            list_user_employee_options(self.other.company_code, self.user, self.db)

        self.assertEqual(error.exception.status_code, 403)

    def test_employee_user_uses_staff_details_and_follows_staff_edits(self):
        staff = Staff(
            company_id=self.company.id, first_name="Alex", last_name="Demo",
            phone_number="256700000001", designation="Driver",
        )
        self.db.add(staff)
        self.db.flush()
        payload = UserAdminCreate(
            username="alex.demo", email="alex@example.com", staff_id=staff.id,
            first_name="Out of date", last_name="Out of date", phone_number="256700000002",
        )
        with patch("app.features.users.router.send_with_pahappa") as send:
            admin_create_user(payload, self.user, self.db)
        user = self.db.query(User).one()
        self.assertEqual((user.staff_id, user.first_name, user.last_name, user.phone_number), (
            staff.id, "Alex", "Demo", "256700000001",
        ))
        self.assertEqual(send.call_args.args[0], ["256700000001"])

        edited = StaffPayload(
            first_name="Alexis", last_name="Newname", phone_number="256700000003",
            designation="Driver", status="Inactive",
        )
        update_staff(staff.id, edited, self.user, self.db)
        self.assertEqual((user.first_name, user.last_name, user.phone_number), (
            "Alexis", "Newname", "256700000003",
        ))
        self.assertEqual(user.username, "alex.demo")
        self.assertTrue(user.is_active)

    def test_cannot_change_linked_phone_without_user_management_permission(self):
        staff = Staff(
            company_id=self.company.id, first_name="Alex", last_name="Demo",
            phone_number="256700000001", designation="Driver",
        )
        self.db.add(staff)
        self.db.flush()
        user = User(
            company_id=self.company.id, staff_id=staff.id, email="alex@example.com",
            first_name=staff.first_name, phone_number=staff.phone_number, hashed_password="test",
        )
        self.db.add(user)
        self.db.flush()
        edited = StaffPayload(
            first_name="Alexis", last_name="Demo", phone_number="256700000003", designation="Driver",
        )
        with patch("app.features.staff.router.user_has_scope", return_value=False):
            with self.assertRaises(HTTPException) as error:
                update_staff(staff.id, edited, self.user, self.db)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual((staff.first_name, user.phone_number), ("Alex", "256700000001"))
