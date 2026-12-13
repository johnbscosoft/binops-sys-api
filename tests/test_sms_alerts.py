import json
from types import SimpleNamespace
from typing import get_args
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from app.features.sms_alerts import router as sms
from app.features.sms_alerts import service
from app.features.users import two_factor
from app.main import app


class SmsAlertsTests(TestCase):
    def test_sms_routes_require_company_wide_notification_permission(self):
        expected = {
            "/api/v1/sms-alerts/balance",
            "/api/v1/sms-alerts/send",
            "/api/v1/sms-alerts/send-bulk",
        }
        self.assertTrue(expected <= set(app.openapi()["paths"]))
        guard = get_args(sms.SmsOperator)[1].dependency
        user, db = SimpleNamespace(is_superuser=False), object()
        with patch("app.features.users.router.user_has_scope", return_value=False) as authorized:
            with self.assertRaises(HTTPException) as denied:
                guard(user, db)
            self.assertEqual(denied.exception.status_code, 403)
            authorized.assert_called_once_with(db, user, "notification.send")
            authorized.return_value = True
            self.assertIs(guard(user, db), user)

    def test_bulk_sms_normalizes_recipients_and_uses_pahappa_payload(self):
        payload = sms.BulkSmsPayload(
            phone_numbers=["0700000001", "+256700000001", "0750000002"],
            message="Collection reminder",
        )
        with (
            patch.object(service.settings, "pahappa_sms_username", "test-user"),
            patch.object(service.settings, "pahappa_sms_api_key", "test-key"),
            patch.object(service.settings, "pahappa_sms_sender_id", "binops"),
            patch.object(service, "urlopen") as urlopen,
            patch.object(service, "_log_sms_attempt") as logged,
        ):
            provider = urlopen.return_value.__enter__.return_value
            provider.read.return_value = b'{"Status":"OK","MsgFollowUpUniqueCode":"test-reference"}'
            response = sms.send_bulk_sms(payload, user=SimpleNamespace(company_id=uuid4(), username="dispatcher"))

        request = urlopen.call_args.args[0]
        sent = json.loads(request.data)
        self.assertEqual(sent["method"], "SendSms")
        self.assertEqual([message["number"] for message in sent["msgdata"]], [
            "256700000001", "256750000002",
        ])
        self.assertEqual(response["data"][0]["tracking_code"], "test-reference")
        self.assertEqual(logged.call_args.kwargs["actor_username"], "dispatcher")

    def test_login_otp_uses_pahappa_and_the_erisa_message(self):
        user = SimpleNamespace(phone_number="0700000001", company_id=uuid4())
        with (
            patch.object(service.settings, "pahappa_sms_username", "test-user"),
            patch.object(service.settings, "pahappa_sms_api_key", "test-key"),
            patch.object(service.settings, "pahappa_sms_sender_id", "binops"),
            patch.object(service.settings, "sms_default_country_code", "+256"),
            patch.object(service.settings, "otp_expire_minutes", 5),
            patch.object(service, "urlopen") as urlopen,
            patch.object(service, "_log_sms_attempt") as logged,
        ):
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"Status":"OK"}'
            result = two_factor.deliver_otp(user, "003456", allow_email=False)

        self.assertEqual(result.channels, ["sms"])
        message = json.loads(urlopen.call_args.args[0].data)["msgdata"][0]
        self.assertEqual(message["number"], "256700000001")
        self.assertEqual(
            message["message"],
            "Dear User, Your OTP for app Erisa WasteOps Sys is 003456. "
            "This code expires in 5 mins. Don't share this code with anyone.",
        )
        self.assertNotIn("003456", logged.call_args.args[2])

    def test_otp_fails_when_sms_delivery_is_unavailable(self):
        user = SimpleNamespace(phone_number="0700000001")
        with (
            patch.object(service.settings, "pahappa_sms_api_key", None),
            patch.object(service, "urlopen") as urlopen,
            self.assertRaises(two_factor.OtpDeliveryError),
        ):
            two_factor.deliver_otp(user, "003456", allow_email=False)

        urlopen.assert_not_called()
        self.assertEqual(two_factor.mask_phone("0700000345"), "XXXXXX345")
