from types import SimpleNamespace
from unittest import TestCase
from uuid import UUID

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.features.users.router import get_me, get_my_access
from app.main import app


class AccessProfileTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.connection.driver_connection.executescript("""
                CREATE TABLE roles (id TEXT, company_id TEXT, name TEXT, status TEXT);
                CREATE TABLE permissions (id TEXT, code TEXT);
                CREATE TABLE role_permissions (role_id TEXT, permission_id TEXT);
                CREATE TABLE user_role_assignments (
                    id TEXT, user_id TEXT, role_id TEXT, company_id TEXT,
                    scope_type TEXT, scope_id TEXT
                );
                INSERT INTO roles VALUES
                    ('admin', '00000000000000000000000000000002', 'Administrator', 'Active'),
                    ('disabled', '00000000000000000000000000000002', 'Disabled', 'Inactive'),
                    ('other', '00000000000000000000000000000003', 'Other tenant', 'Active'),
                    ('area', '00000000000000000000000000000002', 'Area role', 'Active');
                INSERT INTO permissions VALUES
                    ('dashboard', 'dashboard.operations'), ('user', 'user.manage'),
                    ('other', 'other.secret'), ('disabled', 'disabled.secret'),
                    ('area', 'area.secret');
                INSERT INTO role_permissions VALUES
                    ('admin', 'dashboard'), ('admin', 'user'), ('other', 'other'),
                    ('disabled', 'disabled'), ('area', 'area');
                INSERT INTO user_role_assignments VALUES
                    ('1', '00000000000000000000000000000001', 'admin',
                          '00000000000000000000000000000002', 'COMPANY', NULL),
                    ('2', '00000000000000000000000000000001', 'other',
                          '00000000000000000000000000000003', 'COMPANY', NULL),
                    ('3', '00000000000000000000000000000001', 'disabled',
                          '00000000000000000000000000000002', 'COMPANY', NULL),
                    ('4', '00000000000000000000000000000001', 'area',
                          '00000000000000000000000000000002', 'AREA', 'area'),
                    ('5', '00000000000000000000000000000001', 'other',
                          '00000000000000000000000000000002', 'COMPANY', NULL);
            """)

        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.user = SimpleNamespace(
            id=UUID(int=1), company_id=UUID(int=2), username="admin",
            is_superuser=False, hashed_password="secret",
        )

    def test_profile_includes_only_company_wide_permissions(self):
        profile = get_me(self.user, self.db)["data"][0]
        self.assertEqual(profile["username"], "admin")
        self.assertNotIn("hashed_password", profile)
        self.assertEqual(profile["permissions"], ["dashboard.operations", "user.manage"])
        self.assertEqual(profile["roles"], ["Administrator", "Area role"])
        self.assertEqual(len(profile["scopes"]), 2)
        self.assertEqual(
            get_my_access(self.user, self.db)["data"][0]["permissions"],
            profile["permissions"],
        )

    def test_access_endpoint_is_registered(self):
        self.assertIn("/api/v1/users/me/access", app.openapi()["paths"])
