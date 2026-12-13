from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.responses import success_response
from app.core.config import get_settings
from app.database import get_db
from app.features.authentication_settings.models import AuthenticationSettings
from app.features.authentication_settings.schema import AuthenticationSettingsUpdate
from app.features.sms_alerts.service import SMS_PROVIDERS, sms_delivery_configured
from app.features.users.model import User
from app.features.users.router import require_any_permission, require_permission

router = APIRouter(prefix="/authentication-settings", tags=["authentication settings"])
DbSession = Annotated[Session, Depends(get_db)]
SettingsView = Annotated[User, Depends(require_permission("settings.view"))]
SettingsManage = Annotated[User, Depends(require_permission("settings.manage"))]
LocationView = Annotated[
    User,
    Depends(require_any_permission("settings.view", "customer.view", "customer.create", "customer.edit")),
]
app_settings = get_settings()


def find_or_create_settings(db: Session, company_id) -> AuthenticationSettings:
    settings = (
        db.query(AuthenticationSettings)
        .filter(AuthenticationSettings.company_id == company_id)
        .first()
    )
    if settings:
        return settings

    settings = AuthenticationSettings(company_id=company_id)
    db.add(settings)
    db.commit()
    db.refresh(settings)
    return settings


def settings_response(settings: AuthenticationSettings) -> dict[str, object]:
    return {
        "id": settings.id,
        "company_id": settings.company_id,
        "otp_enabled": settings.otp_enabled,
        "email_otp_enabled": settings.email_otp_enabled,
        "sms_otp_enabled": settings.sms_otp_enabled,
        "sms_otp_provider": settings.sms_otp_provider,
        "google_location_enabled": settings.google_location_enabled,
        "location_provider": settings.location_provider,
        "email_delivery_configured": bool(
            app_settings.smtp_host and app_settings.smtp_from_email
        ),
        "sms_delivery_configured": sms_delivery_configured(settings.sms_otp_provider),
        "sms_otp_providers_configured": {
            provider: sms_delivery_configured(provider) for provider in SMS_PROVIDERS
        },
        "updated_at": settings.updated_at,
    }


@router.get("")
def get_authentication_settings(
    current_user: SettingsView,
    db: DbSession,
) -> dict[str, object]:
    return success_response(
        settings_response(find_or_create_settings(db, current_user.company_id))
    )


@router.patch("")
def update_authentication_settings(
    settings_data: AuthenticationSettingsUpdate,
    current_user: SettingsManage,
    db: DbSession,
) -> dict[str, object]:
    settings = find_or_create_settings(db, current_user.company_id)
    values = settings_data.model_dump()
    provider = settings_data.sms_otp_provider or settings.sms_otp_provider
    changing_provider = provider != settings.sms_otp_provider
    enabling_sms_otp = (
        settings_data.otp_enabled and settings_data.sms_otp_enabled
        and not (settings.otp_enabled and settings.sms_otp_enabled)
    )
    if (changing_provider or enabling_sms_otp) and not sms_delivery_configured(provider):
        raise HTTPException(status_code=422, detail="The selected SMS OTP provider is not configured on the server.")
    values["sms_otp_provider"] = provider
    values["google_location_enabled"] = values["location_provider"] == "GOOGLE"
    for field, value in values.items():
        setattr(settings, field, value)
    db.commit()
    db.refresh(settings)
    return success_response(
        settings_response(settings),
        message="Authentication settings updated successfully",
    )


@router.get("/location")
def get_location_settings(
    current_user: LocationView,
    db: DbSession,
) -> dict[str, object]:
    settings = find_or_create_settings(db, current_user.company_id)
    return success_response({"location_provider": settings.location_provider})
