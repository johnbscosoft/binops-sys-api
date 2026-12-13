import json
import logging
import re
from datetime import datetime, timezone
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.database import SessionLocal, set_insert_actor
from app.features.sms_alerts.models import SmsDeliveryLog

settings = get_settings()
logger = logging.getLogger(__name__)
SmsProvider = Literal["pahappa", "africas_talking"]
SMS_PROVIDERS: tuple[SmsProvider, ...] = ("pahappa", "africas_talking")


class SmsProviderError(HTTPException):
    def __init__(self, status_code: int, detail: str, response: dict):
        super().__init__(status_code=status_code, detail=detail)
        self.response = response


def sms_delivery_configured(provider: SmsProvider = "pahappa") -> bool:
    if provider == "africas_talking":
        return bool(settings.africas_talking_username and settings.africas_talking_api_key)
    return bool(
        settings.pahappa_sms_endpoint
        and settings.pahappa_sms_username
        and settings.pahappa_sms_api_key
        and settings.pahappa_sms_sender_id
    )


def normalize_phone_number(phone_number: str) -> str:
    number = phone_number.strip().replace(" ", "").replace("-", "")
    if number.startswith("+"):
        number = number[1:]
    if number.startswith("00"):
        number = number[2:]
    if number.startswith("0") and len(number) == 10:
        return f"256{number[1:]}"
    return number


def validate_phone_numbers(phone_numbers: list[str]) -> list[str]:
    numbers = list(dict.fromkeys(normalize_phone_number(number) for number in phone_numbers if number.strip()))
    invalid_numbers = [number for number in numbers if not number.removeprefix("+").isdigit() or not 10 <= len(number.removeprefix("+")) <= 15]
    if invalid_numbers:
        raise HTTPException(status_code=422, detail=f"Invalid phone number: {invalid_numbers[0]}")
    if not numbers:
        raise HTTPException(status_code=422, detail="At least one recipient is required")
    return numbers


def pahappa_request(request_body: dict) -> dict:
    if not settings.pahappa_sms_username or not settings.pahappa_sms_api_key:
        raise HTTPException(status_code=503, detail="Pahappa SMS is not configured. Set PAHAPPA_SMS_USERNAME and PAHAPPA_SMS_API_KEY.")

    request_body["userdata"] = {
        "username": settings.pahappa_sms_username,
        "password": settings.pahappa_sms_api_key,
    }
    outbound_request = Request(
        settings.pahappa_sms_endpoint,
        data=json.dumps(request_body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(outbound_request, timeout=20) as response:
            provider_response = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            provider_error = json.loads(error.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            provider_error = {}
        if not isinstance(provider_error, dict):
            provider_error = {}
        provider_error["http_status"] = error.code
        if error.code < 500:
            detail = provider_error.get("Message") or "Pahappa rejected the request"
            raise SmsProviderError(400, detail, provider_error) from error
        raise SmsProviderError(502, "Pahappa SMS service is unavailable", provider_error) from error
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=502, detail="Pahappa SMS service is unavailable") from error

    if not isinstance(provider_response, dict):
        raise HTTPException(status_code=502, detail="Pahappa returned an invalid response")
    if provider_response.get("Status") != "OK":
        detail = provider_response.get("Message") or "Pahappa rejected the request"
        raise SmsProviderError(400, detail, provider_response)
    return provider_response


def _submit_sms(recipients: list[str], message: str) -> dict:
    if not settings.pahappa_sms_sender_id:
        raise HTTPException(status_code=503, detail="Pahappa SMS sender ID is not configured.")

    request_body = {
        "method": "SendSms",
        "msgdata": [
            {
                "number": recipient,
                "message": message,
                "senderid": settings.pahappa_sms_sender_id,
                "priority": settings.pahappa_sms_priority,
            }
            for recipient in recipients
        ],
    }
    return pahappa_request(request_body)


def _log_sms_attempt(
    company_id: UUID,
    recipients: list[str],
    message: str,
    attempted_at: datetime,
    sent_at: datetime | None,
    provider_response: dict,
    *,
    actor_username: str | None = None,
) -> None:
    try:
        with SessionLocal() as db:
            set_insert_actor(db, actor_username)
            with db.begin():
                db.add_all(
                    SmsDeliveryLog(
                        company_id=company_id,
                        recipient_number=recipient,
                        message=message,
                        attempted_at=attempted_at,
                        sent_at=sent_at,
                        provider_response=provider_response,
                        status="sent" if sent_at is not None else "not_sent",
                    )
                    for recipient in recipients
                )
    except SQLAlchemyError as error:
        # An audit write failure must not cause another SMS attempt or break login.
        logger.error("Failed to record SMS delivery attempt (%s)", type(error).__name__)


def _submit_africas_talking_otp(recipient: str, message: str) -> dict:
    if not sms_delivery_configured("africas_talking"):
        raise HTTPException(status_code=503, detail="Africa's Talking is not configured")

    username = settings.africas_talking_username
    host = "api.sandbox.africastalking.com" if username == "sandbox" else "api.africastalking.com"
    phone = f"+{recipient}"
    data = {"username": username, "to": phone, "message": message, "bulkSMSMode": 1}
    if settings.africas_talking_sender_id:
        data["from"] = settings.africas_talking_sender_id
    request = Request(
        f"https://{host}/version1/messaging",
        data=urlencode(data).encode("ascii"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "apiKey": settings.africas_talking_api_key,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            body = json.loads(response.read())
    except HTTPError as error:
        with error:
            raise SmsProviderError(
                502, "Africa's Talking rejected the SMS request", {"http_status": error.code},
            ) from error
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=502, detail="Africa's Talking SMS is unavailable") from error

    message_data = body.get("SMSMessageData") if isinstance(body, dict) else None
    recipients = message_data.get("Recipients") if isinstance(message_data, dict) else None
    if isinstance(recipients, list):
        for result in recipients:
            if not isinstance(result, dict) or result.get("number") != phone:
                continue
            code = str(result.get("statusCode", ""))
            if not re.fullmatch(r"[0-9]{3}", code):
                break
            details = {"status_code": int(code)}
            message_id = result.get("messageId")
            if isinstance(message_id, str) and re.fullmatch(r"ATXid_[a-zA-Z0-9-]{1,100}", message_id):
                details["message_id"] = message_id
            if details["status_code"] in {100, 101, 102}:
                return details
            raise SmsProviderError(502, "Africa's Talking rejected the SMS recipient", details)
    raise HTTPException(status_code=502, detail="Africa's Talking did not confirm SMS submission")


def send_otp_with_africas_talking(
    recipient: str,
    message: str,
    *,
    company_id: UUID,
    redacted_message: str,
    actor_username: str | None = None,
) -> None:
    attempted_at = datetime.now(timezone.utc)
    response = {"provider": "africas_talking"}
    sent_at = None
    try:
        response.update(_submit_africas_talking_otp(recipient, message))
        sent_at = datetime.now(timezone.utc)
    except SmsProviderError as error:
        response.update(error.response)
        raise
    except HTTPException as error:
        response["error"] = error.detail
        raise
    finally:
        _log_sms_attempt(
            company_id, [recipient], redacted_message, attempted_at, sent_at, response,
            actor_username=actor_username,
        )


def send_with_pahappa(
    recipients: list[str],
    message: str,
    *,
    company_id: UUID,
    redacted_message: str | None = None,
    actor_username: str | None = None,
) -> dict:
    attempted_at = datetime.now(timezone.utc)
    stored_message = message if redacted_message is None else redacted_message
    try:
        provider_response = _submit_sms(recipients, message)
    except HTTPException as error:
        response = {"status_code": error.status_code}
        if redacted_message is None:
            response["detail"] = error.detail
            if isinstance(error, SmsProviderError):
                response["provider"] = error.response
        elif isinstance(error, SmsProviderError) and "http_status" in error.response:
            response["http_status"] = error.response["http_status"]
        _log_sms_attempt(
            company_id, recipients, stored_message, attempted_at, None, response,
            actor_username=actor_username,
        )
        raise

    submitted_at = datetime.now(timezone.utc)
    stored_response = provider_response if redacted_message is None else {
        key: provider_response[key]
        for key in ("Status", "Cost", "MsgFollowUpUniqueCode")
        if key in provider_response
    }
    _log_sms_attempt(
        company_id, recipients, stored_message, attempted_at, submitted_at, stored_response,
        actor_username=actor_username,
    )

    return {
        "provider": "Pahappa Comms API",
        "delivery_status": "Submitted",
        "recipient_count": len(recipients),
        "recipients": recipients,
        "message_preview": message,
        "cost": provider_response.get("Cost"),
        "tracking_code": provider_response.get("MsgFollowUpUniqueCode"),
        "submitted_at": submitted_at,
    }
