from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.database import Base


class SmsDeliveryLog(Base):
    __tablename__ = "sms_delivery_logs"
    __table_args__ = (
        CheckConstraint("status IN ('sent', 'not_sent')", name="ck_sms_delivery_log_status"),
        Index("ix_sms_delivery_logs_company_attempted_at", "company_id", "attempted_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    company_id = Column(UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    recipient_number = Column(String(15), nullable=False)
    message = Column(Text, nullable=False)
    attempted_at = Column(DateTime(timezone=True), nullable=False)
    sent_at = Column(DateTime(timezone=True))
    provider_response = Column(JSONB, nullable=False)
    status = Column(String(8), nullable=False)
