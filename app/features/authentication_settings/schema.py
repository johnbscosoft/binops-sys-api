from typing import Literal

from pydantic import BaseModel, model_validator

from app.features.sms_alerts.service import SmsProvider


class AuthenticationSettingsUpdate(BaseModel):
    otp_enabled: bool
    email_otp_enabled: bool
    sms_otp_enabled: bool
    sms_otp_provider: SmsProvider | None = None
    google_location_enabled: bool = False
    location_provider: Literal["MANUAL", "GOOGLE"] = "MANUAL"

    @model_validator(mode="after")
    def validate_delivery_channels(self):
        if self.otp_enabled and not (self.email_otp_enabled or self.sms_otp_enabled):
            raise ValueError("Enable at least one OTP delivery channel")
        return self
