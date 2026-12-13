import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from app.features.users.authorization import (
    effective_permission_codes,
    user_has_permission,
    user_has_scope,
)


def assignment(role_name: str, codes: list[str], scope_type: str = "COMPANY", scope_id=None):
    role = SimpleNamespace(
        id=uuid4(),
        name=role_name,
        permissions=[SimpleNamespace(code=code) for code in codes],
    )
    return SimpleNamespace(
        id=uuid4(),
        role_id=role.id,
        role=role,
        scope_type=scope_type,
        scope_id=scope_id,
    )


class AuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.user = SimpleNamespace(id=uuid4(), company_id=uuid4(), is_superuser=False)
        self.db = SimpleNamespace()

    def test_combines_permissions_from_multiple_roles(self) -> None:
        assignments = [
            assignment("Dispatcher", ["schedule.view", "daily_job.generate"]),
            assignment("Finance", ["invoice.view"]),
        ]
        with patch(
            "app.features.users.authorization.active_assignments",
            return_value=assignments,
        ):
            self.assertEqual(
                effective_permission_codes(self.db, self.user),
                {"schedule.view", "daily_job.generate", "invoice.view"},
            )
            self.assertTrue(user_has_permission(self.db, self.user, "invoice.view"))
            self.assertFalse(user_has_permission(self.db, self.user, "role.manage"))

    def test_route_scope_does_not_grant_another_route(self) -> None:
        permitted_route = uuid4()
        assignments = [
            assignment("Collector", ["pickup.complete"], "ROUTE", permitted_route)
        ]
        with patch(
            "app.features.users.authorization.active_assignments",
            return_value=assignments,
        ):
            self.assertTrue(
                user_has_scope(
                    self.db,
                    self.user,
                    "pickup.complete",
                    route_id=permitted_route,
                )
            )
            self.assertFalse(
                user_has_scope(
                    self.db,
                    self.user,
                    "pickup.complete",
                    route_id=uuid4(),
                )
            )

    def test_company_scope_grants_all_company_resources(self) -> None:
        assignments = [assignment("Operations Manager", ["schedule.edit"])]
        with patch(
            "app.features.users.authorization.active_assignments",
            return_value=assignments,
        ):
            self.assertTrue(
                user_has_scope(
                    self.db,
                    self.user,
                    "schedule.edit",
                    area_id=uuid4(),
                    route_id=uuid4(),
                )
            )


if __name__ == "__main__":
    unittest.main()
