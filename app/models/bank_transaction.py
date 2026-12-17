from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CHAR, Date, DateTime, Index, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class BankTransaction(Base):
    __tablename__ = "bank_transactions"

    txn_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    value_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    ref_cheque_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    debit: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0.00"))
    credit: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0.00"))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    month: Mapped[str] = mapped_column(CHAR(7), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    row_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    bank_allocations: Mapped[list["BankAllocation"]] = relationship(
        back_populates="bank_transaction", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("idx_bank_txn_date", "txn_date"),
        Index("idx_bank_month", "month"),
        Index("idx_bank_amount", "amount"),
        Index("idx_bank_direction_txn_date", "direction", "txn_date"),
    )
