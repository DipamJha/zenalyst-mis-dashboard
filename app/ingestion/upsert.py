from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.ingestion.normalizers import compute_row_hash, extract_month
from app.ingestion.party_mapper import resolve_or_create_sap_party, resolve_tally_party_id
from app.models.bank_transaction import BankTransaction
from app.models.opening_balance import OpeningBalance
from app.models.reconciliation import ReconciliationLink
from app.models.sap_invoice import SapInvoice
from app.models.tally_voucher import TallyVoucher


def _flag_revalidation(db: Session, source: str, record_id: str) -> None:
    db.execute(
        update(ReconciliationLink)
        .where(
            or_(
                (ReconciliationLink.left_source == source) & (ReconciliationLink.left_id == record_id),
                (ReconciliationLink.right_source == source) & (ReconciliationLink.right_id == record_id),
            )
        )
        .values(needs_revalidation=True)
    )


def upsert_sap_invoice(db: Session, parsed: dict[str, Any], raw_payload: dict[str, str]) -> str:
    row_hash = compute_row_hash(raw_payload)
    party = resolve_or_create_sap_party(
        db, parsed["party_code"], parsed["party_name"], parsed["doc_type"]
    )
    existing = db.get(SapInvoice, parsed["doc_no"])
    month = extract_month(parsed["posting_date"])

    if existing is None:
        db.add(
            SapInvoice(
                doc_no=parsed["doc_no"],
                posting_date=parsed["posting_date"],
                due_date=parsed["due_date"],
                doc_type=parsed["doc_type"],
                party_id=party.party_id,
                party_name=parsed["party_name"],
                reference=parsed["reference"],
                net_amount=parsed["net_amount"],
                gst_amount=parsed["gst_amount"],
                gross_amount=parsed["gross_amount"],
                month=month,
                raw_payload=raw_payload,
                row_hash=row_hash,
            )
        )
        return "inserted"

    if existing.row_hash == row_hash:
        return "unchanged"

    existing.posting_date = parsed["posting_date"]
    existing.due_date = parsed["due_date"]
    existing.doc_type = parsed["doc_type"]
    existing.party_id = party.party_id
    existing.party_name = parsed["party_name"]
    existing.reference = parsed["reference"]
    existing.net_amount = parsed["net_amount"]
    existing.gst_amount = parsed["gst_amount"]
    existing.gross_amount = parsed["gross_amount"]
    existing.month = month
    existing.raw_payload = raw_payload
    existing.row_hash = row_hash
    _flag_revalidation(db, "sap", parsed["doc_no"])
    return "updated"


def upsert_tally_voucher(db: Session, parsed: dict[str, Any], raw_payload: dict[str, str]) -> str:
    row_hash = compute_row_hash(raw_payload)
    party_id = (
        None
        if parsed["voucher_type"] == "Journal"
        else resolve_tally_party_id(db, parsed["party_ledger"])
    )
    existing = db.get(TallyVoucher, parsed["voucher_no"])
    month = extract_month(parsed["txn_date"])

    if existing is None:
        db.add(
            TallyVoucher(
                voucher_no=parsed["voucher_no"],
                txn_date=parsed["txn_date"],
                voucher_type=parsed["voucher_type"],
                party_id=party_id,
                party_ledger=parsed["party_ledger"],
                narration=parsed["narration"],
                debit=parsed["debit"],
                credit=parsed["credit"],
                amount=parsed["amount"],
                direction=parsed["direction"],
                month=month,
                raw_payload=raw_payload,
                row_hash=row_hash,
            )
        )
        return "inserted"

    if existing.row_hash == row_hash:
        return "unchanged"

    existing.txn_date = parsed["txn_date"]
    existing.voucher_type = parsed["voucher_type"]
    existing.party_id = party_id
    existing.party_ledger = parsed["party_ledger"]
    existing.narration = parsed["narration"]
    existing.debit = parsed["debit"]
    existing.credit = parsed["credit"]
    existing.amount = parsed["amount"]
    existing.direction = parsed["direction"]
    existing.month = month
    existing.raw_payload = raw_payload
    existing.row_hash = row_hash
    _flag_revalidation(db, "tally", parsed["voucher_no"])
    return "updated"


def upsert_bank_transaction(db: Session, parsed: dict[str, Any], raw_payload: dict[str, str]) -> str:
    row_hash = compute_row_hash(raw_payload)
    existing = db.get(BankTransaction, parsed["txn_id"])
    month = extract_month(parsed["txn_date"])

    if existing is None:
        db.add(
            BankTransaction(
                txn_id=parsed["txn_id"],
                txn_date=parsed["txn_date"],
                value_date=parsed["value_date"],
                description=parsed["description"],
                ref_cheque_no=parsed["ref_cheque_no"],
                debit=parsed["debit"],
                credit=parsed["credit"],
                amount=parsed["amount"],
                direction=parsed["direction"],
                balance=parsed["balance"],
                month=month,
                raw_payload=raw_payload,
                row_hash=row_hash,
            )
        )
        return "inserted"

    if existing.row_hash == row_hash:
        return "unchanged"

    existing.txn_date = parsed["txn_date"]
    existing.value_date = parsed["value_date"]
    existing.description = parsed["description"]
    existing.ref_cheque_no = parsed["ref_cheque_no"]
    existing.debit = parsed["debit"]
    existing.credit = parsed["credit"]
    existing.amount = parsed["amount"]
    existing.direction = parsed["direction"]
    existing.balance = parsed["balance"]
    existing.month = month
    existing.raw_payload = raw_payload
    existing.row_hash = row_hash
    _flag_revalidation(db, "bank", parsed["txn_id"])
    return "updated"


def upsert_opening_balance(db: Session, parsed: dict[str, Any]) -> str:
    existing = db.scalar(
        select(OpeningBalance).where(
            OpeningBalance.account_name == parsed["account_name"],
            OpeningBalance.effective_date == parsed["effective_date"],
        )
    )
    if existing is None:
        db.add(OpeningBalance(**parsed))
        return "inserted"
    if (
        existing.tally_opening_balance == parsed["tally_opening_balance"]
        and existing.bank_opening_balance == parsed["bank_opening_balance"]
        and existing.note == parsed["note"]
    ):
        return "unchanged"
    existing.tally_opening_balance = parsed["tally_opening_balance"]
    existing.bank_opening_balance = parsed["bank_opening_balance"]
    existing.note = parsed["note"]
    return "updated"
