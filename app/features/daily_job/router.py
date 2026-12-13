from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import false
from sqlalchemy.orm import Query, Session

from app.api.responses import success_response
from app.database import get_db
from app.features.collection.models import CollectionArea, CollectionRoute
from app.features.collection_billing.models import CollectionBillingRecord
from app.features.collection_billing.service import (
    COMPLETED_PICKUP_STATUSES,
    MISSED_PICKUP_STATUSES,
    create_collection_billing_record,
    waive_unbilled_collection_record,
)
from app.features.customer.models import Customer
from app.features.daily_job.models import DailyJob, TodaysPickup
from app.features.invoice.models import Invoice, InvoicePayment, InvoiceSettings
from app.features.invoice.service import amount_due_for_company, issue_collection_invoice
from app.features.schedule.models import CollectionSchedule
from app.features.users.model import User
from app.features.users.authorization import permission_scopes, user_has_scope
from app.features.users.router import require_any_permission, require_permission

router = APIRouter(prefix="/daily-jobs", tags=["daily jobs"])
Db = Annotated[Session, Depends(get_db)]
DailyJobView = Annotated[User, Depends(require_permission("daily_job.view"))]
DailyJobGenerate = Annotated[User, Depends(require_permission("daily_job.generate"))]
PickupView = Annotated[User, Depends(require_permission("pickup.view"))]
PickupActionUser = Annotated[
    User,
    Depends(require_any_permission("pickup.complete", "pickup.mark_missed")),
]


class Payload(BaseModel):
    schedule_id: UUID
    job_date: date


def scoped_jobs(query: Query, db: Session, user: User, permission_code: str) -> Query:
    scopes = permission_scopes(db, user, permission_code)
    if any(scope.scope_type == "COMPANY" for scope in scopes):
        return query
    area_ids = [scope.scope_id for scope in scopes if scope.scope_type == "AREA"]
    route_ids = [scope.scope_id for scope in scopes if scope.scope_type == "ROUTE"]
    if not area_ids and not route_ids:
        return query.filter(false())
    return query.filter(
        (DailyJob.area_id.in_(area_ids) if area_ids else false())
        | (DailyJob.route_id.in_(route_ids) if route_ids else false())
    )


class CollectionPaymentInput(BaseModel):
    method: Literal["CASH", "MOBILE_MONEY"]
    provider: Literal["MTN", "AIRTEL"] | None = None
    transaction_reference: str | None = None
    denominations: dict[str, int] = Field(default_factory=dict)


class PickupUpdate(BaseModel):
    bags_issued: int = 0
    status: str
    notes: str | None = None
    before_photo: str | None = None
    after_photo: str | None = None
    collector_latitude: float
    collector_longitude: float
    payment: CollectionPaymentInput | None = None


def next_job_sequence(db: Session, company_id) -> int:
    sequence = 0
    for (job_code,) in db.query(DailyJob.job_code).filter_by(company_id=company_id).all():
        try:
            sequence = max(sequence, int(job_code.rsplit("-", 1)[-1]))
        except (TypeError, ValueError):
            continue
    return sequence


def receipt_data(invoice: Invoice, pickup: TodaysPickup, payment: InvoicePayment | None) -> dict:
    return {
        "receipt_number": invoice.invoice_number,
        "invoice_number": invoice.invoice_number,
        "invoice_id": invoice.id,
        "invoice_status": invoice.status,
        "due_date": invoice.due_date,
        "pickup_id": pickup.id,
        "customer_name": invoice.customer_name,
        "customer_code": invoice.customer_code,
        "customer_location": invoice.billing_address,
        "job_date": invoice.issue_date,
        "bags_collected": pickup.bags_issued,
        "amount_due": invoice.total_amount,
        "currency": invoice.currency,
        "paid": invoice.status == "Paid",
        "payment_method": payment.payment_method if payment else None,
        "mobile_money_provider": payment.mobile_money_provider if payment else None,
        "transaction_reference": payment.transaction_reference if payment else None,
        "cash_denominations": payment.cash_denominations if payment else {},
        "amount_received": payment.amount_received if payment else None,
        "change_given": payment.change_given if payment else None,
    }


def serial(job: DailyJob, db: Session) -> dict:
    return {
        "id": job.id,
        "job_code": job.job_code,
        "schedule_id": job.schedule_id,
        "job_date": job.job_date,
        "area_id": job.area_id,
        "route_id": job.route_id,
        "vehicle_id": job.vehicle_id,
        "driver_id": job.driver_id,
        "status": job.status,
        "todays_pickups_count": db.query(TodaysPickup).filter_by(daily_job_id=job.id).count(),
        "created_at": job.created_at,
    }


@router.get("")
def list_jobs(user: DailyJobView, db: Db):
    query = db.query(DailyJob).filter_by(company_id=user.company_id)
    jobs = scoped_jobs(query, db, user, "daily_job.view").order_by(DailyJob.job_date.desc()).all()
    return success_response([serial(job, db) for job in jobs])


@router.post("")
def generate(payload: Payload, user: DailyJobGenerate, db: Db):
    schedule = db.query(CollectionSchedule).filter_by(
        id=payload.schedule_id,
        company_id=user.company_id,
    ).first()
    if not schedule:
        raise HTTPException(422, "Select a valid schedule")
    if not user_has_scope(
        db, user, "daily_job.generate", area_id=schedule.area_id, route_id=schedule.route_id,
    ):
        raise HTTPException(403, "This schedule is outside your assigned area or route")
    if schedule.status == "Template":
        raise HTTPException(422, "Select an active schedule, not a template")
    if payload.job_date < schedule.start_date or (schedule.end_date and payload.job_date > schedule.end_date):
        raise HTTPException(422, "Job date is outside the schedule date range")
    if payload.job_date.strftime("%A") not in schedule.collection_days.split(","):
        raise HTTPException(422, "Job date is not one of the selected collection days")
    if db.query(DailyJob).filter_by(
        company_id=user.company_id,
        schedule_id=schedule.id,
        job_date=payload.job_date,
    ).first():
        raise HTTPException(409, "A job already exists for this schedule and date")

    job_sequence = next_job_sequence(db, user.company_id)
    job = DailyJob(
        company_id=user.company_id,
        job_code=f"JOB-{payload.job_date:%Y%m%d}-{job_sequence + 1:03d}",
        schedule_id=schedule.id,
        area_id=schedule.area_id,
        route_id=schedule.route_id,
        job_date=payload.job_date,
        vehicle_id=schedule.vehicle_id,
        driver_id=schedule.driver_id,
    )
    db.add(job)
    db.flush()
    customers = db.query(Customer).filter_by(
        company_id=user.company_id,
        collection_route_id=schedule.route_id,
        status="Active",
    ).order_by(Customer.id).all()
    for index, customer in enumerate(customers, start=1):
        db.add(TodaysPickup(daily_job_id=job.id, customer_id=customer.id, stop_order=index))
    db.commit()
    db.refresh(job)
    return success_response(serial(job, db), message="Daily job generated successfully")


def serialize_pickup(pickup, customer, job, area, route, db: Session, company_id) -> dict:
    plan = customer.subscription_plan
    return {
        "id": pickup.id,
        "job_code": job.job_code,
        "job_date": job.job_date,
        "pickup_order": pickup.stop_order,
        "status": pickup.status,
        "notes": pickup.notes,
        "bags_issued": pickup.bags_issued,
        "configured_bags": customer.number_of_bags,
        "subscription_plan": f"{plan.duration} — {plan.pickup_frequency}" if plan else None,
        "amount_due": str(amount_due_for_company(db, company_id, Decimal(plan.amount))) if plan else None,
        "customer_id": customer.id,
        "customer_name": customer.name,
        "customer_code": f"CUST-{customer.id:04d}",
        "phone_number": customer.phone_no,
        "location": customer.location,
        "latitude": customer.latitude,
        "longitude": customer.longitude,
        "route_id": job.route_id,
        "area_code": area.area_code,
        "area_name": area.name,
        "route_code": route.route_code,
        "route_name": route.name,
    }


@router.get("/{job_id}/todays-pickups")
def list_todays_pickups(job_id: UUID, user: PickupView, db: Db):
    job = db.query(DailyJob).filter_by(id=job_id, company_id=user.company_id).first()
    if not job:
        raise HTTPException(404, "Daily job not found")
    if not user_has_scope(
        db,
        user,
        "pickup.view",
        area_id=job.area_id,
        route_id=job.route_id,
    ):
        raise HTTPException(403, "This job is outside your assigned area or route")
    rows = (
        db.query(TodaysPickup, Customer, DailyJob, CollectionArea, CollectionRoute)
        .join(Customer, Customer.id == TodaysPickup.customer_id)
        .join(DailyJob, DailyJob.id == TodaysPickup.daily_job_id)
        .join(CollectionArea, CollectionArea.id == DailyJob.area_id)
        .join(CollectionRoute, CollectionRoute.id == DailyJob.route_id)
        .filter(TodaysPickup.daily_job_id == job.id)
        .order_by(TodaysPickup.stop_order)
        .all()
    )
    return success_response([
        serialize_pickup(pickup, customer, current_job, area, route, db, user.company_id)
        for pickup, customer, current_job, area, route in rows
    ])


@router.get("/pickups/today")
def list_all_todays_pickups(
    user: PickupView,
    db: Db,
    job_date: date | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    route_id: UUID | None = None,
):
    if date_from and date_to and date_to < date_from:
        raise HTTPException(422, "End date must be on or after the start date")
    query = (
        db.query(TodaysPickup, Customer, DailyJob, CollectionArea, CollectionRoute)
        .join(DailyJob, DailyJob.id == TodaysPickup.daily_job_id)
        .join(Customer, Customer.id == TodaysPickup.customer_id)
        .join(CollectionArea, CollectionArea.id == DailyJob.area_id)
        .join(CollectionRoute, CollectionRoute.id == DailyJob.route_id)
        .filter(DailyJob.company_id == user.company_id)
    )
    query = scoped_jobs(query, db, user, "pickup.view")
    if job_date:
        query = query.filter(DailyJob.job_date == job_date)
    elif date_from or date_to:
        if date_from:
            query = query.filter(DailyJob.job_date >= date_from)
        if date_to:
            query = query.filter(DailyJob.job_date <= date_to)
    else:
        query = query.filter(DailyJob.job_date == datetime.now(ZoneInfo("Africa/Kampala")).date())
    if route_id:
        query = query.filter(DailyJob.route_id == route_id)
    rows = query.order_by(DailyJob.job_code, TodaysPickup.stop_order).all()
    return success_response([
        serialize_pickup(pickup, customer, job, area, route, db, user.company_id)
        for pickup, customer, job, area, route in rows
    ])


def create_invoice_payment(
    db: Session,
    invoice: Invoice,
    customer: Customer,
    user: User,
    submitted: CollectionPaymentInput,
) -> InvoicePayment:
    settings = db.query(InvoiceSettings).filter_by(company_id=user.company_id).first()
    allowed_methods = settings.payment_methods if settings else {"cash": True, "mobile_money": True}
    method_key = "cash" if submitted.method == "CASH" else "mobile_money"
    if not allowed_methods.get(method_key, False):
        raise HTTPException(422, "This payment method is disabled in invoice settings")

    due = Decimal(str(invoice.total_amount))
    if submitted.method == "CASH":
        valid_denominations = {"50000", "20000", "10000", "5000", "2000", "1000", "500"}
        if submitted.provider or submitted.transaction_reference:
            raise HTTPException(422, "Cash payments cannot include mobile money details")
        if any(key not in valid_denominations or count < 0 for key, count in submitted.denominations.items()):
            raise HTTPException(422, "Enter valid cash denomination quantities")
        received = sum(int(denomination) * count for denomination, count in submitted.denominations.items())
        if Decimal(received) < due:
            raise HTTPException(422, "Cash received is less than the invoice total")
        provider = None
        reference = None
        denominations = submitted.denominations
    else:
        reference = (submitted.transaction_reference or "").strip()
        if not submitted.provider or not reference:
            raise HTTPException(422, "Select MTN or Airtel and enter the transaction reference")
        if submitted.denominations:
            raise HTTPException(422, "Mobile money payments cannot include cash denominations")
        received = due
        provider = submitted.provider
        denominations = {}

    return InvoicePayment(
        company_id=user.company_id,
        invoice_id=invoice.id,
        customer_id=customer.id,
        payment_method=submitted.method,
        mobile_money_provider=provider,
        transaction_reference=reference,
        cash_denominations=denominations,
        amount_received=received,
        amount_applied=due,
        change_given=Decimal(received) - due,
        currency=invoice.currency,
        received_by=user.email,
    )


@router.put("/todays-pickups/{pickup_id}")
def update_pickup(pickup_id: UUID, payload: PickupUpdate, user: PickupActionUser, db: Db):
    pickup = (
        db.query(TodaysPickup)
        .join(DailyJob, DailyJob.id == TodaysPickup.daily_job_id)
        .filter(TodaysPickup.id == pickup_id, DailyJob.company_id == user.company_id)
        .first()
    )
    if not pickup:
        raise HTTPException(404, "Today’s pickup not found")
    job = db.query(DailyJob).filter_by(id=pickup.daily_job_id).first()
    required_permission = (
        "pickup.complete"
        if payload.status in COMPLETED_PICKUP_STATUSES
        else "pickup.mark_missed"
    )
    if not job or not user_has_scope(
        db,
        user,
        required_permission,
        area_id=job.area_id,
        route_id=job.route_id,
    ):
        raise HTTPException(403, "This pickup is outside your assigned area or route")
    if payload.payment and payload.status not in COMPLETED_PICKUP_STATUSES:
        raise HTTPException(422, "Payment can only be recorded for a completed pickup")
    if payload.payment and not user_has_scope(
        db, user, "payment.record", area_id=job.area_id, route_id=job.route_id,
    ):
        raise HTTPException(403, "You do not have permission to record payment for this pickup")

    pickup.bags_issued = max(0, payload.bags_issued)
    pickup.status = payload.status
    pickup.notes = payload.notes
    pickup.before_photo = payload.before_photo
    pickup.after_photo = payload.after_photo
    pickup.collector_latitude = payload.collector_latitude
    pickup.collector_longitude = payload.collector_longitude
    pickup.completed_at = (
        datetime.now(timezone.utc)
        if payload.status in COMPLETED_PICKUP_STATUSES
        else None
    )

    receipt = None
    if payload.status in COMPLETED_PICKUP_STATUSES:
        billing = create_collection_billing_record(db, pickup, user)
        customer = db.query(Customer).filter_by(
            id=pickup.customer_id,
            company_id=user.company_id,
        ).first()
        if not customer:
            raise HTTPException(422, "Pickup customer could not be invoiced")
        invoice = issue_collection_invoice(db, billing, customer, user)
        payment = db.query(InvoicePayment).filter_by(invoice_id=invoice.id).first()
        if payload.payment and not payment:
            payment = create_invoice_payment(db, invoice, customer, user, payload.payment)
            db.add(payment)
            invoice.status = "Paid"
            invoice.updated_by = user.email
        elif invoice.status == "Draft":
            invoice.status = "Issued"
        receipt = receipt_data(invoice, pickup, payment)
    elif payload.status in MISSED_PICKUP_STATUSES:
        waive_unbilled_collection_record(db, pickup, user)

    db.commit()
    return success_response(data=receipt, message="Pickup updated successfully")


@router.get("/todays-pickups/{pickup_id}/receipt")
def get_pickup_receipt(pickup_id: UUID, user: PickupView, db: Db):
    pickup = (
        db.query(TodaysPickup)
        .join(DailyJob, DailyJob.id == TodaysPickup.daily_job_id)
        .filter(TodaysPickup.id == pickup_id, DailyJob.company_id == user.company_id)
        .first()
    )
    if not pickup:
        raise HTTPException(404, "Today’s pickup not found")
    job = db.query(DailyJob).filter_by(id=pickup.daily_job_id).first()
    if not job or not user_has_scope(
        db,
        user,
        "pickup.view",
        area_id=job.area_id,
        route_id=job.route_id,
    ):
        raise HTTPException(403, "This pickup is outside your assigned area or route")
    billing = db.query(CollectionBillingRecord).filter_by(collection_id=pickup.id).first()
    if not billing or not billing.invoice_id:
        raise HTTPException(404, "Invoice is not available for this pickup")
    invoice = db.query(Invoice).filter_by(
        id=billing.invoice_id,
        company_id=user.company_id,
    ).first()
    if not invoice:
        raise HTTPException(404, "Invoice is not available for this pickup")
    payment = db.query(InvoicePayment).filter_by(invoice_id=invoice.id).first()
    return success_response(data=receipt_data(invoice, pickup, payment), message="Invoice loaded successfully")
