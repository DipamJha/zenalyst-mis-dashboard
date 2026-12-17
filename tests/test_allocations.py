from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import (
    BankAllocation,
    BankTransaction,
    Party,
    PaymentAllocation,
    ReconciliationGroup,
    ReconciliationLink,
    SapInvoice,
    TallyVoucher,
)
from app.reconciliation.allocations import AllocationError, allocate_sap_tally, allocate_tally_bank


def _cleanup_test_records(db: Session) -> None:
    db.query(PaymentAllocation).filter(PaymentAllocation.sap_doc_no.like("AL-SAP-%")).delete(synchronize_session=False)
    db.query(BankAllocation).filter(BankAllocation.bank_txn_id.like("AL-BNK-%")).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(ReconciliationLink.match_id.like("M-AL-%")).delete(synchronize_session=False)
    db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id.like("M-AL-%")).delete(synchronize_session=False)
    db.query(SapInvoice).filter(SapInvoice.doc_no.like("AL-SAP-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("AL-VCH-%")).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("AL-JNL-%")).delete(synchronize_session=False)
    db.query(BankTransaction).filter(BankTransaction.txn_id.like("AL-BNK-%")).delete(synchronize_session=False)
    db.query(Party).filter(Party.sap_party_code == "C-AL-1").delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def alloc_db() -> Session:
    db = SessionLocal()
    _cleanup_test_records(db)

    p = Party(sap_party_code="C-AL-1", canonical_name="Alloc Test Co", party_type="Customer", normalized_name="alloc test")
    db.add(p)
    db.flush()

    db.add(
        SapInvoice(
            doc_no="AL-SAP-1",
            posting_date=date(2026, 7, 1),
            doc_type="Sales",
            party_id=p.party_id,
            party_name="Alloc Test Co",
            reference="INV-AL-1",
            net_amount=Decimal("1000.00"),
            gst_amount=Decimal("180.00"),
            gross_amount=Decimal("1180.00"),
            month="2026-07",
            raw_payload={},
            row_hash="a" * 64,
        )
    )
    db.add_all(
        [
            TallyVoucher(
                voucher_no="AL-VCH-1",
                txn_date=date(2026, 7, 2),
                voucher_type="Receipt",
                party_id=p.party_id,
                amount=Decimal("600.00"),
                debit=Decimal("600.00"),
                credit=Decimal("0.00"),
                direction="in",
                month="2026-07",
                raw_payload={},
                row_hash="b" * 64,
            ),
            TallyVoucher(
                voucher_no="AL-VCH-2",
                txn_date=date(2026, 7, 3),
                voucher_type="Receipt",
                party_id=p.party_id,
                amount=Decimal("600.00"),
                debit=Decimal("600.00"),
                credit=Decimal("0.00"),
                direction="in",
                month="2026-07",
                raw_payload={},
                row_hash="c" * 64,
            ),
            TallyVoucher(
                voucher_no="AL-JNL-1",
                txn_date=date(2026, 7, 31),
                voucher_type="Journal",
                party_id=None,
                amount=Decimal("100.00"),
                debit=Decimal("0.00"),
                credit=Decimal("100.00"),
                direction="out",
                month="2026-07",
                raw_payload={},
                row_hash="d" * 64,
            ),
            BankTransaction(
                txn_id="AL-BNK-1",
                txn_date=date(2026, 7, 3),
                debit=Decimal("0.00"),
                credit=Decimal("1200.00"),
                amount=Decimal("1200.00"),
                direction="in",
                balance=Decimal("1200.00"),
                month="2026-07",
                raw_payload={},
                row_hash="e" * 64,
            ),
        ]
    )
    db.add(ReconciliationGroup(match_id="M-AL-1"))
    db.add_all(
        [
            ReconciliationLink(
                match_id="M-AL-1",
                left_source="sap",
                left_id="AL-SAP-1",
                right_source="tally",
                right_id="AL-VCH-1",
                match_type="exact",
                confidence=Decimal("1.00"),
                reason="test",
            ),
            ReconciliationLink(
                match_id="M-AL-1",
                left_source="sap",
                left_id="AL-SAP-1",
                right_source="tally",
                right_id="AL-VCH-2",
                match_type="fuzzy",
                confidence=Decimal("0.90"),
                reason="test",
            ),
            ReconciliationLink(
                match_id="M-AL-1",
                left_source="tally",
                left_id="AL-VCH-1",
                right_source="bank",
                right_id="AL-BNK-1",
                match_type="fuzzy",
                confidence=Decimal("0.80"),
                reason="test",
            ),
            ReconciliationLink(
                match_id="M-AL-1",
                left_source="tally",
                left_id="AL-VCH-2",
                right_source="bank",
                right_id="AL-BNK-1",
                match_type="fuzzy",
                confidence=Decimal("0.80"),
                reason="test",
            ),
        ]
    )
    db.commit()
    try:
        yield db
    finally:
        db.rollback()
        _cleanup_test_records(db)
        db.close()


def test_review_journal_and_non_positive_rejected(alloc_db: Session) -> None:
    with pytest.raises(AllocationError, match="exact/fuzzy"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("100.00"), match_type="review")
    with pytest.raises(AllocationError, match="positive"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("0.00"))
    with pytest.raises(AllocationError, match="Journal"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-JNL-1", Decimal("100.00"))


def test_partial_combined_idempotent_and_overallocation(alloc_db: Session) -> None:
    # Partial 1 + idempotent rerun
    assert allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("600.00"), Decimal("20.00")) == "inserted"
    assert allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("600.00"), Decimal("20.00")) == "unchanged"

    # Over-allocation including TDS (620 used + 580 > 1180)
    with pytest.raises(AllocationError, match="over-allocated"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-2", Decimal("580.00"), Decimal("0.00"), match_type="fuzzy")

    # Combined bank settlement (1200 bank settles 600 + 600)
    assert allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("600.00"), "combined", match_type="fuzzy") == "inserted"
    assert allocate_tally_bank(alloc_db, "AL-VCH-2", "AL-BNK-1", Decimal("600.00"), "combined", match_type="fuzzy") == "inserted"
    alloc_db.commit()


def test_monetary_precision_and_non_finite_rejected(alloc_db: Session) -> None:
    with pytest.raises(AllocationError, match="positive"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("-10.00"))
    with pytest.raises(AllocationError, match="negative"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("10.00"), Decimal("-1.00"))
    with pytest.raises(AllocationError, match="finite"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("NaN"))
    with pytest.raises(AllocationError, match="finite"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("Infinity"))
    with pytest.raises(AllocationError, match="2 decimal"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("10.004"))


def test_existing_pair_changed_amounts_and_invalid_type(alloc_db: Session) -> None:
    assert allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("500.00"), Decimal("10.00")) == "inserted"
    with pytest.raises(AllocationError, match="already exists"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("501.00"), Decimal("10.00"))
    with pytest.raises(AllocationError, match="already exists"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("500.00"), Decimal("11.00"))
    with pytest.raises(AllocationError, match="allocation_type"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("500.00"), allocation_type="bogus")
    alloc_db.rollback()


def test_direction_and_overallocation_guards(alloc_db: Session) -> None:
    p = alloc_db.query(Party).filter(Party.sap_party_code == "C-AL-1").one()
    alloc_db.add(
        TallyVoucher(
            voucher_no="AL-VCH-PMT",
            txn_date=date(2026, 7, 4),
            voucher_type="Payment",
            party_id=p.party_id,
            amount=Decimal("500.00"),
            debit=Decimal("0.00"),
            credit=Decimal("500.00"),
            direction="out",
            month="2026-07",
            raw_payload={},
            row_hash="f" * 64,
        )
    )
    alloc_db.flush()
    with pytest.raises(AllocationError, match="Direction mismatch"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-PMT", Decimal("500.00"))
    alloc_db.rollback()


def test_numeric_overflow_and_bank_overallocation(alloc_db: Session) -> None:
    with pytest.raises(AllocationError, match="NUMERIC\\(14,2\\)"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("1000000000000.00"))

    # Review/rejected on bank path
    with pytest.raises(AllocationError, match="exact/fuzzy"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("100.00"), match_type="review")
    with pytest.raises(AllocationError, match="exact/fuzzy"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("100.00"), match_type="rejected")

    # Tally voucher over-allocation on bank path (AL-VCH-1 is 600)
    with pytest.raises(AllocationError, match="bank over-allocated"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("601.00"), match_type="fuzzy")

    # Changed amount / allocation_type on existing bank allocation
    assert allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("600.00"), "exact", match_type="fuzzy") == "inserted"
    with pytest.raises(AllocationError, match="already exists"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("599.00"), "exact", match_type="fuzzy")
    with pytest.raises(AllocationError, match="already exists"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("600.00"), "combined", match_type="fuzzy")
    alloc_db.rollback()


def test_persisted_link_eligibility_and_direction_checks(alloc_db: Session) -> None:
    p = alloc_db.query(Party).filter(Party.sap_party_code == "C-AL-1").one()
    # Missing link
    alloc_db.add(
        TallyVoucher(
            voucher_no="AL-VCH-NOLINK",
            txn_date=date(2026, 7, 5),
            voucher_type="Receipt",
            party_id=p.party_id,
            amount=Decimal("100.00"),
            debit=Decimal("100.00"),
            credit=Decimal("0.00"),
            direction="in",
            month="2026-07",
            raw_payload={},
            row_hash="1" * 64,
        )
    )
    alloc_db.flush()
    with pytest.raises(AllocationError, match="Missing persisted reconciliation link"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-NOLINK", Decimal("100.00"))

    # Review link, low confidence, needs_revalidation=True
    alloc_db.add(ReconciliationGroup(match_id="M-AL-2"))
    alloc_db.add(
        ReconciliationLink(
            match_id="M-AL-2",
            left_source="sap",
            left_id="AL-SAP-1",
            right_source="tally",
            right_id="AL-VCH-NOLINK",
            match_type="review",
            confidence=Decimal("0.85"),
            reason="review",
        )
    )
    alloc_db.flush()
    with pytest.raises(AllocationError, match="not confirmed"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-NOLINK", Decimal("100.00"))

    link = alloc_db.query(ReconciliationLink).filter(ReconciliationLink.right_id == "AL-VCH-NOLINK").one()
    link.match_type = "fuzzy"
    link.confidence = Decimal("0.70")
    alloc_db.flush()
    with pytest.raises(AllocationError, match="confidence"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-NOLINK", Decimal("100.00"), match_type="fuzzy")

    link.confidence = Decimal("0.85")
    link.needs_revalidation = True
    alloc_db.flush()
    with pytest.raises(AllocationError, match="revalidation"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-NOLINK", Decimal("100.00"), match_type="fuzzy")

    # Tally-Bank direction mismatch
    alloc_db.add(
        BankTransaction(
            txn_id="AL-BNK-OUT",
            txn_date=date(2026, 7, 5),
            debit=Decimal("600.00"),
            credit=Decimal("0.00"),
            amount=Decimal("600.00"),
            direction="out",
            balance=Decimal("600.00"),
            month="2026-07",
            raw_payload={},
            row_hash="2" * 64,
        )
    )
    alloc_db.flush()
    with pytest.raises(AllocationError, match="direction mismatch"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-OUT", Decimal("600.00"))

    alloc_db.rollback()


def test_match_type_consistency_and_journal_bank_rules(alloc_db: Session) -> None:
    # Persisted fuzzy link with caller match_type="exact" -> rejected
    with pytest.raises(AllocationError, match="Match type mismatch"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-2", Decimal("100.00"), match_type="exact")

    # Persisted exact link with caller match_type="fuzzy" -> rejected
    with pytest.raises(AllocationError, match="Match type mismatch"):
        allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-1", Decimal("100.00"), match_type="fuzzy")

    # Valid fuzzy link with caller match_type="fuzzy" -> succeeds
    assert allocate_sap_tally(alloc_db, "AL-SAP-1", "AL-VCH-2", Decimal("100.00"), match_type="fuzzy") == "inserted"

    # Receipt/Payment cannot use bank_charge/interest
    with pytest.raises(AllocationError, match="cannot use allocation_type"):
        allocate_tally_bank(alloc_db, "AL-VCH-1", "AL-BNK-1", Decimal("100.00"), allocation_type="bank_charge", match_type="fuzzy")

    # Journal voucher bank_charge succeeds, but exact/combined rejected
    alloc_db.add(
        BankTransaction(
            txn_id="AL-BNK-CHG",
            txn_date=date(2026, 7, 31),
            debit=Decimal("100.00"),
            credit=Decimal("0.00"),
            amount=Decimal("100.00"),
            direction="out",
            balance=Decimal("100.00"),
            month="2026-07",
            raw_payload={},
            row_hash="3" * 64,
        )
    )
    alloc_db.add(ReconciliationGroup(match_id="M-AL-JNL"))
    alloc_db.add(
        ReconciliationLink(
            match_id="M-AL-JNL",
            left_source="tally",
            left_id="AL-JNL-1",
            right_source="bank",
            right_id="AL-BNK-CHG",
            match_type="fuzzy",
            confidence=Decimal("0.90"),
            reason="bank charge",
        )
    )
    alloc_db.flush()

    with pytest.raises(AllocationError, match="Journal vouchers only permit"):
        allocate_tally_bank(alloc_db, "AL-JNL-1", "AL-BNK-CHG", Decimal("100.00"), allocation_type="exact", match_type="fuzzy")
    assert allocate_tally_bank(alloc_db, "AL-JNL-1", "AL-BNK-CHG", Decimal("100.00"), allocation_type="bank_charge", match_type="fuzzy") == "inserted"
    alloc_db.rollback()
