from datetime import date, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.api.responses import success_response
from app.database import get_db
from app.features.collection.models import CollectionArea, CollectionRoute
from app.features.customer.models import Customer
from app.features.daily_job.models import DailyJob, TodaysPickup
from app.features.schedule.models import CollectionSchedule
from app.features.users.model import User
from app.features.users.router import get_current_user, require_superuser

router = APIRouter(prefix="/schedules", tags=["schedules"])
Db = Annotated[Session, Depends(get_db)]
Current = Annotated[User, Depends(get_current_user)]
Admin = Annotated[User, Depends(require_superuser)]

WEEKDAYS = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"}
TEMPLATE_STATUS = "Template"


class Payload(BaseModel):
    area_id: UUID
    route_id: UUID
    collection_days: list[str] = Field(min_length=1)
    start_date: date
    end_date: date
    vehicle_id: UUID | None = None
    driver_id: UUID | None = None
    status: str = "Active"
    save_as_template: bool = False

    @model_validator(mode="after")
    def validate_range_and_days(self):
        if self.end_date < self.start_date:
            raise ValueError("End date must be on or after the start date")
        invalid_days = set(self.collection_days) - WEEKDAYS
        if invalid_days:
            raise ValueError(f"Invalid collection day: {sorted(invalid_days)[0]}")
        return self


def serialize(item: CollectionSchedule, db: Session) -> dict:
    area = db.get(CollectionArea, item.area_id)
    route = db.get(CollectionRoute, item.route_id)
    return {
        "id": item.id,
        "schedule_code": item.schedule_code,
        "area_id": item.area_id,
        "area_name": area.name if area else None,
        "route_id": item.route_id,
        "route_name": route.name if route else None,
        "collection_days": item.collection_days.split(","),
        "start_date": item.start_date,
        "end_date": item.end_date,
        "vehicle_id": item.vehicle_id,
        "driver_id": item.driver_id,
        "status": item.status,
        "daily_jobs_count": db.query(DailyJob).filter_by(schedule_id=item.id).count(),
        "created_at": item.created_at,
    }


def next_code(db: Session, company_id: UUID, prefix: str) -> str:
    count = db.query(CollectionSchedule).filter(
        CollectionSchedule.company_id == company_id,
        CollectionSchedule.schedule_code.like(f"{prefix}-%"),
    ).count()
    return f"{prefix}-{count + 1:04d}"


def matching_dates(start: date, end: date, collection_days: set[str]) -> list[date]:
    dates: list[date] = []
    current = start
    while current <= end:
        if current.strftime("%A") in collection_days:
            dates.append(current)
        current += timedelta(days=1)
    return dates


def generate_daily_jobs(db: Session, schedule: CollectionSchedule, company_id: UUID) -> int:
    selected_days = set(schedule.collection_days.split(","))
    dates = matching_dates(schedule.start_date, schedule.end_date, selected_days)
    customers = db.query(Customer).filter_by(
        company_id=company_id,
        collection_route_id=schedule.route_id,
        status="Active",
    ).order_by(Customer.id).all()
    sequence = db.query(DailyJob).filter_by(company_id=company_id).count()
    generated = 0
    for job_date in dates:
        exists = db.query(DailyJob).filter_by(
            company_id=company_id,
            schedule_id=schedule.id,
            job_date=job_date,
        ).first()
        if exists:
            continue
        sequence += 1
        job = DailyJob(
            company_id=company_id,
            job_code=f"JOB-{job_date:%Y%m%d}-{sequence:03d}",
            schedule_id=schedule.id,
            area_id=schedule.area_id,
            route_id=schedule.route_id,
            job_date=job_date,
            vehicle_id=schedule.vehicle_id,
            driver_id=schedule.driver_id,
        )
        db.add(job)
        db.flush()
        for index, customer in enumerate(customers, 1):
            db.add(TodaysPickup(daily_job_id=job.id, customer_id=customer.id, stop_order=index))
        generated += 1
    return generated


@router.get("")
def list_items(user: Current, db: Db):
    items = db.query(CollectionSchedule).filter(
        CollectionSchedule.company_id == user.company_id,
        CollectionSchedule.status != TEMPLATE_STATUS,
    ).order_by(CollectionSchedule.start_date.desc()).all()
    return success_response([serialize(item, db) for item in items])


@router.get("/templates")
def list_templates(user: Current, db: Db):
    items = db.query(CollectionSchedule).filter_by(
        company_id=user.company_id,
        status=TEMPLATE_STATUS,
    ).order_by(CollectionSchedule.created_at.desc()).all()
    return success_response([serialize(item, db) for item in items])


@router.post("")
def create(payload: Payload, user: Admin, db: Db):
    route = db.query(CollectionRoute).filter_by(
        id=payload.route_id,
        company_id=user.company_id,
        area_id=payload.area_id,
    ).first()
    if not route:
        raise HTTPException(422, "Select a route belonging to the selected area")

    dates = matching_dates(payload.start_date, payload.end_date, set(payload.collection_days))
    if not dates:
        raise HTTPException(422, "The selected date range does not contain any selected collection days")

    schedule = CollectionSchedule(
        company_id=user.company_id,
        schedule_code=next_code(db, user.company_id, "SCH"),
        area_id=payload.area_id,
        route_id=payload.route_id,
        collection_days=",".join(payload.collection_days),
        start_date=payload.start_date,
        end_date=payload.end_date,
        vehicle_id=payload.vehicle_id,
        driver_id=payload.driver_id,
        status=payload.status,
    )
    db.add(schedule)
    db.flush()
    generated = generate_daily_jobs(db, schedule, user.company_id)

    if payload.save_as_template:
        db.add(CollectionSchedule(
            company_id=user.company_id,
            schedule_code=next_code(db, user.company_id, "TPL"),
            area_id=payload.area_id,
            route_id=payload.route_id,
            collection_days=",".join(payload.collection_days),
            start_date=payload.start_date,
            end_date=payload.end_date,
            vehicle_id=payload.vehicle_id,
            driver_id=payload.driver_id,
            status=TEMPLATE_STATUS,
        ))

    db.commit()
    db.refresh(schedule)
    return success_response(
        serialize(schedule, db),
        message=f"Schedule created with {generated} daily job(s)",
    )


@router.delete("/{item_id}")
def delete(item_id: UUID, user: Admin, db: Db):
    item = db.query(CollectionSchedule).filter_by(id=item_id, company_id=user.company_id).first()
    if not item:
        raise HTTPException(404, "Schedule not found")
    db.delete(item)
    db.commit()
    return success_response(message="Schedule deleted successfully")
