from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.features.authentication_settings.models import AuthenticationSettings
from app.features.users.model import AuthorizationAuditLog, PasswordResetToken, TwoFactorChallenge, User, UserSession
from app.features.users.router import (
    admin_create_user, admin_reset_user_password, change_password, get_current_session, get_current_user, login_user,
    refresh_session, verify_two_factor,
)
from app.features.users.schema import (
    ChangePasswordRequest, LoginRequest, RefreshTokenRequest, TwoFactorVerifyRequest, UserAdminCreate,
)
from app.features.users.security import hash_password, verify_password
from app.main import app


class LoginTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        User.__table__.create(engine)
        UserSession.__table__.create(engine)
        TwoFactorChallenge.__table__.create(engine)
        PasswordResetToken.__table__.create(engine)
        AuthorizationAuditLog.__table__.create(engine)
        AuthenticationSettings.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        company_id = uuid4()
        self.user = User(
            company_id=company_id, username="jane.doe",
            email="jane.doe@binopsug.com", hashed_password="test-hash",
        )
        self.settings = AuthenticationSettings(company_id=company_id, otp_enabled=False)
        self.db.add_all([self.user, self.settings])
        self.db.flush()
        self.request = Request({"type": "http", "app": app, "headers": []})

    def test_username_login_uses_existing_session_flow(self):
        login = LoginRequest(username=" jane.doe ", password="test-password", login_type="web")
        with patch("app.features.users.router.verify_password", return_value=True):
            response = login_user(login, self.request, self.db)

        self.assertTrue(response["data"][0]["access_token"])
        session = self.db.query(UserSession).one()
        self.assertEqual(session.username, "jane.doe")
        self.assertEqual(session.login_type, "web")
        self.assertIsNone(session.device_type)

        self.db.info.clear()
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=response["data"][0]["access_token"])
        self.assertEqual(get_current_session(credentials, self.db).id, session.id)
        self.assertEqual(self.db.info["wasteops.added_by"], "jane.doe")

    def test_mobile_metadata_survives_two_factor_and_refresh(self):
        self.settings.otp_enabled = True
        self.settings.sms_otp_provider = "africas_talking"
        self.db.flush()
        login = LoginRequest(
            username="jane.doe", password="test-password", login_type="mobile", device_type="ios",
        )
        delivery = SimpleNamespace(channels=["sms"])
        # SQLite returns timestamps without timezone information.
        sqlite_now = datetime.now(timezone.utc).replace(tzinfo=None)
        with (
            patch("app.features.users.router.verify_password", return_value=True),
            patch("app.features.users.router.now_utc", return_value=sqlite_now),
            patch("app.features.users.router.deliver_otp", return_value=delivery) as send,
            patch("app.features.users.router.generate_otp", return_value="123456"),
        ):
            response = login_user(login, self.request, self.db)
            self.assertEqual(send.call_args.kwargs["sms_provider"], "africas_talking")
            self.assertEqual(self.db.query(UserSession).count(), 0)
            verification = TwoFactorVerifyRequest(
                challenge_id=response["data"][0]["challenge_id"], otp="123456",
            )
            tokens = verify_two_factor(verification, self.request, self.db)["data"][0]

        self.user.username = "jane.updated"
        self.db.flush()
        refresh_session(
            RefreshTokenRequest(refresh_token=tokens["refresh_token"]), self.request, self.db,
        )
        for session in self.db.query(UserSession).all():
            self.assertEqual(
                (session.username, session.login_type, session.device_type),
                ("jane.doe", "mobile", "ios"),
            )
        self.assertEqual(self.db.query(UserSession).count(), 2)

    def test_email_in_username_field_does_not_match_email(self):
        login = LoginRequest(username=self.user.email, password="test-password")
        with self.assertRaises(HTTPException) as error:
            login_user(login, self.request, self.db)

        self.assertEqual(error.exception.status_code, 401)

    def test_email_only_request_is_rejected(self):
        with self.assertRaises(ValidationError):
            LoginRequest.model_validate({"email": self.user.email, "password": "test"})

    def test_empty_identifier_is_rejected(self):
        with self.assertRaises(ValidationError):
            LoginRequest(username=" ", password="test")

    def test_admin_created_user_must_change_sms_password(self):
        payload = UserAdminCreate(
            username="new.user", email="new.user@binopsug.com", phone_number="256700000001",
        )
        with patch("app.features.users.router.send_with_pahappa") as send:
            account = admin_create_user(payload, self.user, self.db)["data"][0]
        recipients, message = send.call_args.args
        password = message.split("Password: ")[1]
        self.assertRegex(password, r"^[A-Za-z0-9]{6}$")
        self.assertEqual(recipients, ["256700000001"])
        self.assertIn("Username: new.user", message)
        self.assertNotIn(password, send.call_args.kwargs["redacted_message"])
        self.assertNotIn(password, str(account))

        tokens = login_user(LoginRequest(username=payload.username, password=password), self.request, self.db)
        self.assertTrue(tokens["data"][0]["must_change_password"])
        session = self.db.query(UserSession).one()
        with self.assertRaises(HTTPException) as error:
            get_current_user(session)
        self.assertEqual(error.exception.status_code, 403)

        change_password(
            ChangePasswordRequest(current_password=password, new_password="MyNewPass8"),
            session,
            self.db,
        )
        self.assertIsNotNone(session.revoked_at)
        self.assertFalse(get_current_user(session).must_change_password)
        self.assertFalse(verify_password(password, session.user.hashed_password))
        tokens = login_user(
            LoginRequest(username=payload.username, password="MyNewPass8"), self.request, self.db,
        )
        self.assertFalse(tokens["data"][0]["must_change_password"])

    def test_sms_failure_rolls_back_account_creation(self):
        payload = UserAdminCreate(
            username="new.user", email="new.user@binopsug.com", phone_number="256700000001",
        )
        rejected = HTTPException(status_code=400, detail="Provider rejected submission")
        with patch("app.features.users.router.send_with_pahappa", side_effect=rejected):
            with self.assertRaises(HTTPException) as error:
                admin_create_user(payload, self.user, self.db)
        self.assertEqual(error.exception.status_code, 503)
        self.assertIsNone(self.db.query(User).filter_by(username=payload.username).first())

    def test_new_password_requires_length_number_and_both_cases(self):
        for password in ("Aa1", "Abcdefgh", "abcdefg1", "ABCDEFG1"):
            with self.subTest(password=password), self.assertRaises(ValidationError):
                ChangePasswordRequest(current_password="old", new_password=password)

    def test_admin_reset_sends_temporary_password_and_revokes_existing_access(self):
        previous_password = "ExistingPassword1"
        self.user.hashed_password = hash_password(previous_password)
        self.user.phone_number = "256700000001"
        self.db.flush()
        login_user(LoginRequest(username=self.user.username, password=previous_password), self.request, self.db)
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        challenge = TwoFactorChallenge(
            user_id=self.user.id, otp_hash="test", delivery_channels="sms", expires_at=expires_at,
            last_sent_at=datetime.now(timezone.utc),
        )
        token = PasswordResetToken(user_id=self.user.id, token_hash="test", expires_at=expires_at)
        self.db.add_all([challenge, token])
        self.db.flush()

        with patch("app.features.users.router.send_with_pahappa") as send:
            response = admin_reset_user_password(self.user.id, self.user, self.db)

        temporary_password = send.call_args.args[1].split("Password: ")[1]
        self.assertRegex(temporary_password, r"^[A-Za-z0-9]{6}$")
        self.assertTrue(self.user.must_change_password)
        self.assertTrue(verify_password(temporary_password, self.user.hashed_password))
        self.assertFalse(verify_password(previous_password, self.user.hashed_password))
        self.assertNotIn(temporary_password, str(response))
        self.assertNotIn(temporary_password, send.call_args.kwargs["redacted_message"])
        self.assertIsNotNone(self.db.query(UserSession).one().revoked_at)
        self.assertIsNotNone(challenge.used_at)
        self.assertIsNotNone(token.used_at)
        self.assertEqual(self.db.query(AuthorizationAuditLog).one().action, "user.password_reset")

    def test_failed_admin_reset_preserves_password(self):
        self.user.phone_number = "256700000001"
        self.db.commit()
        with patch("app.features.users.router.send_with_pahappa", side_effect=HTTPException(502)):
            with self.assertRaises(HTTPException) as error:
                admin_reset_user_password(self.user.id, self.user, self.db)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.user.hashed_password, "test-hash")
        self.assertFalse(self.user.must_change_password)

    def test_admin_reset_requires_phone_number(self):
        with patch("app.features.users.router.send_with_pahappa") as send:
            with self.assertRaises(HTTPException) as error:
                admin_reset_user_password(self.user.id, self.user, self.db)
        self.assertEqual(error.exception.status_code, 422)
        send.assert_not_called()
