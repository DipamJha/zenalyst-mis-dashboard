from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import Base
from app.models import (
    BankAllocation,
    BankTransaction,
    ExceptionRecord,
    OpeningBalance,
    Party,
    PartyAlias,
    PaymentAllocation,
    ReconciliationGroup,
    ReconciliationLink,
    SapInvoice,
    TallyVoucher,
)


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_all_11_tables_created(db_session: Session) -> None:
    inspector = inspect(db_session.bind)
    tables = set(inspector.get_table_names())
    expected = {
        "parties",
        "party_aliases",
        "opening_balances",
        "sap_invoices",
        "tally_vouchers",
        "bank_transactions",
        "reconciliation_groups",
        "reconciliation_links",
        "payment_allocations",
        "bank_allocations",
        "exceptions",
    }
    assert expected.issubset(tables)


def test_monetary_precision_and_constraints(db_session: Session) -> None:
    party = Party(
        sap_party_code="C10061",
        canonical_name="Kanchi Educational Society",
        party_type="Customer",
        normalized_name="kanchi educational society",
    )
    db_session.add(party)
    db_session.flush()

    inv = SapInvoice(
        doc_no="9000045131",
        posting_date=date(2026, 5, 21),
        due_date=date(2026, 7, 5),
        doc_type="Sales",
        party_id=party.party_id,
        party_name="Kanchi Educational Society",
        reference="INV-2113",
        net_amount=Decimal("1389607.00"),
        gst_amount=Decimal("250129.26"),
        gross_amount=Decimal("1639736.26"),
        month="2026-05",
        raw_payload={"Document No": "9000045131"},
        row_hash="a" * 64,
    )
    vch = TallyVoucher(
        voucher_no="RCT-0417",
        txn_date=date(2026, 7, 4),
        voucher_type="Receipt",
        party_id=party.party_id,
        party_ledger="Kanchi Edu Society",
        narration="against Inv 2113",
        debit=Decimal("1611944.26"),
        credit=Decimal("0.00"),
        amount=Decimal("1611944.26"),
        direction="in",
        month="2026-07",
        raw_payload={"Voucher No": "RCT-0417"},
        row_hash="b" * 64,
    )
    db_session.add_all([inv, vch])
    db_session.flush()

    # CHECK constraint: reject zero or negative allocation
    bad_alloc = PaymentAllocation(
        sap_doc_no="9000045131",
        tally_voucher_no="RCT-0417",
        allocated_amount=Decimal("0.00"),
        tds_deducted=Decimal("0.00"),
    )
    db_session.add(bad_alloc)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
