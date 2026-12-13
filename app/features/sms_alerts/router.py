from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.responses import success_response
from app.features.sms_alerts.schema import BulkSmsPayload, SingleSmsPayload
from app.features.sms_alerts.service import pahappa_request, send_with_pahappa, validate_phone_numbers
from app.features.users.model import User
from app.features.users.router import require_superuser

router = APIRouter(prefix="/sms-alerts", tags=["SMS alerts"])
SmsOperator = Annotated[User, Depends(require_superuser)]


@router.get("/balance")
def get_sms_balance(_user: SmsOperator):
    provider_response = pahappa_request({"method": "Balance"})
    return success_response(
        {
            "balance": provider_response.get("Balance"),
            "wallet_type": "Local",
            "provider": "Pahappa Comms API",
            "retrieved_at": datetime.now(timezone.utc),
        },
        message="Pahappa SMS balance retrieved successfully",
    )


@router.post("/send")
def send_single_sms(payload: SingleSmsPayload, _user: SmsOperator):
    recipients = validate_phone_numbers([payload.phone_number])
    return success_response(send_with_pahappa(recipients, payload.message.strip()), message="SMS submitted to Pahappa")


@router.post("/send-bulk")
def send_bulk_sms(payload: BulkSmsPayload, _user: SmsOperator):
    recipients = validate_phone_numbers(payload.phone_numbers)
    return success_response(send_with_pahappa(recipients, payload.message.strip()), message=f"{len(recipients)} SMS messages submitted to Pahappa")
