from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from app.features.collection_billing.models import CollectionBillingRecord
from app.features.customer.models import Customer
from app.features.invoice.models import Invoice, InvoiceLine, InvoiceNumberSequence, InvoiceSettings
from app.features.users.model import User

MONEY = Decimal("0.01")


def invoice_settings_for_company(db: Session, company_id) -> InvoiceSettings:
    settings = db.query(InvoiceSettings).filter_by(company_id=company_id).first()
    if settings:
        return settings
    settings = InvoiceSettings(
        company_id=company_id,
        payment_methods={"cash": True, "mobile_money": True, "bank_transfer": True, "cheque": False},
    )
    db.add(settings)
    db.flush()
    return settings


def invoice_total_for_amount(amount: Decimal, settings: InvoiceSettings | None) -> Decimal:
    subtotal = amount.quantize(MONEY, rounding=ROUND_HALF_UP)
    if not settings or not settings.vat_enabled or not settings.vat_rate:
        return subtotal
    rate = Decimal(settings.vat_rate) / Decimal("100")
    tax = (
        subtotal - subtotal / (Decimal("1") + rate)
        if settings.prices_include_vat
        else subtotal * rate
    ).quantize(MONEY, rounding=ROUND_HALF_UP)
    return subtotal if settings.prices_include_vat else (subtotal + tax).quantize(MONEY, rounding=ROUND_HALF_UP)


def amount_due_for_company(db: Session, company_id, amount: Decimal) -> Decimal:
    settings = db.query(InvoiceSettings).filter_by(company_id=company_id).first()
    return invoice_total_for_amount(amount, settings)


def _next_invoice_number(db: Session, company_id, issue_date, prefix: str) -> str:
    period = issue_date.strftime("%Y%m")
    sequence = (
        db.query(InvoiceNumberSequence)
        .filter_by(company_id=company_id, period=period)
        .with_for_update()
        .first()
    )
    if not sequence:
        sequence = InvoiceNumberSequence(company_id=company_id, period=period, next_number=1)
        db.add(sequence)
        db.flush()
    number = sequence.next_number
    sequence.next_number += 1
    return f"{prefix.strip().upper() or 'INV'}-{period}-{number:06d}"


def issue_collection_invoice(
    db: Session,
    record: CollectionBillingRecord,
    customer: Customer,
    user: User,
) -> Invoice:
    db.flush()
    if record.invoice_id:
        existing = db.query(Invoice).filter_by(
            id=record.invoice_id,
            company_id=user.company_id,
        ).first()
        if existing:
            return existing

    settings = invoice_settings_for_company(db, user.company_id)
    issue_date = record.pickup_date
    amount = Decimal(record.calculated_amount).quantize(MONEY, rounding=ROUND_HALF_UP)
    subtotal = amount
    rate = Decimal(settings.vat_rate or 0) / Decimal("100")
    tax = Decimal("0")
    if settings.vat_enabled and rate:
        tax = (
            subtotal - subtotal / (Decimal("1") + rate)
            if settings.prices_include_vat
            else subtotal * rate
        ).quantize(MONEY, rounding=ROUND_HALF_UP)
    total = subtotal if settings.prices_include_vat else (subtotal + tax).quantize(MONEY, rounding=ROUND_HALF_UP)
    invoice = Invoice(
        company_id=user.company_id,
        invoice_number=_next_invoice_number(db, user.company_id, issue_date, settings.invoice_prefix),
        customer_id=customer.id,
        customer_name=customer.name,
        customer_code=f"CUST-{customer.id:04d}",
        customer_email=customer.email,
        billing_address=customer.location,
        issue_date=issue_date,
        due_date=issue_date + timedelta(days=settings.due_in_days),
        status="Issued",
        currency=settings.currency,
        vat_enabled=settings.vat_enabled,
        vat_rate=settings.vat_rate,
        prices_include_vat=settings.prices_include_vat,
        subtotal=subtotal,
        tax_amount=tax,
        total_amount=total,
        payment_instructions=settings.payment_instructions,
        terms_and_conditions=settings.terms_and_conditions,
        notes=record.description,
        created_by=user.email,
        updated_by=user.email,
    )
    db.add(invoice)
    db.flush()
    db.add(
        InvoiceLine(
            invoice_id=invoice.id,
            collection_billing_record_id=record.id,
            description=record.description,
            quantity=Decimal("1"),
            unit_price=amount,
            amount=amount,
        )
    )
    record.invoice_id = invoice.id
    record.billing_status = "Invoiced"
    record.updated_by = user.email
    db.flush()
    return invoice
