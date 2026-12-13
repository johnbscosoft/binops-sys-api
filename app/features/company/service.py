from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.features.company.models import Company


def find_company_or_404(db: Session, company_id: UUID) -> Company:
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return company


def find_company_by_code_or_404(db: Session, company_code: str) -> Company:
    company = db.query(Company).filter(Company.company_code == company_code).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return company
