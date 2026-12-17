from datetime import date
from decimal import Decimal

from sqlalchemy import Date, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OpeningBalance(Base):
    __tablename__ = "opening_balances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_name: Mapped[str] = mapped_column(String(128), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    tally_opening_balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    bank_opening_balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("account_name", "effective_date", name="uq_opening_balance_account_date"),
    )
