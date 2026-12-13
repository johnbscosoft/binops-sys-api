import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs
from uuid import uuid4

from fastapi import HTTPException

from app.features.sms_alerts import service
from app.features.users.two_factor import deliver_otp


class SmsOtpProviderTests(TestCase):
    def setUp(self):
        self.user = SimpleNamespace(company_id=uuid4(), phone_number="0772123502")
        config = SimpleNamespace(
            africas_talking_username="example-app",
            africas_talking_api_key="test-api-key",
            africas_talking_sender_id="AFRSTKLG",
            sms_default_country_code="+256",
        )
        self.enterContext(patch.object(service, "settings", config))

    def provider_response(self, status_code):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "SMSMessageData": {
                "Message": "Provider response mentioning 654321",
                "Recipients": [{
                    "number": "+256772123502",
                    "statusCode": status_code,
                    "messageId": "ATXid_test-123",
                }],
            },
        }).encode()
        return response

    def test_africas_talking_selected_and_logged_without_otp(self):
        with (
            patch.object(service, "urlopen", return_value=self.provider_response(101)) as send,
            patch.object(service, "_log_sms_attempt") as log,
        ):
            delivery = deliver_otp(self.user, "654321", allow_email=False, sms_provider="africas_talking")

        self.assertEqual(delivery.channels, ["sms"])
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.africastalking.com/version1/messaging")
        self.assertEqual(request.get_header("Apikey"), "test-api-key")
        form = parse_qs(request.data.decode())
        self.assertEqual(form["from"], ["AFRSTKLG"])
        self.assertEqual(form["username"], ["example-app"])
        self.assertEqual(form["to"], ["+256772123502"])
        self.assertEqual(form["bulkSMSMode"], ["1"])
        self.assertIn("654321", form["message"][0])
        company, recipients, message, _, sent_at, response = log.call_args.args
        self.assertEqual((company, recipients), (self.user.company_id, ["256772123502"]))
        self.assertIsNotNone(sent_at)
        self.assertEqual(response, {
            "provider": "africas_talking", "status_code": 101, "message_id": "ATXid_test-123",
        })
        self.assertIn("[redacted]", message)
        self.assertNotIn("654321", message)

    def test_rejected_recipient_logged_as_not_sent(self):
        with (
            patch.object(service, "urlopen", return_value=self.provider_response("402")),
            patch.object(service, "_log_sms_attempt") as log,
            self.assertRaises(HTTPException),
        ):
            service.send_otp_with_africas_talking(
                "256772123502", "OTP 654321", company_id=self.user.company_id, redacted_message="OTP [redacted]",
            )
        self.assertIsNone(log.call_args.args[4])
        self.assertEqual(log.call_args.args[5]["status_code"], 402)
