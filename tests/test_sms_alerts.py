import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app.features.sms_alerts import router as sms
from app.features.sms_alerts import service
from app.features.users import two_factor
from app.features.users.router import require_superuser
from app.main import app


class SmsAlertsTests(TestCase):
    def test_sms_routes_require_superuser(self):
        expected = {
            "/api/v1/sms-alerts/balance",
            "/api/v1/sms-alerts/send",
            "/api/v1/sms-alerts/send-bulk",
        }
        routes = {route.path: route for route in app.routes if route.path in expected}
        self.assertEqual(set(routes), expected)
        for route in routes.values():
            self.assertIn(require_superuser, [dependency.call for dependency in route.dependant.dependencies])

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
        ):
            provider = urlopen.return_value.__enter__.return_value
            provider.read.return_value = b'{"Status":"OK","MsgFollowUpUniqueCode":"test-reference"}'
            response = sms.send_bulk_sms(payload, _user=None)

        request = urlopen.call_args.args[0]
        sent = json.loads(request.data)
        self.assertEqual(sent["method"], "SendSms")
        self.assertEqual([message["number"] for message in sent["msgdata"]], [
            "256700000001", "256750000002",
        ])
        self.assertEqual(response["data"][0]["tracking_code"], "test-reference")

    def test_login_otp_uses_pahappa_and_the_erisa_message(self):
        user = SimpleNamespace(phone_number="0700000001")
        with (
            patch.object(service.settings, "pahappa_sms_username", "test-user"),
            patch.object(service.settings, "pahappa_sms_api_key", "test-key"),
            patch.object(service.settings, "pahappa_sms_sender_id", "binops"),
            patch.object(service.settings, "sms_default_country_code", "+256"),
            patch.object(service.settings, "otp_expire_minutes", 5),
            patch.object(service, "urlopen") as urlopen,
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
