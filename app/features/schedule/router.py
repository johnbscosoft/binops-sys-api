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
from app.features.users.authorization import permission_scopes, user_has_scope
from app.features.users.router import require_permission

router = APIRouter(prefix="/schedules", tags=["schedules"])
Db = Annotated[Session, Depends(get_db)]
ScheduleView = Annotated[User, Depends(require_permission("schedule.view"))]
ScheduleCreate = Annotated[User, Depends(require_permission("schedule.create"))]
ScheduleEdit = Annotated[User, Depends(require_permission("schedule.edit"))]
ScheduleDelete = Annotated[User, Depends(require_permission("schedule.delete"))]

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
    sequence = 0
    rows = db.query(CollectionSchedule.schedule_code).filter(
        CollectionSchedule.company_id == company_id,
        CollectionSchedule.schedule_code.like(f"{prefix}-%"),
    ).all()
    for (schedule_code,) in rows:
        try:
            sequence = max(sequence, int(schedule_code.rsplit("-", 1)[-1]))
        except (TypeError, ValueError):
            continue
    return f"{prefix}-{sequence + 1:04d}"


def matching_dates(start: date, end: date, collection_days: set[str]) -> list[date]:
    dates: list[date] = []
    current = start
    while current <= end:
        if current.strftime("%A") in collection_days:
            dates.append(current)
        current += timedelta(days=1)
    return dates


def next_job_sequence(db: Session, company_id: UUID) -> int:
    sequence = 0
    for (job_code,) in db.query(DailyJob.job_code).filter_by(company_id=company_id).all():
        try:
            sequence = max(sequence, int(job_code.rsplit("-", 1)[-1]))
        except (TypeError, ValueError):
            continue
    return sequence


def route_customers(db: Session, company_id: UUID, route_id: UUID) -> list[Customer]:
    return db.query(Customer).filter_by(
        company_id=company_id,
        collection_route_id=route_id,
        status="Active",
    ).order_by(Customer.id).all()


def add_pickups(db: Session, job: DailyJob, customers: list[Customer]) -> None:
    for index, customer in enumerate(customers, 1):
        db.add(TodaysPickup(daily_job_id=job.id, customer_id=customer.id, stop_order=index))


def generate_daily_jobs(db: Session, schedule: CollectionSchedule, company_id: UUID) -> int:
    selected_days = set(schedule.collection_days.split(","))
    dates = matching_dates(schedule.start_date, schedule.end_date, selected_days)
    customers = route_customers(db, company_id, schedule.route_id)
    sequence = next_job_sequence(db, company_id)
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
        add_pickups(db, job, customers)
        generated += 1
    return generated


def reconcile_daily_jobs(db: Session, schedule: CollectionSchedule, company_id: UUID) -> tuple[int, int, int]:
    """Apply an edited schedule to untouched jobs without rewriting collection history."""
    target_dates = set(matching_dates(
        schedule.start_date,
        schedule.end_date,
        set(schedule.collection_days.split(",")),
    ))
    customers = route_customers(db, company_id, schedule.route_id)
    jobs = db.query(DailyJob).filter_by(
        company_id=company_id,
        schedule_id=schedule.id,
    ).all()
    updated = 0
    removed = 0
    for job in jobs:
        pickups = db.query(TodaysPickup).filter_by(daily_job_id=job.id).all()
        if any(pickup.status != "Pending" for pickup in pickups):
            continue
        if job.job_date not in target_dates:
            db.delete(job)
            removed += 1
            continue
        route_changed = job.route_id != schedule.route_id
        job.area_id = schedule.area_id
        job.route_id = schedule.route_id
        job.vehicle_id = schedule.vehicle_id
        job.driver_id = schedule.driver_id
        if route_changed:
            for pickup in pickups:
                db.delete(pickup)
            db.flush()
            add_pickups(db, job, customers)
        updated += 1
    db.flush()
    generated = generate_daily_jobs(db, schedule, company_id)
    return generated, updated, removed


@router.get("")
def list_items(user: ScheduleView, db: Db):
    query = db.query(CollectionSchedule).filter(
        CollectionSchedule.company_id == user.company_id,
        CollectionSchedule.status != TEMPLATE_STATUS,
    )
    scopes = permission_scopes(db, user, "schedule.view")
    if not any(scope.scope_type == "COMPANY" for scope in scopes):
        area_ids = [scope.scope_id for scope in scopes if scope.scope_type == "AREA"]
        route_ids = [scope.scope_id for scope in scopes if scope.scope_type == "ROUTE"]
        query = query.filter(
            CollectionSchedule.area_id.in_(area_ids)
            | CollectionSchedule.route_id.in_(route_ids)
        )
    items = query.order_by(CollectionSchedule.start_date.desc()).all()
    return success_response([serialize(item, db) for item in items])


@router.get("/templates")
def list_templates(user: ScheduleView, db: Db):
    query = db.query(CollectionSchedule).filter_by(
        company_id=user.company_id,
        status=TEMPLATE_STATUS,
    )
    scopes = permission_scopes(db, user, "schedule.view")
    if not any(scope.scope_type == "COMPANY" for scope in scopes):
        area_ids = [scope.scope_id for scope in scopes if scope.scope_type == "AREA"]
        route_ids = [scope.scope_id for scope in scopes if scope.scope_type == "ROUTE"]
        query = query.filter(
            CollectionSchedule.area_id.in_(area_ids)
            | CollectionSchedule.route_id.in_(route_ids)
        )
    items = query.order_by(CollectionSchedule.created_at.desc()).all()
    return success_response([serialize(item, db) for item in items])


@router.post("")
def create(payload: Payload, user: ScheduleCreate, db: Db):
    if not user_has_scope(
        db,
        user,
        "schedule.create",
        area_id=payload.area_id,
        route_id=payload.route_id,
    ):
        raise HTTPException(403, "This schedule is outside your assigned area or route")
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


@router.put("/{item_id}")
def update(item_id: UUID, payload: Payload, user: ScheduleEdit, db: Db):
    schedule = db.query(CollectionSchedule).filter(
        CollectionSchedule.id == item_id,
        CollectionSchedule.company_id == user.company_id,
        CollectionSchedule.status != TEMPLATE_STATUS,
    ).first()
    if not schedule:
        raise HTTPException(404, "Schedule not found")
    if not user_has_scope(
        db, user, "schedule.edit", area_id=schedule.area_id, route_id=schedule.route_id,
    ):
        raise HTTPException(403, "This schedule is outside your assigned area or route")
    if not user_has_scope(
        db,
        user,
        "schedule.edit",
        area_id=payload.area_id,
        route_id=payload.route_id,
    ):
        raise HTTPException(403, "This schedule is outside your assigned area or route")
    route = db.query(CollectionRoute).filter_by(
        id=payload.route_id,
        company_id=user.company_id,
        area_id=payload.area_id,
    ).first()
    if not route:
        raise HTTPException(422, "Select a route belonging to the selected area")
    if not matching_dates(payload.start_date, payload.end_date, set(payload.collection_days)):
        raise HTTPException(422, "The selected date range does not contain any selected collection days")

    schedule.area_id = payload.area_id
    schedule.route_id = payload.route_id
    schedule.collection_days = ",".join(payload.collection_days)
    schedule.start_date = payload.start_date
    schedule.end_date = payload.end_date
    schedule.vehicle_id = payload.vehicle_id
    schedule.driver_id = payload.driver_id
    schedule.status = payload.status
    generated, updated, removed = reconcile_daily_jobs(db, schedule, user.company_id)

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
        message=(
            f"Schedule updated: {generated} job(s) created, "
            f"{updated} untouched job(s) updated, and {removed} obsolete job(s) removed"
        ),
    )


@router.delete("/{item_id}")
def delete(item_id: UUID, user: ScheduleDelete, db: Db):
    item = db.query(CollectionSchedule).filter_by(id=item_id, company_id=user.company_id).first()
    if not item:
        raise HTTPException(404, "Schedule not found")
    if not user_has_scope(
        db,
        user,
        "schedule.delete",
        area_id=item.area_id,
        route_id=item.route_id,
    ):
        raise HTTPException(403, "This schedule is outside your assigned area or route")
    db.delete(item)
    db.commit()
    return success_response(message="Schedule deleted successfully")
