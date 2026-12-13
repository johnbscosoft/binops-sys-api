import json
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import HTTPException

from app.core.config import get_settings

settings = get_settings()


def sms_delivery_configured() -> bool:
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
            provider_message = provider_error.get("Message") or "Pahappa rejected the request"
        except (json.JSONDecodeError, UnicodeDecodeError):
            provider_message = "Pahappa rejected the request"
        if error.code < 500:
            raise HTTPException(status_code=400, detail=provider_message) from error
        raise HTTPException(status_code=502, detail="Pahappa SMS service is unavailable") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=502, detail="Pahappa SMS service is unavailable") from error

    if provider_response.get("Status") != "OK":
        raise HTTPException(status_code=400, detail=provider_response.get("Message") or "Pahappa rejected the request")
    return provider_response


def send_with_pahappa(recipients: list[str], message: str) -> dict:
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
    provider_response = pahappa_request(request_body)

    return {
        "provider": "Pahappa Comms API",
        "delivery_status": "Submitted",
        "recipient_count": len(recipients),
        "recipients": recipients,
        "message_preview": message,
        "cost": provider_response.get("Cost"),
        "tracking_code": provider_response.get("MsgFollowUpUniqueCode"),
        "submitted_at": datetime.now(timezone.utc),
    }
