from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.allocation import BankAllocation, PaymentAllocation
from app.models.bank_transaction import BankTransaction
from app.models.reconciliation import ReconciliationLink
from app.models.sap_invoice import SapInvoice
from app.models.tally_voucher import TallyVoucher

ALLOWED_BANK_ALLOCATION_TYPES: frozenset[str] = frozenset(
    {"exact", "combined", "partial", "bank_charge", "interest"}
)
MAX_NUMERIC_14_2 = Decimal("999999999999.99")


class AllocationError(ValueError):
    """Raised when an allocation violates financial or integrity rules."""


def _validate_money(val: Decimal, name: str, allow_zero: bool = False) -> Decimal:
    if not isinstance(val, Decimal) or not val.is_finite():
        raise AllocationError(f"{name} must be a finite Decimal, got {val!r}")
    try:
        normalized = val.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise AllocationError(f"{name} cannot be quantized to 2 decimal places: {val!r}") from exc
    if val != normalized:
        raise AllocationError(f"{name} has more than 2 decimal places: {val}")
    if abs(normalized) > MAX_NUMERIC_14_2:
        raise AllocationError(f"{name} exceeds NUMERIC(14,2) precision: {normalized}")
    if allow_zero:
        if normalized < Decimal("0.00"):
            raise AllocationError(f"{name} cannot be negative, got {normalized}")
    else:
        if normalized <= Decimal("0.00"):
            raise AllocationError(f"{name} must be positive, got {normalized}")
    return normalized


def _verify_confirmed_link(
    db: Session,
    left_source: str,
    left_id: str,
    right_source: str,
    right_id: str,
    expected_match_type: str,
) -> ReconciliationLink:
    link = db.scalar(
        select(ReconciliationLink).where(
            ReconciliationLink.left_source == left_source,
            ReconciliationLink.left_id == left_id,
            ReconciliationLink.right_source == right_source,
            ReconciliationLink.right_id == right_id,
        )
    )
    if link is None:
        raise AllocationError(
            f"Missing persisted reconciliation link for ({left_source}:{left_id}, {right_source}:{right_id})"
        )
    if link.match_type not in {"exact", "fuzzy"}:
        raise AllocationError(f"Reconciliation link is not confirmed (match_type={link.match_type!r})")
    if link.match_type != expected_match_type:
        raise AllocationError(
            f"Match type mismatch: persisted link is {link.match_type!r}, caller supplied {expected_match_type!r}"
        )
    if link.confidence < Decimal("0.75"):
        raise AllocationError(f"Reconciliation link confidence {link.confidence} < 0.75")
    if link.needs_revalidation:
        raise AllocationError("Reconciliation link requires revalidation before allocation")
    return link


def allocate_sap_tally(
    db: Session,
    sap_doc_no: str,
    tally_voucher_no: str,
    allocated_amount: Decimal,
    tds_deducted: Decimal = Decimal("0.00"),
    match_type: str = "exact",
) -> str:
    """Create a confirmed SAP-to-Tally allocation within the caller's transaction.

    Trusted service boundary: callers must only invoke this for confirmed
    reconciliation links (match_type in {'exact', 'fuzzy'}).
    """
    if match_type not in {"exact", "fuzzy"}:
        raise AllocationError(f"Only exact/fuzzy matches can create allocations, got {match_type!r}")
    alloc_amt = _validate_money(allocated_amount, "allocated_amount", allow_zero=False)
    tds_amt = _validate_money(tds_deducted, "tds_deducted", allow_zero=True)

    # Deterministic row-level locking: SapInvoice then TallyVoucher
    sap_inv = db.scalar(
        select(SapInvoice).where(SapInvoice.doc_no == sap_doc_no).with_for_update()
    )
    if sap_inv is None:
        raise AllocationError(f"SAP invoice not found: {sap_doc_no}")
    if sap_inv.doc_type not in {"Sales", "Purchase"}:
        raise AllocationError(f"Invalid SAP document type: {sap_inv.doc_type!r}")

    tally_vch = db.scalar(
        select(TallyVoucher).where(TallyVoucher.voucher_no == tally_voucher_no).with_for_update()
    )
    if tally_vch is None:
        raise AllocationError(f"Tally voucher not found: {tally_voucher_no}")
    if tally_vch.voucher_type == "Journal":
        raise AllocationError("Journal vouchers cannot be allocated to SAP invoices")

    expected_vtype = "Receipt" if sap_inv.doc_type == "Sales" else "Payment"
    expected_dir = "in" if sap_inv.doc_type == "Sales" else "out"
    if tally_vch.voucher_type != expected_vtype:
        raise AllocationError(
            f"Direction mismatch: SAP {sap_inv.doc_type} requires Tally {expected_vtype}, got {tally_vch.voucher_type}"
        )
    if tally_vch.direction != expected_dir:
        raise AllocationError(
            f"Invalid Tally direction: expected {expected_dir!r}, got {tally_vch.direction!r}"
        )

    _verify_confirmed_link(db, "sap", sap_doc_no, "tally", tally_voucher_no, match_type)

    existing = db.scalar(
        select(PaymentAllocation).where(
            PaymentAllocation.sap_doc_no == sap_doc_no,
            PaymentAllocation.tally_voucher_no == tally_voucher_no,
        )
    )
    if existing is not None:
        if existing.allocated_amount == alloc_amt and existing.tds_deducted == tds_amt:
            return "unchanged"
        raise AllocationError(
            f"Allocation ({sap_doc_no}, {tally_voucher_no}) already exists with different amounts "
            f"(existing={existing.allocated_amount}/{existing.tds_deducted}, requested={alloc_amt}/{tds_amt})"
        )

    vch_used = db.scalar(
        select(func.coalesce(func.sum(PaymentAllocation.allocated_amount), Decimal("0.00"))).where(
            PaymentAllocation.tally_voucher_no == tally_voucher_no
        )
    )
    if vch_used + alloc_amt > tally_vch.amount:
        raise AllocationError(
            f"Tally voucher {tally_voucher_no} over-allocated: {vch_used + alloc_amt} > {tally_vch.amount}"
        )

    inv_used = db.scalar(
        select(
            func.coalesce(
                func.sum(PaymentAllocation.allocated_amount + PaymentAllocation.tds_deducted),
                Decimal("0.00"),
            )
        ).where(PaymentAllocation.sap_doc_no == sap_doc_no)
    )
    if inv_used + alloc_amt + tds_amt > sap_inv.gross_amount:
        raise AllocationError(
            f"SAP invoice {sap_doc_no} over-allocated (incl. TDS): "
            f"{inv_used + alloc_amt + tds_amt} > {sap_inv.gross_amount}"
        )

    db.add(
        PaymentAllocation(
            sap_doc_no=sap_doc_no,
            tally_voucher_no=tally_voucher_no,
            allocated_amount=alloc_amt,
            tds_deducted=tds_amt,
        )
    )
    db.flush()
    return "inserted"


def allocate_tally_bank(
    db: Session,
    tally_voucher_no: str,
    bank_txn_id: str,
    allocated_amount: Decimal,
    allocation_type: str = "exact",
    match_type: str = "exact",
) -> str:
    """Create a confirmed Tally-to-Bank allocation within the caller's transaction."""
    if match_type not in {"exact", "fuzzy"}:
        raise AllocationError(f"Only exact/fuzzy matches can create allocations, got {match_type!r}")
    if allocation_type not in ALLOWED_BANK_ALLOCATION_TYPES:
        raise AllocationError(f"Invalid allocation_type: {allocation_type!r}")
    alloc_amt = _validate_money(allocated_amount, "allocated_amount", allow_zero=False)

    # Deterministic row-level locking: TallyVoucher then BankTransaction
    tally_vch = db.scalar(
        select(TallyVoucher).where(TallyVoucher.voucher_no == tally_voucher_no).with_for_update()
    )
    if tally_vch is None:
        raise AllocationError(f"Tally voucher not found: {tally_voucher_no}")
    if tally_vch.voucher_type not in {"Receipt", "Payment", "Journal"}:
        raise AllocationError(f"Invalid Tally voucher_type: {tally_vch.voucher_type!r}")
    if tally_vch.voucher_type == "Journal" and allocation_type not in {"bank_charge", "interest"}:
        raise AllocationError(
            f"Journal vouchers only permit bank_charge/interest allocation_type, got {allocation_type!r}"
        )
    if tally_vch.voucher_type in {"Receipt", "Payment"} and allocation_type in {"bank_charge", "interest"}:
        raise AllocationError(
            f"{tally_vch.voucher_type} vouchers cannot use allocation_type {allocation_type!r}"
        )

    bank_txn = db.scalar(
        select(BankTransaction).where(BankTransaction.txn_id == bank_txn_id).with_for_update()
    )
    if bank_txn is None:
        raise AllocationError(f"Bank transaction not found: {bank_txn_id}")
    if tally_vch.direction not in {"in", "out"} or bank_txn.direction not in {"in", "out"}:
        raise AllocationError(
            f"Invalid direction: tally={tally_vch.direction!r}, bank={bank_txn.direction!r}"
        )
    if tally_vch.direction != bank_txn.direction:
        raise AllocationError(
            f"Tally-Bank direction mismatch: tally={tally_vch.direction!r}, bank={bank_txn.direction!r}"
        )

    _verify_confirmed_link(db, "tally", tally_voucher_no, "bank", bank_txn_id, match_type)

    existing = db.scalar(
        select(BankAllocation).where(
            BankAllocation.tally_voucher_no == tally_voucher_no,
            BankAllocation.bank_txn_id == bank_txn_id,
        )
    )
    if existing is not None:
        if existing.allocated_amount == alloc_amt and existing.allocation_type == allocation_type:
            return "unchanged"
        raise AllocationError(
            f"Bank allocation ({tally_voucher_no}, {bank_txn_id}) already exists with different values"
        )

    vch_used = db.scalar(
        select(func.coalesce(func.sum(BankAllocation.allocated_amount), Decimal("0.00"))).where(
            BankAllocation.tally_voucher_no == tally_voucher_no
        )
    )
    if vch_used + alloc_amt > tally_vch.amount:
        raise AllocationError(
            f"Tally voucher {tally_voucher_no} bank over-allocated: {vch_used + alloc_amt} > {tally_vch.amount}"
        )

    bank_used = db.scalar(
        select(func.coalesce(func.sum(BankAllocation.allocated_amount), Decimal("0.00"))).where(
            BankAllocation.bank_txn_id == bank_txn_id
        )
    )
    if bank_used + alloc_amt > bank_txn.amount:
        raise AllocationError(
            f"Bank transaction {bank_txn_id} over-allocated: {bank_used + alloc_amt} > {bank_txn.amount}"
        )

    db.add(
        BankAllocation(
            tally_voucher_no=tally_voucher_no,
            bank_txn_id=bank_txn_id,
            allocated_amount=alloc_amt,
            allocation_type=allocation_type,
        )
    )
    db.flush()
    return "inserted"
