from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.allocation import BankAllocation, PaymentAllocation
from app.models.bank_transaction import BankTransaction
from app.models.reconciliation import ReconciliationLink
from app.models.sap_invoice import SapInvoice
from app.models.tally_voucher import TallyVoucher
from app.reconciliation.exceptions import classify_and_persist_exceptions


@dataclass(frozen=True)
class InvoiceChainStatus:
    doc_no: str
    gross_amount: Decimal
    cash_allocated: Decimal
    tds_deducted: Decimal
    remaining_outstanding: Decimal
    bank_settled: Decimal
    status: str  # fully_reconciled | bank_pending | partially_settled | outstanding


def run_stage_c(db: Session) -> tuple[list[InvoiceChainStatus], dict[str, int]]:
    """Trace SAP -> Tally -> Bank chains using confirmed links/allocations and classify exceptions."""
    sap_invoices = list(
        db.scalars(select(SapInvoice).order_by(SapInvoice.posting_date, SapInvoice.doc_no)).all()
    )

    confirmed_sap_tally = {
        (l.left_id, l.right_id)
        for l in db.scalars(
            select(ReconciliationLink).where(
                ReconciliationLink.left_source == "sap",
                ReconciliationLink.right_source == "tally",
                ReconciliationLink.match_type.in_(["exact", "fuzzy"]),
                ReconciliationLink.confidence >= Decimal("0.75"),
                ReconciliationLink.needs_revalidation.is_(False),
            )
        ).all()
    }

    confirmed_tally_bank = {
        (l.left_id, l.right_id)
        for l in db.scalars(
            select(ReconciliationLink).where(
                ReconciliationLink.left_source == "tally",
                ReconciliationLink.right_source == "bank",
                ReconciliationLink.match_type.in_(["exact", "fuzzy"]),
                ReconciliationLink.confidence >= Decimal("0.75"),
                ReconciliationLink.needs_revalidation.is_(False),
            )
        ).all()
    }

    pay_allocs = list(
        db.scalars(
            select(PaymentAllocation).order_by(PaymentAllocation.sap_doc_no, PaymentAllocation.tally_voucher_no)
        ).all()
    )
    bank_allocs = list(db.scalars(select(BankAllocation)).all())

    # Validate 4 financial invariants before computing MIS/chain figures
    sap_gross_map = {inv.doc_no: inv.gross_amount for inv in sap_invoices}
    tally_amt_map = {t.voucher_no: t.amount for t in db.scalars(select(TallyVoucher)).all()}
    bank_amt_map = {b.txn_id: b.amount for b in db.scalars(select(BankTransaction)).all()}

    sap_used: dict[str, Decimal] = {}
    tally_pay_used: dict[str, Decimal] = {}
    for pa in pay_allocs:
        sap_used[pa.sap_doc_no] = sap_used.get(pa.sap_doc_no, Decimal("0.00")) + pa.allocated_amount + pa.tds_deducted
        tally_pay_used[pa.tally_voucher_no] = tally_pay_used.get(pa.tally_voucher_no, Decimal("0.00")) + pa.allocated_amount
    for doc_no, total in sap_used.items():
        if doc_no in sap_gross_map and total > sap_gross_map[doc_no]:
            raise ValueError(f"Financial invariant failed: SAP invoice {doc_no} over-allocated ({total} > {sap_gross_map[doc_no]})")
    for vno, total in tally_pay_used.items():
        if vno in tally_amt_map and total > tally_amt_map[vno]:
            raise ValueError(f"Financial invariant failed: Tally voucher {vno} SAP over-allocated ({total} > {tally_amt_map[vno]})")

    tally_bank_used: dict[str, Decimal] = {}
    bank_used: dict[str, Decimal] = {}
    for ba in bank_allocs:
        tally_bank_used[ba.tally_voucher_no] = tally_bank_used.get(ba.tally_voucher_no, Decimal("0.00")) + ba.allocated_amount
        bank_used[ba.bank_txn_id] = bank_used.get(ba.bank_txn_id, Decimal("0.00")) + ba.allocated_amount
    for vno, total in tally_bank_used.items():
        if vno in tally_amt_map and total > tally_amt_map[vno]:
            raise ValueError(f"Financial invariant failed: Tally voucher {vno} bank over-allocated ({total} > {tally_amt_map[vno]})")
    for tid, total in bank_used.items():
        if tid in bank_amt_map and total > bank_amt_map[tid]:
            raise ValueError(f"Financial invariant failed: Bank txn {tid} over-allocated ({total} > {bank_amt_map[tid]})")

    # Remaining confirmed bank settlement pool per Tally voucher (prevents double-counting across SAP invoices)
    bank_pool_by_tally: dict[str, Decimal] = {}
    for ba in bank_allocs:
        if (ba.tally_voucher_no, ba.bank_txn_id) in confirmed_tally_bank:
            bank_pool_by_tally[ba.tally_voucher_no] = (
                bank_pool_by_tally.get(ba.tally_voucher_no, Decimal("0.00")) + ba.allocated_amount
            )

    chains: list[InvoiceChainStatus] = []
    for inv in sap_invoices:
        cash = Decimal("0.00")
        tds = Decimal("0.00")
        bank_settled = Decimal("0.00")
        for pa in pay_allocs:
            if pa.sap_doc_no == inv.doc_no and (pa.sap_doc_no, pa.tally_voucher_no) in confirmed_sap_tally:
                cash += pa.allocated_amount
                tds += pa.tds_deducted
                avail_bank = bank_pool_by_tally.get(pa.tally_voucher_no, Decimal("0.00"))
                take = min(pa.allocated_amount, avail_bank)
                bank_settled += take
                bank_pool_by_tally[pa.tally_voucher_no] = avail_bank - take

        remaining = inv.gross_amount - cash - tds
        if remaining <= Decimal("0.00"):
            status = "fully_reconciled" if bank_settled >= cash else "bank_pending"
        elif cash + tds > Decimal("0.00"):
            status = "partially_settled"
        else:
            status = "outstanding"

        chains.append(
            InvoiceChainStatus(
                doc_no=inv.doc_no,
                gross_amount=inv.gross_amount,
                cash_allocated=cash,
                tds_deducted=tds,
                remaining_outstanding=remaining,
                bank_settled=bank_settled,
                status=status,
            )
        )

    exc_counts = classify_and_persist_exceptions(db)
    return chains, exc_counts
