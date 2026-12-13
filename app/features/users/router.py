from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.responses import success_response
from app.core.config import get_settings
from app.database import get_db, set_insert_actor
from app.features.authentication_settings.models import AuthenticationSettings
from app.features.company.service import find_company_by_code_or_404
from app.features.company.models import Company
from app.features.staff.models import Staff
from app.features.sms_alerts.service import SmsProvider, send_with_pahappa, validate_phone_numbers
from app.features.users.model import (
    AuthorizationAuditLog,
    EmailVerificationToken,
    PasswordResetToken,
    Role,
    TwoFactorChallenge,
    User,
    UserRoleAssignment,
    UserSession,
)
from app.features.users.authorization import (
    can_manage_user_credentials,
    ensure_company_default_roles,
    serialize_effective_access,
    user_has_permission,
    user_has_scope,
)
from app.features.users.schema import (
    AssignRoleRequest,
    ChangePasswordRequest,
    DevTokenResponse,
    DeviceType,
    ForgotPasswordRequest,
    LoginRequest,
    LoginType,
    MessageResponse,
    RefreshTokenRequest,
    ResetPasswordRequest,
    RoleCreate,
    RoleRead,
    TokenPair,
    TwoFactorResendRequest,
    TwoFactorVerifyRequest,
    UserAdminCreate,
    UserCreate,
    UserRead,
    UserStatusUpdate,
    UserUpdate,
    VerifyEmailRequest,
)
from app.features.users.security import (
    access_token_expires_at,
    create_jwt_token,
    create_plain_token,
    generate_temporary_password,
    hash_password,
    hash_token,
    now_utc,
    otp_expires_at,
    password_reset_token_expires_at,
    refresh_token_expires_at,
    verification_token_expires_at,
    verify_password,
)
from app.features.users.two_factor import (
    OtpDeliveryError,
    deliver_otp,
    generate_otp,
    hash_otp,
    mask_email,
    mask_phone,
    normalize_phone_number,
    verify_otp,
)

router = APIRouter(tags=["users"])
bearer_scheme = HTTPBearer()
DbSession = Annotated[Session, Depends(get_db)]
settings = get_settings()


def find_user_by_identity(db: Session, *, email: str, username: str | None = None) -> User | None:
    filters = [User.email == email]
    if username:
        filters.append(User.username == username)
    return db.query(User).filter(or_(*filters)).first()


def find_user_or_404(db: Session, user_id: UUID) -> User:
    user = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


def find_company_user_or_404(db: Session, user_id: UUID, company_id: UUID, *, lock: bool = False) -> User:
    query = db.query(User).filter(
        User.id == user_id,
        User.company_id == company_id,
        User.deleted_at.is_(None),
    )
    user = (query.with_for_update().populate_existing() if lock else query).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


def lock_two_factor_challenge(db: Session, challenge_id: UUID) -> TwoFactorChallenge | None:
    user_id = db.query(TwoFactorChallenge.user_id).filter_by(id=challenge_id).scalar()
    if user_id is None:
        return None
    user = db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None or user.deleted_at is not None or not user.is_active:
        return None
    return db.get(TwoFactorChallenge, challenge_id, with_for_update=True, populate_existing=True)


def send_temporary_password(
    recipients: list[str], user: User, temporary_password: str, *, introduction: str,
    actor_username: str | None,
) -> None:
    message = f"{introduction} Username: {user.username}, Password: "
    send_with_pahappa(
        recipients,
        f"{message}{temporary_password}",
        company_id=user.company_id,
        redacted_message=f"{message}[redacted]",
        actor_username=actor_username,
    )


def create_verification_token(db: Session, user: User) -> str:
    plain_token = create_plain_token()
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=hash_token(plain_token),
            expires_at=verification_token_expires_at(),
        )
    )
    return plain_token


def create_session(
    db: Session,
    user: User,
    request: Request,
    *,
    login_type: LoginType | None = None,
    device_type: DeviceType | None = None,
    username: str | None = None,
) -> TokenPair:
    set_insert_actor(db, user.username)
    access_expires_at = access_token_expires_at()
    access_token = create_jwt_token(
        {
            "sub": str(user.id),
            "user_id": str(user.id),
            "company_id": str(user.company_id),
            "email": user.email,
            "is_superuser": user.is_superuser,
            "exp": int(access_expires_at.timestamp()),
            "iat": int(now_utc().timestamp()),
            "jti": create_plain_token(),
        }
    )
    refresh_token = create_plain_token()

    db.add(
        UserSession(
            user_id=user.id,
            username=username if username is not None else user.username,
            login_type=login_type,
            device_type=device_type if login_type == "mobile" else None,
            access_token_hash=hash_token(access_token),
            refresh_token_hash=hash_token(refresh_token),
            expires_at=access_expires_at,
            refresh_expires_at=refresh_token_expires_at(),
            user_agent=request.headers.get("user-agent"),
            ip_address=request.client.host if request.client else None,
        )
    )
    user.last_login_at = now_utc()
    db.commit()

    return TokenPair(
        access_token=access_token,
        refresh_token=refresh_token,
        must_change_password=user.must_change_password,
    )


def create_two_factor_challenge(
    db: Session,
    user: User,
    *,
    allow_email: bool = True,
    allow_sms: bool = True,
    sms_provider: SmsProvider = "pahappa",
    login_type: LoginType | None = None,
    device_type: DeviceType | None = None,
) -> TwoFactorChallenge:
    set_insert_actor(db, user.username)
    now = now_utc()
    db.query(TwoFactorChallenge).filter(
        TwoFactorChallenge.user_id == user.id,
        TwoFactorChallenge.used_at.is_(None),
    ).update({"used_at": now})

    challenge = TwoFactorChallenge(
        user_id=user.id,
        login_type=login_type,
        device_type=device_type if login_type == "mobile" else None,
        otp_hash="pending",
        delivery_channels="pending",
        attempt_count=0,
        max_attempts=settings.otp_max_attempts,
        expires_at=otp_expires_at(),
        last_sent_at=now,
    )
    db.add(challenge)
    db.flush()

    otp = generate_otp()
    challenge.otp_hash = hash_otp(challenge.id, otp)
    try:
        delivery = deliver_otp(
            user,
            otp,
            allow_email=allow_email,
            allow_sms=allow_sms,
            sms_provider=sms_provider,
            actor_username=user.username,
        )
    except OtpDeliveryError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error

    challenge.delivery_channels = ",".join(delivery.channels)
    db.commit()
    db.refresh(challenge)
    return challenge


def two_factor_response(challenge: TwoFactorChallenge) -> dict[str, object]:
    now = now_utc()
    channels = challenge.delivery_channels.split(",")
    return {
        "requires_two_factor": True,
        "challenge_id": challenge.id,
        "masked_email": mask_email(challenge.user.email),
        "masked_phone": mask_phone(challenge.user.phone_number) if "sms" in channels else None,
        "delivery_channels": channels,
        "expires_in_seconds": max(0, int((challenge.expires_at - now).total_seconds())),
        "resend_available_in_seconds": max(
            0,
            settings.otp_resend_cooldown_seconds
            - int((now - challenge.last_sent_at).total_seconds()),
        ),
    }


def get_current_session(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer_scheme)],
    db: DbSession,
) -> UserSession:
    session = (
        db.query(UserSession)
        .filter(
            UserSession.access_token_hash == hash_token(credentials.credentials),
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now_utc(),
        )
        .first()
    )

    if not session or session.user.deleted_at is not None or not session.user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token",
        )

    set_insert_actor(db, session.user.username)
    return session


def get_current_user(
    session: Annotated[UserSession, Depends(get_current_session)],
) -> User:
    if session.user.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Change your temporary password before using WasteOps.",
        )
    return session.user


def require_superuser(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Superuser access required",
        )
    return current_user


def require_permission(permission_code: str):
    def permission_dependency(
        current_user: Annotated[User, Depends(get_current_user)],
        db: DbSession,
    ) -> User:
        if not user_has_permission(db, current_user, permission_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission required: {permission_code}",
            )
        return current_user

    return permission_dependency


def require_any_permission(*permission_codes: str):
    def permission_dependency(
        current_user: Annotated[User, Depends(get_current_user)],
        db: DbSession,
    ) -> User:
        if not any(
            user_has_permission(db, current_user, permission_code)
            for permission_code in permission_codes
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"One of these permissions is required: {', '.join(permission_codes)}",
            )
        return current_user

    return permission_dependency


def require_company_permission(permission_code: str):
    """Require a permission granted at tenant-wide scope for global resources."""
    def permission_dependency(
        current_user: Annotated[User, Depends(get_current_user)],
        db: DbSession,
    ) -> User:
        if not user_has_scope(db, current_user, permission_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Company-scoped permission required: {permission_code}",
            )
        return current_user

    return permission_dependency


def require_any_company_permission(*permission_codes: str):
    def permission_dependency(
        current_user: Annotated[User, Depends(get_current_user)],
        db: DbSession,
    ) -> User:
        if not current_user.is_superuser and not any(
            user_has_scope(db, current_user, permission_code) for permission_code in permission_codes
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"One of these company-wide permissions is required: {', '.join(permission_codes)}",
            )
        return current_user

    return permission_dependency


require_user_view = require_company_permission("user.view")


@router.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register_user(user_data: UserCreate, db: DbSession) -> dict[str, object]:
    company = find_company_by_code_or_404(db, user_data.company_code)

    if find_user_by_identity(db, email=user_data.email, username=user_data.username):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username already exists",
        )

    is_first_company_user = db.query(User).filter(User.company_id == company.id).count() == 0
    user = User(
        company_id=company.id,
        email=user_data.email,
        username=user_data.username,
        hashed_password=hash_password(user_data.password),
        first_name=user_data.first_name,
        last_name=user_data.last_name,
        phone_number=user_data.phone_number,
        avatar_url=user_data.avatar_url,
        is_superuser=is_first_company_user,
    )
    db.add(user)
    db.flush()
    if is_first_company_user:
        administrator = ensure_company_default_roles(db, company.id)["Administrator"]
        db.add(
            UserRoleAssignment(
                user_id=user.id,
                role_id=administrator.id,
                company_id=company.id,
                scope_type="COMPANY",
                assigned_by=user.id,
            )
        )
    verification_token = create_verification_token(db, user)
    db.commit()

    return success_response(
        data={"token": verification_token},
        message="User registered successfully. Verify email before treating the account as trusted.",
    )


@router.post("/auth/login")
def login_user(login: LoginRequest, request: Request, db: DbSession) -> dict[str, object]:
    user = db.query(User).filter(
        User.username == login.username,
        User.deleted_at.is_(None),
    ).with_for_update().first()
    if not user or not verify_password(login.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User is inactive")

    authentication_settings = (
        db.query(AuthenticationSettings)
        .filter(AuthenticationSettings.company_id == user.company_id)
        .first()
    )
    if authentication_settings and not authentication_settings.otp_enabled:
        return success_response(
            create_session(
                db, user, request, login_type=login.login_type, device_type=login.device_type,
            ),
            message="Login successful",
        )

    challenge = create_two_factor_challenge(
        db,
        user,
        login_type=login.login_type,
        device_type=login.device_type,
        allow_email=(
            authentication_settings.email_otp_enabled
            if authentication_settings
            else True
        ),
        allow_sms=(
            authentication_settings.sms_otp_enabled
            if authentication_settings
            else True
        ),
        sms_provider=authentication_settings.sms_otp_provider if authentication_settings else "pahappa",
    )
    return success_response(
        two_factor_response(challenge),
        message="Verification code sent",
    )


@router.post("/auth/2fa/verify")
def verify_two_factor(
    verification: TwoFactorVerifyRequest,
    request: Request,
    db: DbSession,
) -> dict[str, object]:
    challenge = lock_two_factor_challenge(db, verification.challenge_id)
    now = now_utc()
    if not challenge or challenge.used_at is not None or challenge.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code is invalid or expired",
        )
    if challenge.attempt_count >= challenge.max_attempts:
        challenge.used_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect attempts. Sign in again.",
        )

    if not verify_otp(challenge.id, verification.otp, challenge.otp_hash):
        challenge.attempt_count += 1
        remaining_attempts = challenge.max_attempts - challenge.attempt_count
        if remaining_attempts <= 0:
            challenge.used_at = now
        db.commit()
        detail = (
            "Too many incorrect attempts. Sign in again."
            if remaining_attempts <= 0
            else f"Incorrect verification code. {remaining_attempts} attempts remaining."
        )
        raise HTTPException(
            status_code=(
                status.HTTP_429_TOO_MANY_REQUESTS
                if remaining_attempts <= 0
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=detail,
        )

    challenge.used_at = now
    db.flush()
    return success_response(
        create_session(
            db, challenge.user, request,
            login_type=challenge.login_type, device_type=challenge.device_type,
        ),
        message="Two-factor verification successful",
    )


@router.post("/auth/2fa/resend")
def resend_two_factor(
    resend: TwoFactorResendRequest,
    db: DbSession,
) -> dict[str, object]:
    challenge = lock_two_factor_challenge(db, resend.challenge_id)
    now = now_utc()
    if not challenge or challenge.used_at is not None or challenge.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification challenge is invalid or expired. Sign in again.",
        )

    elapsed = int((now - challenge.last_sent_at).total_seconds())
    if elapsed < settings.otp_resend_cooldown_seconds:
        wait_seconds = settings.otp_resend_cooldown_seconds - elapsed
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {wait_seconds} seconds before requesting another code.",
        )

    authentication_settings = (
        db.query(AuthenticationSettings)
        .filter(AuthenticationSettings.company_id == challenge.user.company_id)
        .first()
    )
    if authentication_settings and not authentication_settings.otp_enabled:
        challenge.used_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OTP authentication has been disabled. Sign in again.",
        )

    otp = generate_otp()
    try:
        delivery = deliver_otp(
            challenge.user,
            otp,
            allow_email=(
                authentication_settings.email_otp_enabled
                if authentication_settings
                else True
            ),
            allow_sms=(
                authentication_settings.sms_otp_enabled
                if authentication_settings
                else True
            ),
            sms_provider=authentication_settings.sms_otp_provider if authentication_settings else "pahappa",
            actor_username=challenge.user.username,
        )
    except OtpDeliveryError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error

    challenge.otp_hash = hash_otp(challenge.id, otp)
    challenge.delivery_channels = ",".join(delivery.channels)
    challenge.attempt_count = 0
    challenge.last_sent_at = now
    challenge.expires_at = now + timedelta(minutes=settings.otp_expire_minutes)
    db.commit()
    db.refresh(challenge)
    return success_response(
        two_factor_response(challenge),
        message="A new verification code was sent",
    )


@router.post("/auth/logout")
def logout_user(
    session: Annotated[UserSession, Depends(get_current_session)],
    db: DbSession,
) -> dict[str, object]:
    session.revoked_at = now_utc()
    db.commit()
    return success_response(message="Logged out successfully")


@router.post("/auth/refresh")
def refresh_session(
    refresh_request: RefreshTokenRequest,
    request: Request,
    db: DbSession,
) -> dict[str, object]:
    session = (
        db.query(UserSession)
        .filter(
            UserSession.refresh_token_hash == hash_token(refresh_request.refresh_token),
            UserSession.revoked_at.is_(None),
            UserSession.refresh_expires_at > now_utc(),
        )
        .first()
    )
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    user = db.get(User, session.user_id, with_for_update=True, populate_existing=True)
    db.refresh(session)
    if session.revoked_at is not None or user is None or user.deleted_at is not None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    session.revoked_at = now_utc()
    return success_response(create_session(
        db, user, request, username=session.username,
        login_type=session.login_type, device_type=session.device_type,
    ))


@router.post("/auth/change-password")
def change_password(
    password_data: ChangePasswordRequest,
    session: Annotated[UserSession, Depends(get_current_session)],
    db: DbSession,
) -> dict[str, object]:
    current_user = db.get(User, session.user_id, with_for_update=True, populate_existing=True)
    if not verify_password(password_data.current_password, current_user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is wrong")
    if password_data.current_password == password_data.new_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a different password.")

    current_user.hashed_password = hash_password(password_data.new_password)
    current_user.must_change_password = False
    db.query(UserSession).filter(UserSession.user_id == current_user.id).update(
        {"revoked_at": now_utc()}
    )
    db.commit()
    return success_response(message="Password changed successfully. Please log in again.")


@router.post("/auth/forgot-password")
def forgot_password(request_data: ForgotPasswordRequest, db: DbSession) -> dict[str, object]:
    user = db.query(User).filter(User.email == request_data.email, User.deleted_at.is_(None)).with_for_update().first()
    if not user or user.must_change_password:
        return success_response(message="If the account exists, a reset link has been sent.")

    plain_token = create_plain_token()
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=hash_token(plain_token),
            expires_at=password_reset_token_expires_at(),
        )
    )
    db.commit()
    return success_response(
        data={"token": plain_token},
        message="If the account exists, a reset link has been sent.",
    )


@router.post("/auth/reset-password")
def reset_password(reset_data: ResetPasswordRequest, db: DbSession) -> dict[str, object]:
    reset_token = (
        db.query(PasswordResetToken)
        .filter(
            PasswordResetToken.token_hash == hash_token(reset_data.token),
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > now_utc(),
        )
        .first()
    )
    if not reset_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token")
    user = db.get(User, reset_token.user_id, with_for_update=True, populate_existing=True)
    db.refresh(reset_token)
    if reset_token.used_at is not None or user is None or user.must_change_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token")

    user.hashed_password = hash_password(reset_data.new_password)
    reset_token.used_at = now_utc()
    db.query(UserSession).filter(UserSession.user_id == reset_token.user_id).update(
        {"revoked_at": now_utc()}
    )
    db.commit()
    return success_response(message="Password reset successfully")


@router.post("/auth/verify-email")
def verify_email(verify_data: VerifyEmailRequest, db: DbSession) -> dict[str, object]:
    verification = (
        db.query(EmailVerificationToken)
        .filter(
            EmailVerificationToken.token_hash == hash_token(verify_data.token),
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.expires_at > now_utc(),
        )
        .first()
    )
    if not verification:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid verification token",
        )

    verification.user.is_verified = True
    verification.used_at = now_utc()
    db.commit()
    return success_response(message="Email verified successfully")


@router.post("/auth/resend-verification")
def resend_verification(
    current_user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
) -> dict[str, object]:
    if current_user.is_verified:
        return success_response(message="Email is already verified")

    token = create_verification_token(db, current_user)
    db.commit()
    return success_response(data={"token": token}, message="Verification token created")


@router.get("/users/me")
def get_me(
    current_user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
) -> dict[str, object]:
    user_data = {field: getattr(current_user, field) for field in UserRead.model_fields if field != "roles"}
    user_data.update(serialize_effective_access(db, current_user))
    return success_response(user_data)


@router.get("/users/me/access")
def get_my_access(
    current_user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
) -> dict[str, object]:
    return success_response(serialize_effective_access(db, current_user))


@router.patch("/users/me")
def update_me(
    user_data: UserUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
) -> dict[str, object]:
    updates = user_data.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(current_user, field, value)
    db.commit()
    db.refresh(current_user)
    return success_response(current_user)


@router.get("/users/health")
def users_health_check() -> dict[str, object]:
    return success_response(message="users feature ready")


@router.post("/users", status_code=status.HTTP_201_CREATED)
def admin_create_user(
    user_data: UserAdminCreate,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    if user_data.company_code:
        require_own_company_code(db, current_user, user_data.company_code)
    if user_data.is_superuser and not current_user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a superuser can grant superuser access",
        )
    if find_user_by_identity(db, email=user_data.email, username=user_data.username):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username already exists",
        )

    first_name, last_name, phone_number = user_data.first_name, user_data.last_name, user_data.phone_number
    if user_data.staff_id is not None:
        staff = db.query(Staff).filter_by(
            id=user_data.staff_id, company_id=current_user.company_id,
        ).with_for_update().first()
        if staff is None:
            raise HTTPException(status_code=404, detail="Staff member not found in your company.")
        linked_user = db.query(User.id).filter_by(staff_id=staff.id, deleted_at=None).first()
        if linked_user:
            raise HTTPException(status_code=409, detail="This staff member already has a user account.")
        first_name, last_name, phone_number = staff.first_name, staff.last_name, staff.phone_number

    recipients = validate_phone_numbers([normalize_phone_number(phone_number)])
    temporary_password = generate_temporary_password()
    user = User(
        company_id=current_user.company_id,
        staff_id=user_data.staff_id,
        email=user_data.email,
        username=user_data.username,
        hashed_password=hash_password(temporary_password),
        first_name=first_name,
        last_name=last_name,
        phone_number=phone_number,
        avatar_url=user_data.avatar_url,
        is_active=user_data.is_active,
        is_verified=user_data.is_verified,
        is_superuser=user_data.is_superuser,
        must_change_password=True,
    )
    db.add(user)
    db.flush()
    try:
        send_temporary_password(
            recipients, user, temporary_password,
            introduction="Dear User, Your account has successfully been created on ERISA WasteOps System:",
            actor_username=current_user.username,
        )
    except HTTPException as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The credential SMS could not be sent. The account was not created. Please try again.",
        ) from error
    db.commit()
    db.refresh(user)
    return success_response(user, message="User created and credential SMS submitted for delivery.")


def require_own_company_code(db: Session, user: User, company_code: str) -> None:
    company = db.get(Company, user.company_id)
    if not company or company.company_code != company_code:
        raise HTTPException(status_code=403, detail="Select your own company")


@router.get("/users/employee-options")
def list_user_employee_options(
    company_code: str,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    require_own_company_code(db, current_user, company_code)
    employees = (
        db.query(Staff.id, Staff.first_name, Staff.last_name, Staff.phone_number, Staff.designation)
        .filter(Staff.company_id == current_user.company_id)
        .order_by(Staff.first_name, Staff.last_name, Staff.id)
        .all()
    )
    return success_response([dict(employee._mapping) for employee in employees])


@router.get("/users")
def list_users(
    current_user: Annotated[User, Depends(require_company_permission("user.view"))],
    db: DbSession,
) -> dict[str, object]:
    users = (
        db.query(User)
        .filter(User.company_id == current_user.company_id, User.deleted_at.is_(None))
        .order_by(User.created_at.desc())
        .all()
    )
    return success_response(users)


@router.get("/users/{user_id}")
def get_user(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_company_permission("user.view"))],
    db: DbSession,
) -> dict[str, object]:
    return success_response(find_company_user_or_404(db, user_id, current_user.company_id))


@router.patch("/users/{user_id}")
def update_user(
    user_id: UUID,
    user_data: UserUpdate,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    if not can_manage_user_credentials(db, current_user, user):
        raise HTTPException(403, "You cannot edit a user with higher access.")
    for field, value in user_data.model_dump(exclude_unset=True).items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)
    return success_response(user)


@router.patch("/users/{user_id}/status")
def update_user_status(
    user_id: UUID,
    status_data: UserStatusUpdate,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    if status_data.is_superuser is not None and not current_user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a superuser can change superuser access",
        )
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    if not can_manage_user_credentials(db, current_user, user):
        raise HTTPException(403, "You cannot change the status of a user with higher access.")
    for field, value in status_data.model_dump(exclude_unset=True).items():
        setattr(user, field, value)
    if status_data.is_active is False:
        db.query(UserSession).filter_by(user_id=user.id, revoked_at=None).update({"revoked_at": now_utc()})
    db.commit()
    db.refresh(user)
    return success_response(user)


@router.post("/users/{user_id}/reset-password")
def admin_reset_user_password(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id, lock=True)
    if not can_manage_user_credentials(db, current_user, user):
        raise HTTPException(status_code=403, detail="You cannot reset the password of a user with higher access.")
    if not user.is_active:
        raise HTTPException(status_code=422, detail="Activate the user before resetting their password.")
    if not user.username or not user.phone_number:
        raise HTTPException(status_code=422, detail="Add a username and phone number before resetting this password.")

    recipients = validate_phone_numbers([normalize_phone_number(user.phone_number)])
    temporary_password = generate_temporary_password()
    try:
        send_temporary_password(
            recipients, user, temporary_password,
            introduction="Dear User, Your password has been reset on ERISA WasteOps System:",
            actor_username=current_user.username,
        )
    except HTTPException as error:
        db.rollback()
        raise HTTPException(
            status_code=503, detail="The reset SMS could not be sent. The password was not changed.",
        ) from error

    user.hashed_password = hash_password(temporary_password)
    user.must_change_password = True
    now = now_utc()
    db.query(UserSession).filter_by(user_id=user.id, revoked_at=None).update({"revoked_at": now})
    db.query(TwoFactorChallenge).filter_by(user_id=user.id, used_at=None).update({"used_at": now})
    db.query(PasswordResetToken).filter_by(user_id=user.id, used_at=None).update({"used_at": now})
    db.add(AuthorizationAuditLog(
        company_id=user.company_id,
        actor_user_id=current_user.id,
        action="user.password_reset",
        target_type="user",
        target_id=user.id,
    ))
    db.commit()
    return success_response(message="Password reset. Temporary password submitted for SMS delivery.")


@router.delete("/users/{user_id}")
def soft_delete_user(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    if not can_manage_user_credentials(db, current_user, user):
        raise HTTPException(403, "You cannot delete a user with higher access.")
    user.deleted_at = now_utc()
    user.is_active = False
    db.query(UserSession).filter(UserSession.user_id == user.id).update({"revoked_at": now_utc()})
    db.commit()
    return success_response(message="User deleted successfully")


@router.delete("/users/{user_id}/hard-delete")
def permanently_delete_user(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    db.delete(user)
    db.commit()
    return success_response(message="User permanently deleted")


@router.post("/users/{user_id}/revoke-sessions")
def revoke_user_sessions(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_company_permission("user.manage"))],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    if not can_manage_user_credentials(db, current_user, user):
        raise HTTPException(403, "You cannot revoke sessions for a user with higher access.")
    db.query(UserSession).filter(UserSession.user_id == user.id).update({"revoked_at": now_utc()})
    db.commit()
    return success_response(message="User sessions revoked")


@router.post("/roles", status_code=status.HTTP_201_CREATED)
def create_role(
    role_data: RoleCreate,
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    existing_role = (
        db.query(Role)
        .filter(Role.company_id == current_user.company_id, Role.name == role_data.name)
        .first()
    )
    if existing_role:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Role already exists")

    role = Role(
        company_id=current_user.company_id,
        name=role_data.name,
        description=role_data.description,
    )
    db.add(role)
    db.commit()
    db.refresh(role)
    return success_response(role)


@router.get("/roles")
def list_roles(
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    roles = (
        db.query(Role)
        .filter(Role.company_id == current_user.company_id)
        .order_by(Role.name.asc())
        .all()
    )
    return success_response(roles)


@router.post("/users/{user_id}/roles")
def assign_role(
    user_id: UUID,
    role_data: AssignRoleRequest,
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    user = find_user_or_404(db, user_id)
    if user.company_id != current_user.company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot assign roles to users from another company",
        )

    role = (
        db.query(Role)
        .filter(Role.company_id == current_user.company_id, Role.name == role_data.role_name)
        .first()
    )
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")

    if role not in user.roles:
        user.roles.append(role)
    db.commit()
    db.refresh(user)
    return success_response(user)


@router.get("/users/{user_id}/roles")
def list_user_roles(
    user_id: UUID,
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    return success_response(find_company_user_or_404(db, user_id, current_user.company_id).roles)


@router.delete("/users/{user_id}/roles/{role_name}")
def remove_role(
    user_id: UUID,
    role_name: str,
    current_user: Annotated[User, Depends(require_superuser)],
    db: DbSession,
) -> dict[str, object]:
    user = find_company_user_or_404(db, user_id, current_user.company_id)
    user.roles = [
        role
        for role in user.roles
        if not (role.company_id == current_user.company_id and role.name == role_name)
    ]
    db.commit()
    db.refresh(user)
    return success_response(user)
