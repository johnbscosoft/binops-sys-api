from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.responses import success_response
from app.database import get_db
from app.features.staff.models import Staff
from app.features.staff.schema import StaffCreatePayload, StaffPayload
from app.features.users.authorization import can_manage_user_credentials, user_has_scope
from app.features.users.model import TwoFactorChallenge, User
from app.features.users.router import require_permission
from app.features.users.security import now_utc

router = APIRouter(prefix="/staff", tags=["staff"])
DbSession = Annotated[Session, Depends(get_db)]
StaffView = Annotated[User, Depends(require_permission("staff.view"))]
StaffManage = Annotated[User, Depends(require_permission("staff.manage"))]


def staff_or_404(db: Session, staff_id: UUID, company_id: UUID, *, lock: bool = False) -> Staff:
    query = db.query(Staff).filter(Staff.id == staff_id, Staff.company_id == company_id)
    item = (query.with_for_update() if lock else query).first()
    if not item:
        raise HTTPException(status_code=404, detail="Staff member not found")
    return item


def duplicate_phone(db: Session, phone_number: str | None, company_id: UUID, exclude_staff_id: UUID | None = None) -> Staff | None:
    if not phone_number:
        return None
    phone_numbers = [phone_number]
    if len(phone_number) == 12 and phone_number.startswith("256"):
        phone_numbers.append(f"0{phone_number[3:]}")
    elif len(phone_number) == 10 and phone_number.startswith("0"):
        phone_numbers.append(f"256{phone_number[1:]}")
    query = db.query(Staff).filter(Staff.company_id == company_id, Staff.phone_number.in_(phone_numbers))
    if exclude_staff_id:
        query = query.filter(Staff.id != exclude_staff_id)
    return query.first()


def serialize(item: Staff) -> dict:
    return {key: getattr(item, key) for key in (
        "id", "company_id", "first_name", "last_name", "employment_date", "designation", "phone_number", "nin", "residence", "permit_number",
        "permit_expiry_date", "date_of_birth", "gender", "attachment_name", "attachment_data", "status", "created_at", "updated_at",
    )}


@router.get("")
def list_staff(current_user: StaffView, db: DbSession):
    items = db.query(Staff).filter(Staff.company_id == current_user.company_id).order_by(Staff.first_name, Staff.last_name).all()
    return success_response([serialize(item) for item in items])


@router.get("/drivers")
def list_drivers(current_user: StaffView, db: DbSession):
    items = db.query(Staff).filter(Staff.company_id == current_user.company_id, func.lower(Staff.designation) == "driver", Staff.status == "Active").order_by(Staff.first_name, Staff.last_name).all()
    return success_response([serialize(item) for item in items])


@router.post("", status_code=status.HTTP_201_CREATED)
def create_staff(payload: StaffCreatePayload, current_user: StaffManage, db: DbSession):
    try:
        if duplicate_phone(db, payload.phone_number, current_user.company_id):
            raise HTTPException(status_code=409, detail="A staff member with this phone number already exists")
        item = Staff(company_id=current_user.company_id, **payload.model_dump())
        db.add(item)
        db.commit()
        db.refresh(item)
        return success_response(serialize(item), message="Staff member created successfully")
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=500, detail="Staff member could not be saved. Please try again.")


@router.put("/{staff_id}")
def update_staff(staff_id: UUID, payload: StaffPayload, current_user: StaffManage, db: DbSession):
    item = staff_or_404(db, staff_id, current_user.company_id, lock=True)
    if duplicate_phone(db, payload.phone_number, current_user.company_id, item.id):
        raise HTTPException(status_code=409, detail="A staff member with this phone number already exists")
    user = db.query(User).filter_by(
        staff_id=item.id, company_id=item.company_id, deleted_at=None,
    ).with_for_update().first()
    if user is not None:
        if user.phone_number != payload.phone_number:
            if not user_has_scope(db, current_user, "user.manage") or not can_manage_user_credentials(
                db, current_user, user,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="You do not have permission to change the linked user's sign-in phone number.",
                )
            user.phone_number = payload.phone_number
            db.query(TwoFactorChallenge).filter_by(user_id=user.id, used_at=None).update({"used_at": now_utc()})
        user.first_name = payload.first_name
        user.last_name = payload.last_name

    for field, value in payload.model_dump().items():
        setattr(item, field, value)
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="This phone number is already in use.") from error
    db.refresh(item)
    return success_response(serialize(item), message="Staff member updated successfully")


@router.delete("/{staff_id}")
def delete_staff(staff_id: UUID, current_user: StaffManage, db: DbSession):
    item = staff_or_404(db, staff_id, current_user.company_id)
    db.delete(item); db.commit()
    return success_response(message="Staff member deleted successfully")
