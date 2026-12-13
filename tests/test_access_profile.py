from datetime import datetime, timezone
from unittest import TestCase
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.features.users.model import Permission, Role, RolePermission, User, UserRoleAssignment
from app.features.users.router import get_me, get_my_access, get_user, list_users, require_user_view
from app.main import app


class AccessProfileTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        for model in (User, Role, Permission, RolePermission, UserRoleAssignment):
            model.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.user = User(
            company_id=uuid4(), username="admin", email="admin@example.com", hashed_password="secret",
        )
        self.other = User(
            company_id=uuid4(), username="other", email="other@example.com", hashed_password="secret",
        )
        self.db.add_all([self.user, self.other])
        self.db.flush()

        self.admin = self.assign("Administrator", ["dashboard.operations", "user.manage", "user.view"])
        self.assign("Disabled", ["disabled.secret"], status="Inactive")
        self.assign("Other tenant", ["other.secret"], company_id=self.other.company_id)
        self.assign("Area role", ["area.secret", "pickup.view"], scope="AREA")
        self.assign(
            "Mismatched tenant", ["mismatch.secret"],
            company_id=self.user.company_id, role_company_id=self.other.company_id,
        )
        self.db.commit()

    def assign(
        self, role_name, codes, *, status="Active", scope="COMPANY",
        company_id=None, role_company_id=None,
    ):
        company_id = company_id or self.user.company_id
        role = Role(
            company_id=role_company_id or company_id, name=role_name, status=status,
            permissions=[Permission(code=code, name=code, module="Test") for code in codes],
        )
        self.db.add(role)
        self.db.flush()
        assignment = UserRoleAssignment(
            user_id=self.user.id, role_id=role.id, company_id=company_id, scope_type=scope,
            scope_id=uuid4() if scope != "COMPANY" else None,
        )
        self.db.add(assignment)
        return assignment

    def test_profile_includes_permissions_supported_by_the_assignment_scope(self):
        profile = get_me(self.user, self.db)["data"][0]
        self.assertEqual(profile["username"], "admin")
        self.assertNotIn("hashed_password", profile)
        self.assertEqual(profile["permissions"], ["dashboard.operations", "pickup.view", "user.manage", "user.view"])
        self.assertEqual(profile["roles"], ["Administrator", "Area role"])
        self.assertEqual(len(profile["scopes"]), 2)
        self.assertEqual(get_my_access(self.user, self.db)["data"][0]["permissions"], profile["permissions"])

    def test_access_endpoint_is_registered(self):
        self.assertIn("/api/v1/users/me/access", app.openapi()["paths"])

    def test_company_administrator_can_read_only_their_company_users(self):
        deleted = User(
            company_id=self.user.company_id, username="deleted", email="deleted@example.com",
            hashed_password="secret", deleted_at=datetime.now(timezone.utc),
        )
        self.db.add(deleted)
        self.db.flush()

        viewer = require_user_view(self.user, self.db)
        listed = list_users(viewer, self.db)["data"]
        self.assertEqual([account["username"] for account in listed], ["admin"])
        self.assertNotIn("hashed_password", listed[0])
        self.assertEqual(get_user(self.user.id, viewer, self.db)["data"][0]["username"], "admin")
        with self.assertRaises(HTTPException) as context:
            get_user(self.other.id, viewer, self.db)
        self.assertEqual(context.exception.status_code, 404)

    def test_area_scoped_permission_cannot_open_company_user_directory(self):
        area_assignment = self.db.query(UserRoleAssignment).filter_by(scope_type="AREA").one()
        area_assignment.role.permissions.append(
            self.db.query(Permission).filter_by(code="user.view").one()
        )
        self.db.delete(self.admin)
        self.db.flush()
        with self.assertRaises(HTTPException) as context:
            require_user_view(self.user, self.db)
        self.assertEqual(context.exception.status_code, 403)
