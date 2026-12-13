from unittest import TestCase
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.features.collection.models import CollectionArea
from app.features.users.model import AuthorizationAuditLog, Permission, Role, RolePermission, User, UserRoleAssignment
from app.features.users.rbac_router import (
    AssignmentPayload, RolePayload, assign_role, create_role, list_assignments, list_permissions,
    list_roles, remove_assignment, update_role,
)
from app.main import app


class RbacRoutesTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        for model in (User, Role, Permission, RolePermission, UserRoleAssignment, AuthorizationAuditLog, CollectionArea):
            model.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        company_id = uuid4()
        self.actor = User(company_id=company_id, username="admin", email="admin@example.com", hashed_password="test")
        self.user = User(company_id=company_id, username="worker", email="worker@example.com", hashed_password="test")
        self.other = User(company_id=uuid4(), username="other", email="other@example.com", hashed_password="test")
        self.permissions = {
            code: Permission(code=code, name=code, module="Test")
            for code in ["role.view", "role.manage", "user.view", "user.manage", "customer.view", "settings.manage"]
        }
        self.admin_role = Role(
            company_id=company_id, name="Administrator",
            permissions=[permission for code, permission in self.permissions.items() if code != "settings.manage"],
        )
        self.other_role = Role(company_id=self.other.company_id, name="Other company")
        self.db.add_all([self.actor, self.user, self.other, self.admin_role, self.other_role, *self.permissions.values()])
        self.db.flush()
        self.db.add(UserRoleAssignment(
            user_id=self.actor.id, role_id=self.admin_role.id, company_id=company_id, scope_type="COMPANY",
        ))
        self.db.commit()

    def test_page_endpoints_are_registered_and_list_permissions_and_company_roles(self):
        paths = app.openapi()["paths"]
        self.assertIn("/api/v1/rbac/permissions", paths)
        self.assertIn("/api/v1/rbac/roles", paths)
        self.assertEqual(
            set(paths["/api/v1/rbac/users/{user_id}/assignments"]),
            {"get", "post"},
        )
        payload = list_permissions(self.actor, self.db)
        self.assertEqual(payload["supported_assignment_scopes"], ["COMPANY", "AREA", "ROUTE"])
        self.assertEqual(len(payload["data"]), len(self.permissions))
        self.assertEqual([role["name"] for role in list_roles(self.actor, self.db)["data"]], ["Administrator"])

    def test_role_and_assignment_lifecycle(self):
        payload = RolePayload(name="Customer viewer", permission_ids=[self.permissions["customer.view"].id])
        role_response = create_role(payload, self.actor, self.db)["data"][0]
        role = self.db.query(Role).filter_by(name=role_response["name"]).one()
        response = assign_role(self.user.id, AssignmentPayload(role_id=role.id), self.actor, self.db)
        assignment = self.db.query(UserRoleAssignment).filter_by(user_id=self.user.id).one()
        self.assertEqual(response["data"][0]["permissions"], ["customer.view"])

        update_role(role.id, payload.model_copy(update={"name": "Viewer"}), self.actor, self.db)
        self.assertEqual(list_assignments(self.user.id, self.actor, self.db)["data"][0]["roles"], ["Viewer"])
        remove_assignment(self.user.id, assignment.id, self.actor, self.db)
        self.assertEqual(list_assignments(self.user.id, self.actor, self.db)["data"][0]["permissions"], [])
        self.assertEqual(self.db.query(AuthorizationAuditLog).count(), 4)

    def test_roles_cannot_grant_outside_company_or_above_actor_permissions(self):
        tests = [
            (404, lambda: assign_role(self.other.id, AssignmentPayload(role_id=self.admin_role.id), self.actor, self.db)),
            (404, lambda: assign_role(self.user.id, AssignmentPayload(role_id=self.other_role.id), self.actor, self.db)),
            (403, lambda: create_role(
                RolePayload(name="Elevated", permission_ids=[self.permissions["settings.manage"].id]), self.actor, self.db,
            )),
            (422, lambda: assign_role(
                self.user.id, AssignmentPayload(role_id=self.admin_role.id, scope_type="AREA", scope_id=uuid4()),
                self.actor, self.db,
            )),
        ]
        for expected_status, operation in tests:
            with self.subTest(expected_status=expected_status), self.assertRaises(HTTPException) as error:
                operation()
            self.assertEqual(error.exception.status_code, expected_status)

    def test_area_assignments_apply_only_to_scope_aware_permissions(self):
        area = CollectionArea(company_id=self.actor.company_id, area_code="AREA-01", name="North")
        self.db.add(area)
        self.db.flush()
        response = assign_role(
            self.user.id, AssignmentPayload(role_id=self.admin_role.id, scope_type="AREA", scope_id=area.id),
            self.actor, self.db,
        )
        self.assertEqual(response["data"][0]["permissions"], ["customer.view"])
