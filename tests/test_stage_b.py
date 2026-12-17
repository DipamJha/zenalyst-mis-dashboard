from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import BankAllocation, BankTransaction, ReconciliationGroup, ReconciliationLink, TallyVoucher
from app.reconciliation.stage_b import run_stage_b


def _cleanup(db: Session) -> None:
    test_match_ids = [
        r[0]
        for r in db.execute(
            select(ReconciliationLink.match_id).where(ReconciliationLink.left_id.like("SB-%"))
        ).all()
    ]
    db.query(BankAllocation).filter(BankAllocation.tally_voucher_no.like("SB-%")).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(ReconciliationLink.left_id.like("SB-%")).delete(synchronize_session=False)
    if test_match_ids:
        for gid in test_match_ids:
            if db.query(ReconciliationLink).filter(ReconciliationLink.match_id == gid).count() == 0:
                db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == gid).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("SB-%")).delete(synchronize_session=False)
    db.query(BankTransaction).filter(BankTransaction.txn_id.like("SB-%")).delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def stage_b_db() -> Session:
    db = SessionLocal()
    _cleanup(db)
    db.add_all([
        TallyVoucher(
            voucher_no="SB-RCT-1", txn_date=date(2026, 7, 1), voucher_type="Receipt",
            party_ledger="Deccan Logistics Parks", narration="Recd",
            debit=Decimal("5000.00"), credit=Decimal("0.00"), amount=Decimal("5000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-1", txn_date=date(2026, 7, 2),
            description="RTGS CR-DECCAN LOGISTICS PARKS",
            debit=Decimal("0.00"), credit=Decimal("5000.00"), amount=Decimal("5000.00"),
            direction="in", balance=Decimal("5000.00"), month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        TallyVoucher(
            voucher_no="SB-JNL-1", txn_date=date(2026, 11, 30), voucher_type="Journal",
            party_ledger="Bank Charges", narration="Charges",
            debit=Decimal("0.00"), credit=Decimal("590.00"), amount=Decimal("590.00"),
            direction="out", month="2026-11", raw_payload={}, row_hash="3" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-CHG", txn_date=date(2026, 11, 15),
            description="BANK CHARGES",
            debit=Decimal("590.00"), credit=Decimal("0.00"), amount=Decimal("590.00"),
            direction="out", balance=Decimal("4410.00"), month="2026-11", raw_payload={}, row_hash="4" * 64,
        ),
    ])
    db.commit()
    try:
        yield db
    finally:
        db.rollback()
        _cleanup(db)
        db.close()


def test_stage_b_exact_journal_and_idempotent_rerun(stage_b_db: Session) -> None:
    run_stage_b(stage_b_db)
    stage_b_db.commit()

    a1 = stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-RCT-1"))
    assert a1 is not None and a1.allocated_amount == Decimal("5000.00") and a1.allocation_type == "exact"

    aj = stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-JNL-1"))
    assert aj is not None and aj.allocated_amount == Decimal("590.00") and aj.allocation_type == "bank_charge"

    # Idempotent rerun
    run_stage_b(stage_b_db)
    stage_b_db.commit()
    assert stage_b_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no.like("SB-%")).count() == 2


def test_stage_b_combined_and_amount_mismatch_review(stage_b_db: Session) -> None:
    stage_b_db.add_all([
        TallyVoucher(
            voucher_no="SB-RCT-C1", txn_date=date(2026, 7, 5), voucher_type="Receipt",
            party_ledger="Tungabhadra Builders", narration="C1",
            debit=Decimal("1000.00"), credit=Decimal("0.00"), amount=Decimal("1000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="5" * 64,
        ),
        TallyVoucher(
            voucher_no="SB-RCT-C2", txn_date=date(2026, 7, 5), voucher_type="Receipt",
            party_ledger="Tungabhadra Builders", narration="C2",
            debit=Decimal("2000.00"), credit=Decimal("0.00"), amount=Decimal("2000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="6" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-COMB", txn_date=date(2026, 7, 6),
            description="RTGS CR-TUNGABHADRA BUILDERS SB-RCT-C1 SB-RCT-C2",
            debit=Decimal("0.00"), credit=Decimal("3000.00"), amount=Decimal("3000.00"),
            direction="in", balance=Decimal("7410.00"), month="2026-07", raw_payload={}, row_hash="7" * 64,
        ),
        TallyVoucher(
            voucher_no="SB-PMT-MIS", txn_date=date(2026, 7, 8), voucher_type="Payment",
            party_ledger="Balaji Cements", narration="Mis",
            debit=Decimal("0.00"), credit=Decimal("10000.00"), amount=Decimal("10000.00"),
            direction="out", month="2026-07", raw_payload={}, row_hash="8" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-MIS", txn_date=date(2026, 7, 9),
            description="RTGS DR-BALAJI CEMENTS",
            debit=Decimal("9980.00"), credit=Decimal("0.00"), amount=Decimal("9980.00"),
            direction="out", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="9" * 64,
        ),
    ])
    stage_b_db.commit()

    run_stage_b(stage_b_db)
    stage_b_db.commit()

    comb = stage_b_db.query(BankAllocation).filter(BankAllocation.bank_txn_id == "SB-BNK-COMB").all()
    assert len(comb) == 2 and sum(a.allocated_amount for a in comb) == Decimal("3000.00")

    # Amount mismatch must be review only (0 allocations)
    mis_link = stage_b_db.scalar(select(ReconciliationLink).where(ReconciliationLink.left_id == "SB-PMT-MIS"))
    assert mis_link is not None and mis_link.match_type == "review"
    assert stage_b_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no == "SB-PMT-MIS").count() == 0


def test_stage_b_payment_direction_party_date_and_tied_review(stage_b_db: Session) -> None:
    stage_b_db.add_all([
        # Exact Payment <-> Bank Debit
        TallyVoucher(
            voucher_no="SB-PMT-1", txn_date=date(2026, 7, 10), voucher_type="Payment",
            party_ledger="Balaji Cements", narration="Paid",
            debit=Decimal("0.00"), credit=Decimal("4000.00"), amount=Decimal("4000.00"),
            direction="out", month="2026-07", raw_payload={}, row_hash="a" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-P1", txn_date=date(2026, 7, 11),
            description="RTGS DR-BALAJI CEMENTS",
            debit=Decimal("4000.00"), credit=Decimal("0.00"), amount=Decimal("4000.00"),
            direction="out", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="b" * 64,
        ),
        # Wrong direction (Receipt vs Debit) -> no allocation
        TallyVoucher(
            voucher_no="SB-RCT-DIR", txn_date=date(2026, 7, 12), voucher_type="Receipt",
            party_ledger="Alpha Builders", narration="Dir",
            debit=Decimal("1500.00"), credit=Decimal("0.00"), amount=Decimal("1500.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="c" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-DIR", txn_date=date(2026, 7, 12),
            description="RTGS DR-ALPHA BUILDERS",
            debit=Decimal("1500.00"), credit=Decimal("0.00"), amount=Decimal("1500.00"),
            direction="out", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="d" * 64,
        ),
        # Date outside window (+15 days) -> no allocation
        TallyVoucher(
            voucher_no="SB-RCT-DATE", txn_date=date(2026, 7, 1), voucher_type="Receipt",
            party_ledger="Beta Infra", narration="Date",
            debit=Decimal("2500.00"), credit=Decimal("0.00"), amount=Decimal("2500.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="e" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-DATE", txn_date=date(2026, 7, 16),
            description="RTGS CR-BETA INFRA",
            debit=Decimal("0.00"), credit=Decimal("2500.00"), amount=Decimal("2500.00"),
            direction="in", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="f" * 64,
        ),
        # Tied closest-date candidates -> review, 0 allocations
        TallyVoucher(
            voucher_no="SB-RCT-TIE", txn_date=date(2026, 7, 20), voucher_type="Receipt",
            party_ledger="Gamma Works", narration="Tie",
            debit=Decimal("3333.00"), credit=Decimal("0.00"), amount=Decimal("3333.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-T1", txn_date=date(2026, 7, 21),
            description="RTGS CR-GAMMA WORKS",
            debit=Decimal("0.00"), credit=Decimal("3333.00"), amount=Decimal("3333.00"),
            direction="in", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-T2", txn_date=date(2026, 7, 21),
            description="RTGS CR-GAMMA WORKS",
            debit=Decimal("0.00"), credit=Decimal("3333.00"), amount=Decimal("3333.00"),
            direction="in", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="3" * 64,
        ),
        # Journal interest
        TallyVoucher(
            voucher_no="SB-JNL-INT", txn_date=date(2026, 11, 30), voucher_type="Journal",
            party_ledger="Interest on FD", narration="FD Interest",
            debit=Decimal("1250.00"), credit=Decimal("0.00"), amount=Decimal("1250.00"),
            direction="in", month="2026-11", raw_payload={}, row_hash="4" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-INT", txn_date=date(2026, 11, 30),
            description="FD INTEREST CREDIT",
            debit=Decimal("0.00"), credit=Decimal("1250.00"), amount=Decimal("1250.00"),
            direction="in", balance=Decimal("1250.00"), month="2026-11", raw_payload={}, row_hash="5" * 64,
        ),
    ])
    stage_b_db.commit()

    run_stage_b(stage_b_db)
    stage_b_db.commit()

    assert stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-PMT-1")) is not None
    assert stage_b_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no == "SB-RCT-DIR").count() == 0
    assert stage_b_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no == "SB-RCT-DATE").count() == 0
    assert stage_b_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no == "SB-RCT-TIE").count() == 0
    tie_links = stage_b_db.query(ReconciliationLink).filter(ReconciliationLink.left_id == "SB-RCT-TIE").all()
    assert len(tie_links) == 2 and all(l.match_type == "review" for l in tie_links)

    j_int = stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-JNL-INT"))
    assert j_int is not None and j_int.allocation_type == "interest"


def test_stage_b_truncated_prefix_and_journal_above_250(stage_b_db: Session) -> None:
    stage_b_db.add_all([
        TallyVoucher(
            voucher_no="SB-RCT-PRE", txn_date=date(2026, 7, 22), voucher_type="Receipt",
            party_ledger="Kanchi Educational Society", narration="Pre",
            debit=Decimal("7777.00"), credit=Decimal("0.00"), amount=Decimal("7777.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="a" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-PRE", txn_date=date(2026, 7, 23),
            description="KANCHI EDUCA",
            debit=Decimal("0.00"), credit=Decimal("7777.00"), amount=Decimal("7777.00"),
            direction="in", balance=Decimal("7777.00"), month="2026-07", raw_payload={}, row_hash="b" * 64,
        ),
        # Legitimate bank charge above Rs 250 (e.g. 350.00)
        TallyVoucher(
            voucher_no="SB-JNL-350", txn_date=date(2026, 12, 31), voucher_type="Journal",
            party_ledger="Bank Charges", narration="Charges",
            debit=Decimal("0.00"), credit=Decimal("350.00"), amount=Decimal("350.00"),
            direction="out", month="2026-12", raw_payload={}, row_hash="c" * 64,
        ),
        BankTransaction(
            txn_id="SB-BNK-350", txn_date=date(2026, 12, 15),
            description="BANK CHARGES",
            debit=Decimal("350.00"), credit=Decimal("0.00"), amount=Decimal("350.00"),
            direction="out", balance=Decimal("0.00"), month="2026-12", raw_payload={}, row_hash="d" * 64,
        ),
    ])
    stage_b_db.commit()

    run_stage_b(stage_b_db)
    stage_b_db.commit()

    assert stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-RCT-PRE")) is not None
    j350 = stage_b_db.scalar(select(BankAllocation).where(BankAllocation.tally_voucher_no == "SB-JNL-350"))
    assert j350 is not None and j350.allocated_amount == Decimal("350.00")
