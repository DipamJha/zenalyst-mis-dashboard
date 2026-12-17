from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import BankAllocation, BankTransaction, ExceptionRecord, Party, ReconciliationGroup, ReconciliationLink, SapInvoice, TallyVoucher
from app.reconciliation.exceptions import classify_and_persist_exceptions


def _cleanup(db: Session) -> None:
    db.query(ExceptionRecord).filter(ExceptionRecord.record_id.like("EXC-%")).delete(synchronize_session=False)
    db.query(BankAllocation).filter(BankAllocation.tally_voucher_no.like("EXC-%")).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(ReconciliationLink.match_id.like("M-EXC-%")).delete(synchronize_session=False)
    db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id.like("M-EXC-%")).delete(synchronize_session=False)
    db.query(SapInvoice).filter(SapInvoice.doc_no.like("EXC-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("EXC-%")).delete(synchronize_session=False)
    db.query(BankTransaction).filter(BankTransaction.txn_id.like("EXC-%")).delete(synchronize_session=False)
    db.query(Party).filter(Party.sap_party_code == "C-EXC-1").delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def exc_db() -> Session:
    db = SessionLocal()
    _cleanup(db)
    p = Party(sap_party_code="C-EXC-1", canonical_name="Exc Test Co", party_type="Customer", normalized_name="exc test")
    db.add(p)
    db.flush()
    db.add_all([
        # Unpaid SAP invoice -> NOT an exception
        SapInvoice(
            doc_no="EXC-SAP-UNPAID", posting_date=date(2026, 7, 1), doc_type="Sales",
            party_id=p.party_id, party_name="Exc Test Co", reference="INV-E1",
            net_amount=Decimal("1000.00"), gst_amount=Decimal("180.00"), gross_amount=Decimal("1180.00"),
            month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        # Matched Tally + later duplicate Tally
        TallyVoucher(
            voucher_no="EXC-PMT-1", txn_date=date(2026, 7, 5), voucher_type="Payment",
            party_ledger="Balaji Cements", narration="P1",
            debit=Decimal("0.00"), credit=Decimal("5000.00"), amount=Decimal("5000.00"),
            direction="out", month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        TallyVoucher(
            voucher_no="EXC-PMT-2", txn_date=date(2026, 7, 6), voucher_type="Payment",
            party_ledger="Balaji Cements", narration="P2 dup",
            debit=Decimal("0.00"), credit=Decimal("5000.00"), amount=Decimal("5000.00"),
            direction="out", month="2026-07", raw_payload={}, row_hash="3" * 64,
        ),
        BankTransaction(
            txn_id="EXC-BNK-1", txn_date=date(2026, 7, 5),
            description="RTGS DR-BALAJI CEMENTS",
            debit=Decimal("5000.00"), credit=Decimal("0.00"), amount=Decimal("5000.00"),
            direction="out", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="4" * 64,
        ),
        # Unmatched bank charge
        BankTransaction(
            txn_id="EXC-BNK-CHG", txn_date=date(2026, 7, 17),
            description="SMS CHARGES",
            debit=Decimal("590.00"), credit=Decimal("0.00"), amount=Decimal("590.00"),
            direction="out", balance=Decimal("0.00"), month="2026-07", raw_payload={}, row_hash="5" * 64,
        ),
    ])
    db.add(ReconciliationGroup(match_id="M-EXC-1"))
    db.add(
        ReconciliationLink(
            match_id="M-EXC-1", left_source="tally", left_id="EXC-PMT-1", right_source="bank", right_id="EXC-BNK-1",
            match_type="exact", confidence=Decimal("1.00"), reason="exact", needs_revalidation=False,
        )
    )
    db.add(BankAllocation(tally_voucher_no="EXC-PMT-1", bank_txn_id="EXC-BNK-1", allocated_amount=Decimal("5000.00"), allocation_type="exact"))
    db.commit()
    try:
        yield db
    finally:
        db.rollback()
        _cleanup(db)
        db.close()


def test_exceptions_duplicate_unmatched_and_unpaid_sap_excluded(exc_db: Session) -> None:
    classify_and_persist_exceptions(exc_db)
    exc_db.commit()

    # Unpaid SAP invoice must NOT be an exception
    assert exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-SAP-UNPAID")) is None

    # Later duplicate flagged, earlier matched not flagged
    dup = exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-PMT-2"))
    assert dup is not None and dup.exception_type == "duplicate"
    assert exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-PMT-1")) is None

    # Unmatched bank charge
    chg = exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-BNK-CHG"))
    assert chg is not None and chg.exception_type == "unmatched"


def test_exceptions_resolved_cleanup_and_unrelated_preserved(exc_db: Session) -> None:
    # Unrelated exception for a record not in current dataset must be preserved
    exc_db.add(ExceptionRecord(source="other", record_id="EXC-OTHER-1", exception_type="unmatched", note="keep"))
    # Stale exception for EXC-PMT-1 (which IS matched) must be cleaned up
    exc_db.add(ExceptionRecord(source="tally", record_id="EXC-PMT-1", exception_type="unmatched", note="stale"))
    exc_db.commit()

    classify_and_persist_exceptions(exc_db)
    exc_db.commit()

    assert exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-OTHER-1")) is not None
    assert exc_db.scalar(select(ExceptionRecord).where(ExceptionRecord.record_id == "EXC-PMT-1")) is None
    exc_db.query(ExceptionRecord).filter(ExceptionRecord.record_id == "EXC-OTHER-1").delete()
    exc_db.commit()
