from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CHAR, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class TallyVoucher(Base):
    __tablename__ = "tally_vouchers"

    voucher_no: Mapped[str] = mapped_column(String(32), primary_key=True)
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    voucher_type: Mapped[str] = mapped_column(String(16), nullable=False)
    party_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("parties.party_id"), nullable=True
    )
    party_ledger: Mapped[str | None] = mapped_column(Text, nullable=True)
    narration: Mapped[str | None] = mapped_column(Text, nullable=True)
    debit: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0.00"))
    credit: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0.00"))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    month: Mapped[str] = mapped_column(CHAR(7), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    row_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    party: Mapped["Party | None"] = relationship(back_populates="tally_vouchers")
    payment_allocations: Mapped[list["PaymentAllocation"]] = relationship(
        back_populates="tally_voucher", cascade="all, delete-orphan"
    )
    bank_allocations: Mapped[list["BankAllocation"]] = relationship(
        back_populates="tally_voucher", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("idx_tally_txn_date", "txn_date"),
        Index("idx_tally_month", "month"),
        Index("idx_tally_amount", "amount"),
        Index("idx_tally_direction_txn_date", "direction", "txn_date"),
    )
