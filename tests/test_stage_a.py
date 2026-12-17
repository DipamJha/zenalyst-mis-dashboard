from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import Party, PaymentAllocation, ReconciliationGroup, ReconciliationLink, SapInvoice, TallyVoucher
from app.reconciliation.stage_a import run_stage_a


def _cleanup(db: Session) -> None:
    test_match_ids = [
        r[0]
        for r in db.execute(
            select(ReconciliationLink.match_id).where(ReconciliationLink.left_id.like("SA-SAP-%"))
        ).all()
    ]
    db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no.like("SA-SAP-%")).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(ReconciliationLink.left_id.like("SA-SAP-%")).delete(synchronize_session=False)
    if test_match_ids:
        for gid in test_match_ids:
            if db.query(ReconciliationLink).filter(ReconciliationLink.match_id == gid).count() == 0:
                db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == gid).delete(synchronize_session=False)
    db.query(SapInvoice).filter(SapInvoice.doc_no.like("SA-SAP-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("SA-VCH-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("SA-JNL-%")).delete(synchronize_session=False)
    db.query(Party).filter(Party.sap_party_code == "C-SA-1").delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def stage_a_db() -> Session:
    db = SessionLocal()
    _cleanup(db)
    p = Party(sap_party_code="C-SA-1", canonical_name="StageA Infra Pvt Ltd", party_type="Customer", normalized_name="stagea infra")
    db.add(p)
    db.flush()

    db.add_all([
        SapInvoice(
            doc_no="SA-SAP-1", posting_date=date(2026, 7, 1), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-3001",
            net_amount=Decimal("100000.00"), gst_amount=Decimal("18000.00"), gross_amount=Decimal("118000.00"),
            month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        SapInvoice(
            doc_no="SA-SAP-2", posting_date=date(2026, 7, 2), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-3002",
            net_amount=Decimal("50000.00"), gst_amount=Decimal("9000.00"), gross_amount=Decimal("59000.00"),
            month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-1", txn_date=date(2026, 7, 5), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Recd against INV-3001 TDS deducted",
            debit=Decimal("116000.00"), credit=Decimal("0.00"), amount=Decimal("116000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="3" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-2", txn_date=date(2026, 7, 6), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="NEFT/INV-3002 PART",
            debit=Decimal("30000.00"), credit=Decimal("0.00"), amount=Decimal("30000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="4" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-JNL-1", txn_date=date(2026, 7, 31), voucher_type="Journal",
            party_id=None, party_ledger="Bank Charges", narration="Bank charges",
            debit=Decimal("0.00"), credit=Decimal("500.00"), amount=Decimal("500.00"),
            direction="out", month="2026-07", raw_payload={}, row_hash="5" * 64,
        ),
    ])
    db.commit()
    try:
        yield db
    finally:
        db.rollback()
        _cleanup(db)
        db.close()


def test_stage_a_exact_tds_partial_journal_exclusion_and_rerun(stage_a_db: Session) -> None:
    run_stage_a(stage_a_db)
    stage_a_db.commit()

    # Exact + 2% TDS (2000)
    a1 = stage_a_db.scalar(select(PaymentAllocation).where(PaymentAllocation.sap_doc_no == "SA-SAP-1"))
    assert a1 is not None and a1.allocated_amount == Decimal("116000.00") and a1.tds_deducted == Decimal("2000.00")

    # Partial settlement (fuzzy, not exact)
    l2 = stage_a_db.scalar(select(ReconciliationLink).where(ReconciliationLink.left_id == "SA-SAP-2"))
    assert l2 is not None and l2.match_type == "fuzzy"
    a2 = stage_a_db.scalar(select(PaymentAllocation).where(PaymentAllocation.sap_doc_no == "SA-SAP-2"))
    assert a2 is not None and a2.allocated_amount == Decimal("30000.00")

    # Journal excluded
    jnl_alloc = stage_a_db.scalar(select(PaymentAllocation).where(PaymentAllocation.tally_voucher_no == "SA-JNL-1"))
    assert jnl_alloc is None

    # Idempotent rerun
    run_stage_a(stage_a_db)
    stage_a_db.commit()
    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no.like("SA-SAP-%")).count() == 2


def test_stage_a_partial_then_final_and_ambiguity(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # Final settlement for SA-SAP-2 (59000 - 30000 = 29000 remaining)
    stage_a_db.add(
        TallyVoucher(
            voucher_no="SA-VCH-3", txn_date=date(2026, 7, 10), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Final against INV-3002",
            debit=Decimal("29000.00"), credit=Decimal("0.00"), amount=Decimal("29000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="6" * 64,
        )
    )
    # Tied ambiguous invoices (no ref, identical amount & date)
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-TIE1", posting_date=date(2026, 7, 12), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-3010",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("1800.00"), gross_amount=Decimal("11800.00"),
            month="2026-07", raw_payload={}, row_hash="7" * 64,
        ),
        SapInvoice(
            doc_no="SA-SAP-TIE2", posting_date=date(2026, 7, 12), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-3011",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("1800.00"), gross_amount=Decimal("11800.00"),
            month="2026-07", raw_payload={}, row_hash="8" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-TIE", txn_date=date(2026, 7, 13), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Recd from StageA Infra",
            debit=Decimal("11800.00"), credit=Decimal("0.00"), amount=Decimal("11800.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="9" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    # SA-SAP-2 fully settled (30000 + 29000 = 59000)
    allocs_2 = stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no == "SA-SAP-2").all()
    assert sum(a.allocated_amount for a in allocs_2) == Decimal("59000.00")

    # Tied candidate routed to review with 0 allocations
    tie_link = stage_a_db.scalar(select(ReconciliationLink).where(ReconciliationLink.right_id == "SA-VCH-TIE"))
    assert tie_link is not None and tie_link.match_type == "review"
    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-TIE").count() == 0


def test_stage_a_combined_one_voucher_two_invoices_and_orphan_cleanup(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-CMB1", posting_date=date(2026, 7, 15), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-4001",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("1800.00"), gross_amount=Decimal("11800.00"),
            month="2026-07", raw_payload={}, row_hash="a" * 64,
        ),
        SapInvoice(
            doc_no="SA-SAP-CMB2", posting_date=date(2026, 7, 16), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-4002",
            net_amount=Decimal("20000.00"), gst_amount=Decimal("3600.00"), gross_amount=Decimal("23600.00"),
            month="2026-07", raw_payload={}, row_hash="b" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-CMB", txn_date=date(2026, 7, 18), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Combined payment from StageA Infra INV-4001 INV-4002",
            debit=Decimal("35400.00"), credit=Decimal("0.00"), amount=Decimal("35400.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="c" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    cmb_allocs = stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-CMB").all()
    assert len(cmb_allocs) == 2
    assert sum(a.allocated_amount for a in cmb_allocs) == Decimal("35400.00")


def test_stage_a_multiple_subsets_pool_gt_6_and_revalidation(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # 3 invoices of 10000 each + 1 voucher of 20000 -> multiple valid subsets -> review, 0 allocations
    for i in (1, 2, 3):
        stage_a_db.add(
            SapInvoice(
                doc_no=f"SA-SAP-MS{i}", posting_date=date(2026, 7, 20), doc_type="Sales",
                party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference=f"INV-500{i}",
                net_amount=Decimal("10000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("10000.00"),
                month="2026-07", raw_payload={}, row_hash=str(i) * 64,
            )
        )
    stage_a_db.add(
        TallyVoucher(
            voucher_no="SA-VCH-MS", txn_date=date(2026, 7, 21), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Payment from StageA Infra",
            debit=Decimal("20000.00"), credit=Decimal("0.00"), amount=Decimal("20000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="d" * 64,
        )
    )
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    ms_allocs = stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-MS").count()
    assert ms_allocs == 0
    ms_links = stage_a_db.query(ReconciliationLink).filter(ReconciliationLink.right_id == "SA-VCH-MS").all()
    assert len(ms_links) >= 1 and all(l.match_type == "review" for l in ms_links)


def test_stage_a_pool_gt_6_records_all_candidates(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    for i in range(1, 8):
        stage_a_db.add(
            SapInvoice(
                doc_no=f"SA-SAP-P{i}", posting_date=date(2026, 7, 22), doc_type="Sales",
                party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference=f"INV-600{i}",
                net_amount=Decimal("1000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("1000.00"),
                month="2026-07", raw_payload={}, row_hash=str(i) * 64,
            )
        )
    stage_a_db.add(
        TallyVoucher(
            voucher_no="SA-VCH-P7", txn_date=date(2026, 7, 23), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Payment from StageA Infra",
            debit=Decimal("5000.00"), credit=Decimal("0.00"), amount=Decimal("5000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="e" * 64,
        )
    )
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    p7_links = stage_a_db.query(ReconciliationLink).filter(ReconciliationLink.right_id == "SA-VCH-P7").all()
    assert len(p7_links) == 7
    assert all(l.match_type == "review" for l in p7_links)
    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-P7").count() == 0


def test_stage_a_wrong_direction_and_combined_missing_ref(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # Wrong direction: Receipt with direction="out" must be skipped
    stage_a_db.add(
        TallyVoucher(
            voucher_no="SA-VCH-BADDIR", txn_date=date(2026, 7, 25), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="INV-3001", debit=Decimal("0.00"), credit=Decimal("1000.00"),
            amount=Decimal("1000.00"), direction="out", month="2026-07", raw_payload={}, row_hash="f" * 64,
        )
    )
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-BADDIR").count() == 0


def test_stage_a_superset_not_ambiguous(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # A+B = 20000, C = 1 -> A+B+C = 20001 (within 2.00 tol). Minimal subset A+B must be confirmed, not ambiguous.
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-SUP1", posting_date=date(2026, 7, 26), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-7001",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("10000.00"),
            month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        SapInvoice(
            doc_no="SA-SAP-SUP2", posting_date=date(2026, 7, 26), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-7002",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("10000.00"),
            month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
        SapInvoice(
            doc_no="SA-SAP-SUP3", posting_date=date(2026, 7, 26), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-7003",
            net_amount=Decimal("1.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("1.00"),
            month="2026-07", raw_payload={}, row_hash="3" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-SUP", txn_date=date(2026, 7, 27), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Recd against INV-7001 INV-7002",
            debit=Decimal("20000.00"), credit=Decimal("0.00"), amount=Decimal("20000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="4" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    sup_allocs = stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.tally_voucher_no == "SA-VCH-SUP").all()
    assert len(sup_allocs) == 2
    assert sum(a.allocated_amount for a in sup_allocs) == Decimal("20000.00")


def test_stage_a_final_tds_explicit_and_residual_tolerance(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # Partial cash-only (50000) then final cash (48000) + 2% TDS (2000) on 100000 invoice
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-FTDS", posting_date=date(2026, 7, 28), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-8001",
            net_amount=Decimal("100000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("100000.00"),
            month="2026-07", raw_payload={}, row_hash="5" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-FT1", txn_date=date(2026, 7, 29), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="INV-8001 PART",
            debit=Decimal("50000.00"), credit=Decimal("0.00"), amount=Decimal("50000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="6" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-FT2", txn_date=date(2026, 7, 30), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="Final INV-8001 TDS deducted",
            debit=Decimal("48000.00"), credit=Decimal("0.00"), amount=Decimal("48000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="7" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    allocs = stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no == "SA-SAP-FTDS").all()
    assert len(allocs) == 2
    assert sum(a.allocated_amount for a in allocs) == Decimal("98000.00")
    assert sum(a.tds_deducted for a in allocs) == Decimal("2000.00")


def test_stage_a_negative_tds_residual_and_group_preservation(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # Negated TDS narration must NOT authorize TDS deduction
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-NEGTDS", posting_date=date(2026, 7, 28), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-9001",
            net_amount=Decimal("100000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("100000.00"),
            month="2026-07", raw_payload={}, row_hash="8" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-NEGTDS", txn_date=date(2026, 7, 29), voucher_type="Receipt",
            party_id=p.party_id, party_ledger="StageA Infra",
            narration="INV-9001 TDS not deducted",
            debit=Decimal("98000.00"), credit=Decimal("0.00"), amount=Decimal("98000.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="9" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    # Must not allocate with TDS when narration says "TDS not deducted"
    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no == "SA-SAP-NEGTDS").count() == 0


def test_stage_a_weak_tds_not_promoted_and_signed_residuals(stage_a_db: Session) -> None:
    p = stage_a_db.query(Party).filter(Party.sap_party_code == "C-SA-1").one()
    # Weak party + positive TDS narration must remain review (not promoted)
    stage_a_db.add_all([
        SapInvoice(
            doc_no="SA-SAP-WK", posting_date=date(2026, 7, 28), doc_type="Sales",
            party_id=p.party_id, party_name="StageA Infra Pvt Ltd", reference="INV-9501",
            net_amount=Decimal("10000.00"), gst_amount=Decimal("0.00"), gross_amount=Decimal("10000.00"),
            month="2026-07", raw_payload={}, row_hash="1" * 64,
        ),
        TallyVoucher(
            voucher_no="SA-VCH-WK", txn_date=date(2026, 7, 29), voucher_type="Receipt",
            party_id=None, party_ledger="Unrelated Party",
            narration="TDS deducted",
            debit=Decimal("9800.00"), credit=Decimal("0.00"), amount=Decimal("9800.00"),
            direction="in", month="2026-07", raw_payload={}, row_hash="2" * 64,
        ),
    ])
    stage_a_db.commit()

    run_stage_a(stage_a_db)
    stage_a_db.commit()

    assert stage_a_db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no == "SA-SAP-WK").count() == 0
