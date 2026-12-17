from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class PaymentAllocation(Base):
    __tablename__ = "payment_allocations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sap_doc_no: Mapped[str] = mapped_column(
        String(32), ForeignKey("sap_invoices.doc_no", ondelete="CASCADE"), nullable=False
    )
    tally_voucher_no: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_vouchers.voucher_no", ondelete="CASCADE"), nullable=False
    )
    allocated_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    tds_deducted: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )

    sap_invoice: Mapped["SapInvoice"] = relationship(back_populates="payment_allocations")
    tally_voucher: Mapped["TallyVoucher"] = relationship(back_populates="payment_allocations")

    __table_args__ = (
        UniqueConstraint("sap_doc_no", "tally_voucher_no", name="uq_payment_allocation_pair"),
        CheckConstraint("allocated_amount > 0", name="ck_payment_allocation_positive"),
    )


class BankAllocation(Base):
    __tablename__ = "bank_allocations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tally_voucher_no: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_vouchers.voucher_no", ondelete="CASCADE"), nullable=False
    )
    bank_txn_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("bank_transactions.txn_id", ondelete="CASCADE"), nullable=False
    )
    allocated_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    allocation_type: Mapped[str] = mapped_column(String(32), nullable=False)

    tally_voucher: Mapped["TallyVoucher"] = relationship(back_populates="bank_allocations")
    bank_transaction: Mapped["BankTransaction"] = relationship(back_populates="bank_allocations")

    __table_args__ = (
        UniqueConstraint("tally_voucher_no", "bank_txn_id", name="uq_bank_allocation_pair"),
        CheckConstraint("allocated_amount > 0", name="ck_bank_allocation_positive"),
    )
