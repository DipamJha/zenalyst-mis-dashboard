from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import (
    BankAllocation,
    BankTransaction,
    ExceptionRecord,
    Party,
    PaymentAllocation,
    ReconciliationGroup,
    ReconciliationLink,
    SapInvoice,
    TallyVoucher,
)
from app.reconciliation.stage_c import run_stage_c


def _cleanup(db: Session) -> None:
    db.query(ExceptionRecord).filter(ExceptionRecord.record_id.like("SC-%")).delete(synchronize_session=False)
    db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no.like("SC-%")).delete(synchronize_session=False)
    db.query(BankAllocation).filter(BankAllocation.tally_voucher_no.like("SC-%")).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(ReconciliationLink.match_id.like("M-SC-%")).delete(synchronize_session=False)
    db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id.like("M-SC-%")).delete(synchronize_session=False)
    db.query(SapInvoice).filter(SapInvoice.doc_no.like("SC-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("SC-%")).delete(synchronize_session=False)
    db.query(BankTransaction).filter(BankTransaction.txn_id.like("SC-%")).delete(synchronize_session=False)
    db.query(Party).filter(Party.sap_party_code == "C-SC-1").delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def stage_c_db() -> Session:
    db = SessionLocal()
    _cleanup(db)
    p = Party(sap_party_code="C-SC-1", canonical_name="StageC Co", party_type="Customer", normalized_name="stagec")
    db.add(p)
    db.flush()
    db.add_all([
        SapInvoice(
            doc_no="SC-SAP-1", posting_date=date(2026, 7, 1), doc_type="Sales",
            party_id=p.party_id, party_name="StageC Co", reference="INV-C1",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("1800.00"), gross_amount=Decimal("11800.00"),
            month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        TallyVoucher(
            voucher_no="SC-RCT-1", txn_date=date(2026, 7, 2), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageC Co", narration="INV-C1",
            debit=Decimal("11600.00"), credit=Decimal("0.00"), amount=Decimal("11600.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        BankTransaction(
            txn_id="SC-BNK-1", txn_date=date(2026, 7, 3),
            description="RTGS CR-STAGEC CO",
            debit=Decimal("0.00"), credit=Decimal("11600.00"), amount=Decimal("11600.00"),
            direction="in", balance=Decimal("11600.00"), month="2026-07", raw_payload={}, row_hash="3" * 64,
        ),
    ])
    db.add(ReconciliationGroup(match_id="M-SC-1"))
    db.add_all([
        ReconciliationLink(
            match_id="M-SC-1", left_source="sap", left_id="SC-SAP-1", right_source="tally", right_id="SC-RCT-1",
            match_type="exact", confidence=Decimal("1.00"), reason="exact", needs_revalidation=False,
        ),
        ReconciliationLink(
            match_id="M-SC-1", left_source="tally", left_id="SC-RCT-1", right_source="bank", right_id="SC-BNK-1",
            match_type="exact", confidence=Decimal("1.00"), reason="exact", needs_revalidation=False,
        ),
    ])
    db.add_all([
        PaymentAllocation(sap_doc_no="SC-SAP-1", tally_voucher_no="SC-RCT-1", allocated_amount=Decimal("11600.00"), tds_deducted=Decimal("200.00")),
        BankAllocation(tally_voucher_no="SC-RCT-1", bank_txn_id="SC-BNK-1", allocated_amount=Decimal("11600.00"), allocation_type="exact"),
    ])
    db.commit()
    try:
        yield db
    finally:
        db.rollback()
        _cleanup(db)
        db.close()


def test_stage_c_end_to_end_chain_and_tds(stage_c_db: Session) -> None:
    chains, _ = run_stage_c(stage_c_db)
    stage_c_db.commit()

    c1 = next(c for c in chains if c.doc_no == "SC-SAP-1")
    assert c1.cash_allocated == Decimal("11600.00")
    assert c1.tds_deducted == Decimal("200.00")
    assert c1.bank_settled == Decimal("11600.00")
    assert c1.remaining_outstanding == Decimal("0.00")
    assert c1.status == "fully_reconciled"


def test_stage_c_bank_pending_and_no_double_count(stage_c_db: Session) -> None:
    # Remove bank allocation -> status must be bank_pending, NOT fully_reconciled
    stage_c_db.query(BankAllocation).filter(BankAllocation.tally_voucher_no == "SC-RCT-1").delete()
    stage_c_db.commit()

    chains, _ = run_stage_c(stage_c_db)
    stage_c_db.commit()

    c1 = next(c for c in chains if c.doc_no == "SC-SAP-1")
    assert c1.remaining_outstanding == Decimal("0.00")
    assert c1.bank_settled == Decimal("0.00")
    assert c1.status == "bank_pending"


def test_stage_c_shared_voucher_partial_bank_settlement(stage_c_db: Session) -> None:
    p = stage_c_db.query(Party).filter(Party.sap_party_code == "C-SC-1").one()
    # Two SAP invoices sharing one Tally voucher (1000 + 2000 = 3000), bank settled only 1500
    stage_c_db.add_all([
        SapInvoice(
            doc_no="SC-SAP-SH1", posting_date=date(2026, 7, 10), doc_type="Sales",
            party_id=p.party_id, party_name="StageC Co", reference="INV-SH1",
            net_amount=Decimal("1000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("1000.00"),
            month="2026-07", raw_payload={}, row_hash="4" * 64,
        ),
        SapInvoice(
            doc_no="SC-SAP-SH2", posting_date=date(2026, 7, 11), doc_type="Sales",
            party_id=p.party_id, party_name="StageC Co", reference="INV-SH2",
            net_amount=Decimal("2000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("2000.00"),
            month="2026-07", raw_payload={}, row_hash="5" * 64,
        ),
        TallyVoucher(
            voucher_no="SC-RCT-SH", txn_date=date(2026, 7, 12), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageC Co", narration="INV-SH1 INV-SH2",
            debit=Decimal("3000.00"), credit=Decimal("0.00"), amount=Decimal("3000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="6" * 64,
        ),
        BankTransaction(
            txn_id="SC-BNK-SH", txn_date=date(2026, 7, 13),
            description="RTGS CR-STAGEC CO",
            debit=Decimal("0.00"), credit=Decimal("1500.00"), amount=Decimal("1500.00"),
            direction="in", balance=Decimal("1500.00"), month="2026-07", raw_payload={}, row_hash="7" * 64,
        ),
    ])
    stage_c_db.add(ReconciliationGroup(match_id="M-SC-SH"))
    stage_c_db.add_all([
        ReconciliationLink(
            match_id="M-SC-SH", left_source="sap", left_id="SC-SAP-SH1", right_source="tally", right_id="SC-RCT-SH",
            match_type="fuzzy", confidence=Decimal("0.85"), reason="combined", needs_revalidation=False,
        ),
        ReconciliationLink(
            match_id="M-SC-SH", left_source="sap", left_id="SC-SAP-SH2", right_source="tally", right_id="SC-RCT-SH",
            match_type="fuzzy", confidence=Decimal("0.85"), reason="combined", needs_revalidation=False,
        ),
        ReconciliationLink(
            match_id="M-SC-SH", left_source="tally", left_id="SC-RCT-SH", right_source="bank", right_id="SC-BNK-SH",
            match_type="fuzzy", confidence=Decimal("0.85"), reason="partial bank", needs_revalidation=False,
        ),
    ])
    stage_c_db.add_all([
        PaymentAllocation(sap_doc_no="SC-SAP-SH1", tally_voucher_no="SC-RCT-SH", allocated_amount=Decimal("1000.00"), tds_deducted=Decimal("0.00")),
        PaymentAllocation(sap_doc_no="SC-SAP-SH2", tally_voucher_no="SC-RCT-SH", allocated_amount=Decimal("2000.00"), tds_deducted=Decimal("0.00")),
        BankAllocation(tally_voucher_no="SC-RCT-SH", bank_txn_id="SC-BNK-SH", allocated_amount=Decimal("1500.00"), allocation_type="partial"),
    ])
    stage_c_db.commit()

    chains, _ = run_stage_c(stage_c_db)
    stage_c_db.commit()

    sh1 = next(c for c in chains if c.doc_no == "SC-SAP-SH1")
    sh2 = next(c for c in chains if c.doc_no == "SC-SAP-SH2")
    assert sh1.bank_settled + sh2.bank_settled == Decimal("1500.00")
    assert sh1.bank_settled <= sh1.cash_allocated
    assert sh2.bank_settled <= sh2.cash_allocated
    assert sh2.status == "bank_pending"
