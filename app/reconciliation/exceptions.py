from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.normalizers import normalize_name
from app.models.allocation import BankAllocation, PaymentAllocation
from app.models.bank_transaction import BankTransaction
from app.models.exception import ExceptionRecord
from app.models.reconciliation import ReconciliationLink
from app.models.tally_voucher import TallyVoucher


def _upsert_exception(db: Session, source: str, record_id: str, exception_type: str, note: str) -> None:
    existing = db.scalar(
        select(ExceptionRecord).where(
            ExceptionRecord.source == source,
            ExceptionRecord.record_id == record_id,
        )
    )
    if existing is None:
        db.add(
            ExceptionRecord(
                source=source,
                record_id=record_id,
                exception_type=exception_type,
                note=note,
            )
        )
    elif existing.exception_type != exception_type or existing.note != note:
        existing.exception_type = exception_type
        existing.note = note


def classify_and_persist_exceptions(db: Session) -> dict[str, int]:
    """Classify exceptions with at most one exception per (source, record_id).

    Specificity order:
    1. amount_mismatch (on Tally voucher)
    2. duplicate (on later unmatched Tally voucher)
    3. needs_review (from review/revalidation links or ambiguous duplicates)
    4. unmatched (BANK_TRANSACTION_UNMATCHED / NON_SAP_PAYMENT_UNMATCHED)
    Unpaid SAP invoices are NEVER flagged as exceptions.
    """
    tally_vouchers = list(
        db.scalars(select(TallyVoucher).order_by(TallyVoucher.txn_date, TallyVoucher.voucher_no)).all()
    )
    bank_txns = list(
        db.scalars(select(BankTransaction).order_by(BankTransaction.txn_date, BankTransaction.txn_id)).all()
    )
    links = list(db.scalars(select(ReconciliationLink)).all())

    confirmed_tb = {
        (l.left_id, l.right_id)
        for l in links
        if l.left_source == "tally"
        and l.right_source == "bank"
        and l.match_type in {"exact", "fuzzy"}
        and l.confidence >= Decimal("0.75")
        and not l.needs_revalidation
    }
    confirmed_st_tally = {
        l.right_id
        for l in links
        if l.left_source == "sap"
        and l.right_source == "tally"
        and l.match_type in {"exact", "fuzzy"}
        and l.confidence >= Decimal("0.75")
        and not l.needs_revalidation
    }

    bank_allocs = list(db.scalars(select(BankAllocation)).all())
    bank_alloc_tally = {ba.tally_voucher_no for ba in bank_allocs if (ba.tally_voucher_no, ba.bank_txn_id) in confirmed_tb}
    bank_alloc_bank = {ba.bank_txn_id for ba in bank_allocs if (ba.tally_voucher_no, ba.bank_txn_id) in confirmed_tb}

    flagged: dict[tuple[str, str], tuple[str, str]] = {}

    # 1. amount_mismatch (on Tally voucher)
    for l in links:
        if l.left_source == "tally" and l.right_source == "bank" and "amount mismatch" in (l.reason or "").lower():
            flagged[("tally", l.left_id)] = ("amount_mismatch", l.reason)

    # 2. duplicate (later unmatched Tally voucher matching a confirmed-matched voucher's party, amount, 0..3 days)
    matched_tally = [t for t in tally_vouchers if t.voucher_no in bank_alloc_tally and t.voucher_type != "Journal"]
    for t in tally_vouchers:
        if t.voucher_no in bank_alloc_tally or t.voucher_type == "Journal":
            continue
        if ("tally", t.voucher_no) in flagged:
            continue
        t_norm = normalize_name(t.party_ledger)
        if not t_norm:
            continue
        dup_matches = [
            other for other in matched_tally
            if other.voucher_no != t.voucher_no
            and other.voucher_type == t.voucher_type
            and other.direction == t.direction
            and abs(other.amount - t.amount) <= Decimal("0.01")
            and normalize_name(other.party_ledger) == t_norm
            and 0 <= (t.txn_date - other.txn_date).days <= 3
        ]
        if len(dup_matches) == 1:
            flagged[("tally", t.voucher_no)] = (
                "duplicate",
                f"Same payment entered twice (see {dup_matches[0].voucher_no})",
            )
        elif len(dup_matches) > 1:
            flagged[("tally", t.voucher_no)] = (
                "needs_review",
                f"Ambiguous duplicate candidates: {', '.join(o.voucher_no for o in dup_matches)}",
            )

    # 3. needs_review (from review or needs_revalidation links)
    for l in links:
        if l.match_type == "review" or l.needs_revalidation:
            if l.left_source == "tally" and ("tally", l.left_id) not in flagged:
                flagged[("tally", l.left_id)] = ("needs_review", l.reason)
            elif l.right_source == "tally" and ("tally", l.right_id) not in flagged:
                flagged[("tally", l.right_id)] = ("needs_review", l.reason)

    # 4. unmatched (bank lines & genuinely non-SAP Tally vouchers)
    for b in bank_txns:
        if b.txn_id not in bank_alloc_bank and ("bank", b.txn_id) not in flagged:
            desc = (b.description or "").lower()
            note = (
                "BANK_TRANSACTION_UNMATCHED: Bank charge not booked in Tally"
                if "charge" in desc or "sms" in desc
                else "BANK_TRANSACTION_UNMATCHED: Bank line has no link to the books"
            )
            flagged[("bank", b.txn_id)] = ("unmatched", note)

    for t in tally_vouchers:
        if t.voucher_type == "Journal" or t.voucher_no in confirmed_st_tally:
            continue
        if t.voucher_no not in bank_alloc_tally and ("tally", t.voucher_no) not in flagged:
            flagged[("tally", t.voucher_no)] = (
                "unmatched",
                "NON_SAP_PAYMENT_UNMATCHED: Tally voucher has no matching bank transaction",
            )

    # Scoped upsert: remove obsolete system exceptions only for records in current dataset that are now resolved
    current_keys = set(flagged.keys())
    tally_ids = {t.voucher_no for t in tally_vouchers}
    bank_ids = {b.txn_id for b in bank_txns}
    existing_all = list(db.scalars(select(ExceptionRecord)).all())
    for ex in existing_all:
        if (ex.source, ex.record_id) not in current_keys:
            if (ex.source == "tally" and ex.record_id in tally_ids) or (
                ex.source == "bank" and ex.record_id in bank_ids
            ):
                db.delete(ex)

    counts: dict[str, int] = {}
    for (src, rec_id), (etype, note) in sorted(flagged.items()):
        _upsert_exception(db, src, rec_id, etype, note)
        counts[etype] = counts.get(etype, 0) + 1
    db.flush()
    return counts
