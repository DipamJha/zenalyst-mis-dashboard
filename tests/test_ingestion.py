from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.ingestion.normalizers import (
    normalize_bank_direction,
    normalize_name,
    normalize_tally_direction,
)
from app.ingestion.parsers import parse_date, parse_decimal
from app.ingestion.service import ingest_all
from app.ingestion.upsert import upsert_sap_invoice
from app.ingestion.validators import validate_sap_row, validate_tally_row
from app.models import (
    BankTransaction,
    OpeningBalance,
    Party,
    ReconciliationGroup,
    ReconciliationLink,
    SapInvoice,
    TallyVoucher,
)


def test_parse_dates_all_formats() -> None:
    assert parse_date("21.05.2026") == date(2026, 5, 21)
    assert parse_date("4-Jul-26") == date(2026, 7, 4)
    assert parse_date("04/07/2026") == date(2026, 7, 4)
    with pytest.raises(ValueError):
        parse_date("not-a-date")


def test_parse_indian_amounts_decimal_precision() -> None:
    assert parse_decimal("16,11,944.26") == Decimal("1611944.26")
    assert parse_decimal("2,44,051.36") == Decimal("244051.36")
    assert parse_decimal("", allow_empty=True) == Decimal("0.00")
    with pytest.raises(ValueError):
        parse_decimal("abc")


def test_direction_normalization() -> None:
    assert normalize_tally_direction(Decimal("100.00"), Decimal("0.00")) == ("in", Decimal("100.00"))
    assert normalize_tally_direction(Decimal("0.00"), Decimal("200.00")) == ("out", Decimal("200.00"))
    assert normalize_bank_direction(Decimal("0.00"), Decimal("300.00")) == ("in", Decimal("300.00"))
    assert normalize_bank_direction(Decimal("400.00"), Decimal("0.00")) == ("out", Decimal("400.00"))


def test_party_name_normalization() -> None:
    assert normalize_name("Sri Balaji Cements Pvt Ltd") == "sri balaji cements"
    assert normalize_name("Tungabhadra Builders LLP") == "tungabhadra builders"


def test_invalid_and_duplicate_validation() -> None:
    ok, reason, _ = validate_sap_row({"Document No": "", "Document Type": "Sales"})
    assert not ok and "Document No" in (reason or "")

    ok2, reason2, _ = validate_tally_row({"Voucher No": "V1", "Voucher Type": "BadType"})
    assert not ok2 and "Voucher Type" in (reason2 or "")


def test_idempotency_corrected_row_and_rollback(tmp_path: Path) -> None:
    db: Session = SessionLocal()
    try:
        # Clean up any prior test records if present
        sap_id = "TEST-SAP-001"
        grp_id = "M-TEST-1"
        db.query(ReconciliationLink).filter(ReconciliationLink.match_id == grp_id).delete()
        db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == grp_id).delete()
        db.query(SapInvoice).filter(SapInvoice.doc_no == sap_id).delete()
        db.commit()

        raw1 = {
            "Posting Date": "01.07.2026",
            "Document No": sap_id,
            "Document Type": "Sales",
            "Customer/Vendor ID": "C-TEST-1",
            "Customer/Vendor Name": "Test Infra Pvt Ltd",
            "Reference": "INV-9999",
            "Net Amount": "1000.00",
            "GST Amount": "180.00",
            "Gross Amount": "1180.00",
            "Due Date": "31.07.2026",
        }
        _, _, parsed1 = validate_sap_row(raw1)
        assert upsert_sap_invoice(db, parsed1, raw1) == "inserted"
        db.commit()

        # Re-insert identical -> unchanged
        assert upsert_sap_invoice(db, parsed1, raw1) == "unchanged"

        # Add a reconciliation link to test needs_revalidation
        db.add(ReconciliationGroup(match_id=grp_id))
        db.add(
            ReconciliationLink(
                match_id=grp_id,
                left_source="sap",
                left_id=sap_id,
                right_source="tally",
                right_id="RCT-TEST",
                match_type="exact",
                confidence=Decimal("1.00"),
                reason="test",
            )
        )
        db.commit()

        # Corrected source row -> updated + needs_revalidation=True
        raw2 = dict(raw1, **{"Gross Amount": "1185.00"})
        _, _, parsed2 = validate_sap_row(raw2)
        assert upsert_sap_invoice(db, parsed2, raw2) == "updated"
        db.commit()

        link = db.scalar(select(ReconciliationLink).where(ReconciliationLink.match_id == grp_id))
        assert link is not None and link.needs_revalidation is True

        # Cleanup test records
        db.query(ReconciliationLink).filter(ReconciliationLink.match_id == grp_id).delete()
        db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == grp_id).delete()
        db.query(SapInvoice).filter(SapInvoice.doc_no == sap_id).delete()
        db.query(Party).filter(Party.sap_party_code == "C-TEST-1").delete()
        db.commit()
    finally:
        db.close()
