import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.ingestion.party_mapper import resolve_tally_party_id
from app.ingestion.service import ingest_all
from app.ingestion.upsert import upsert_opening_balance, upsert_sap_invoice
from app.ingestion.validators import validate_bank_row, validate_sap_row, validate_tally_row
from app.models import (
    OpeningBalance,
    Party,
    ReconciliationGroup,
    ReconciliationLink,
    SapInvoice,
)


def test_audit_corrected_row_hash_payload_and_revalidation() -> None:
    db: Session = SessionLocal()
    sap_id = "AUDIT-SAP-001"
    grp_id = "M-AUDIT-1"
    party_code = "C-AUDIT-1"
    try:
        db.query(ReconciliationLink).filter(ReconciliationLink.match_id == grp_id).delete()
        db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == grp_id).delete()
        db.query(SapInvoice).filter(SapInvoice.doc_no == sap_id).delete()
        db.query(Party).filter(Party.sap_party_code == party_code).delete()
        db.commit()

        raw1 = {
            "Posting Date": "10.07.2026",
            "Document No": sap_id,
            "Document Type": "Sales",
            "Customer/Vendor ID": party_code,
            "Customer/Vendor Name": "Audit Infra Pvt Ltd",
            "Reference": "INV-8888",
            "Net Amount": "5000.00",
            "GST Amount": "900.00",
            "Gross Amount": "5900.00",
            "Due Date": "25.07.2026",
        }
        _, _, parsed1 = validate_sap_row(raw1)
        assert upsert_sap_invoice(db, parsed1, raw1) == "inserted"
        db.commit()

        inv1 = db.get(SapInvoice, sap_id)
        assert inv1 is not None
        hash1 = inv1.row_hash

        # Identical reimport -> unchanged
        assert upsert_sap_invoice(db, parsed1, raw1) == "unchanged"

        # Link to reconciliation
        db.add(ReconciliationGroup(match_id=grp_id))
        db.add(
            ReconciliationLink(
                match_id=grp_id,
                left_source="sap",
                left_id=sap_id,
                right_source="tally",
                right_id="RCT-AUDIT",
                match_type="exact",
                confidence=Decimal("1.00"),
                reason="audit",
            )
        )
        db.commit()

        # Modify meaningful field
        raw2 = dict(raw1, **{"Gross Amount": "5950.00"})
        _, _, parsed2 = validate_sap_row(raw2)
        assert upsert_sap_invoice(db, parsed2, raw2) == "updated"
        db.commit()

        db.expire_all()
        inv2 = db.get(SapInvoice, sap_id)
        assert inv2 is not None
        assert inv2.row_hash != hash1
        assert inv2.gross_amount == Decimal("5950.00")
        assert inv2.raw_payload["Gross Amount"] == "5950.00"

        link = db.scalar(select(ReconciliationLink).where(ReconciliationLink.match_id == grp_id))
        assert link is not None and link.needs_revalidation is True
    finally:
        db.query(ReconciliationLink).filter(ReconciliationLink.match_id == grp_id).delete()
        db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == grp_id).delete()
        db.query(SapInvoice).filter(SapInvoice.doc_no == sap_id).delete()
        db.query(Party).filter(Party.sap_party_code == party_code).delete()
        db.commit()
        db.close()


def test_audit_invalid_data_and_financial_integrity(tmp_path: Path) -> None:
    # Invalid date, amount, missing key, unsupported direction
    ok, reason, _ = validate_sap_row({"Document No": "", "Document Type": "Sales"})
    assert not ok and "Document No" in (reason or "")

    ok, reason, _ = validate_tally_row(
        {
            "Voucher No": "V-BAD-1",
            "Voucher Type": "Payment",
            "Date": "99-Bad-26",
            "Debit": "",
            "Credit": "100.00",
        }
    )
    assert not ok and "date" in (reason or "").lower()

    ok, reason, _ = validate_bank_row(
        {
            "Txn ID": "B-BAD-1",
            "Txn Date": "01/07/2026",
            "Debit": "100.00",
            "Credit": "200.00",
            "Balance": "500.00",
        }
    )
    assert not ok and "debit or credit" in (reason or "").lower()

    ok, reason, _ = validate_sap_row(
        {
            "Document No": "S-BAD-NEG",
            "Document Type": "Sales",
            "Customer/Vendor ID": "C1",
            "Customer/Vendor Name": "X",
            "Posting Date": "01.07.2026",
            "Net Amount": "-10.00",
            "GST Amount": "0.00",
            "Gross Amount": "-10.00",
        }
    )
    assert not ok

    # Duplicate natural key in CSV
    with open(tmp_path / "sap_invoices.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "Posting Date",
                "Document No",
                "Document Type",
                "Customer/Vendor ID",
                "Customer/Vendor Name",
                "Reference",
                "Net Amount",
                "GST Amount",
                "Gross Amount",
                "Due Date",
            ]
        )
        row = ["01.07.2026", "DUP-SAP-1", "Sales", "C-DUP", "Dup Co", "INV-1", "100.00", "18.00", "118.00", "15.07.2026"]
        w.writerow(row)
        w.writerow(row)

    db: Session = SessionLocal()
    try:
        res = ingest_all(db, tmp_path, sources=["sap"])
        assert res["sap"].inserted == 1
        assert res["sap"].rejected == 1
        assert "Duplicate Document No" in res["sap"].rejections[0][1]
    finally:
        db.query(SapInvoice).filter(SapInvoice.doc_no == "DUP-SAP-1").delete()
        db.query(Party).filter(Party.sap_party_code == "C-DUP").delete()
        db.commit()
        db.close()


def test_audit_ambiguous_party_and_opening_balance_idempotency() -> None:
    db: Session = SessionLocal()
    try:
        p1 = Party(sap_party_code="C-AMB-1", canonical_name="Alpha Builders Pvt Ltd", party_type="Customer", normalized_name="alpha builders")
        p2 = Party(sap_party_code="C-AMB-2", canonical_name="Alpha Builders LLP", party_type="Customer", normalized_name="alpha builders")
        db.add_all([p1, p2])
        db.flush()
        assert resolve_tally_party_id(db, "Alpha Builders") is None
        db.rollback()

        ob = {
            "account_name": "Audit Test Account",
            "effective_date": date(2026, 7, 1),
            "tally_opening_balance": Decimal("1000.00"),
            "bank_opening_balance": Decimal("1000.00"),
            "note": "audit",
        }
        assert upsert_opening_balance(db, ob) == "inserted"
        db.flush()
        assert upsert_opening_balance(db, ob) == "unchanged"
        db.rollback()
    finally:
        db.close()


def test_audit_transaction_rollback_on_failure(tmp_path: Path) -> None:
    with open(tmp_path / "sap_invoices.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "Posting Date",
                "Document No",
                "Document Type",
                "Customer/Vendor ID",
                "Customer/Vendor Name",
                "Reference",
                "Net Amount",
                "GST Amount",
                "Gross Amount",
                "Due Date",
            ]
        )
        w.writerow(["01.07.2026", "RB-SAP-1", "Sales", "C-RB", "Rollback Co", "INV-RB", "100.00", "18.00", "118.00", "15.07.2026"])

    db: Session = SessionLocal()
    try:
        # Requesting tally too when tally_vouchers.csv is missing triggers FileNotFoundError after sap is staged
        with pytest.raises(FileNotFoundError):
            ingest_all(db, tmp_path, sources=["sap", "tally"])
        assert db.get(SapInvoice, "RB-SAP-1") is None
    finally:
        db.close()
