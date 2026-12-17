from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CHAR, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class SapInvoice(Base):
    __tablename__ = "sap_invoices"

    doc_no: Mapped[str] = mapped_column(String(32), primary_key=True)
    posting_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    doc_type: Mapped[str] = mapped_column(String(16), nullable=False)
    party_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("parties.party_id"), nullable=False
    )
    party_name: Mapped[str] = mapped_column(Text, nullable=False)
    reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    net_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    gst_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    gross_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    month: Mapped[str] = mapped_column(CHAR(7), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    row_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    party: Mapped["Party"] = relationship(back_populates="sap_invoices")
    payment_allocations: Mapped[list["PaymentAllocation"]] = relationship(
        back_populates="sap_invoice", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("idx_sap_posting_date", "posting_date"),
        Index("idx_sap_month", "month"),
        Index("idx_sap_month_doc_type", "month", "doc_type"),
        Index("idx_sap_reference", "reference"),
        Index("idx_sap_gross_amount", "gross_amount"),
    )
