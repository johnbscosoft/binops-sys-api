import hashlib
import hmac
import logging
import secrets
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from uuid import UUID

from app.core.config import get_settings
from app.features.sms_alerts.service import (
    SmsProvider,
    send_otp_with_africas_talking,
    send_with_pahappa,
    sms_delivery_configured,
    validate_phone_numbers,
)

settings = get_settings()
logger = logging.getLogger(__name__)


class OtpDeliveryError(RuntimeError):
    pass


@dataclass
class DeliveryResult:
    channels: list[str]


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(challenge_id, otp: str) -> str:
    message = f"{challenge_id}:{otp}".encode("utf-8")
    return hmac.new(
        settings.jwt_secret_key.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def verify_otp(challenge_id, otp: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(challenge_id, otp), stored_hash)


def mask_email(email: str) -> str:
    local, domain = email.split("@", 1)
    visible = local[:2] if len(local) > 2 else local[:1]
    return f"{visible}{'*' * max(2, len(local) - len(visible))}@{domain}"


def normalize_phone_number(phone_number: str) -> str:
    number = "".join(character for character in phone_number if character.isdigit() or character == "+")
    if number.startswith("+"):
        return number
    if number.startswith("00"):
        return f"+{number[2:]}"
    country_code = settings.sms_default_country_code
    if len(number) > 10:
        return f"+{number}"
    if number.startswith("0"):
        return f"{country_code}{number[1:]}"
    return f"{country_code}{number}"


def mask_phone(phone_number: str | None) -> str | None:
    if not phone_number:
        return None
    normalized = normalize_phone_number(phone_number)
    return f"XXXXXX{normalized[-3:]}"


def deliver_otp(
    user,
    otp: str,
    *,
    allow_email: bool = True,
    allow_sms: bool = True,
    sms_provider: SmsProvider = "pahappa",
    actor_username: str | None = None,
) -> DeliveryResult:
    channels: list[str] = []
    errors: list[str] = []

    if allow_email and settings.smtp_host and settings.smtp_from_email:
        try:
            _send_email(user.email, otp)
            channels.append("email")
        except Exception:
            logger.exception("Email OTP delivery failed")
            errors.append("email")

    if (
        allow_sms
        and user.phone_number
        and sms_delivery_configured(sms_provider)
    ):
        try:
            _send_sms(
                user.phone_number, otp, company_id=user.company_id,
                provider=sms_provider, actor_username=actor_username,
            )
            channels.append("sms")
        except Exception:
            logger.warning("OTP SMS submission failed using %s", sms_provider)
            errors.append("sms")

    if not channels:
        enabled_channels = " and ".join(
            channel
            for channel, enabled in (("email", allow_email), ("SMS", allow_sms))
            if enabled
        )
        failed = ", ".join(errors) if errors else enabled_channels
        raise OtpDeliveryError(
            f"OTP delivery is unavailable ({failed}). Check the configured delivery channels."
        )

    return DeliveryResult(channels=channels)


def _send_email(recipient: str, otp: str) -> None:
    message = EmailMessage()
    message["Subject"] = f"{settings.app_name} login verification code"
    message["From"] = settings.smtp_from_email
    message["To"] = recipient
    message.set_content(
        "\n".join(
            [
                f"Your {settings.app_name} verification code is: {otp}",
                "",
                f"This code expires in {settings.otp_expire_minutes} minutes.",
                "Do not share this code with anyone.",
            ]
        )
    )

    if settings.smtp_use_ssl:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
            _smtp_login_and_send(smtp, message)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls()
        _smtp_login_and_send(smtp, message)


def _smtp_login_and_send(smtp, message: EmailMessage) -> None:
    if settings.smtp_username and settings.smtp_password:
        smtp.login(settings.smtp_username, settings.smtp_password)
    smtp.send_message(message)


def _send_sms(
    phone_number: str, otp: str, *, company_id: UUID, provider: SmsProvider = "pahappa",
    actor_username: str | None = None,
) -> None:
    recipients = validate_phone_numbers([normalize_phone_number(phone_number)])
    message = (
        f"Dear User, Your OTP for app Erisa WasteOps Sys is {otp}. "
        f"This code expires in {settings.otp_expire_minutes} mins. "
        "Don't share this code with anyone."
    )
    redacted_message = message.replace(otp, "[redacted]", 1)
    if provider == "africas_talking":
        send_otp_with_africas_talking(
            recipients[0], message, company_id=company_id, redacted_message=redacted_message,
            actor_username=actor_username,
        )
    else:
        send_with_pahappa(
            recipients, message, company_id=company_id, redacted_message=redacted_message,
            actor_username=actor_username,
        )
