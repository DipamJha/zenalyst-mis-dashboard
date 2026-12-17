from decimal import Decimal
from typing import Any

from app.ingestion.normalizers import normalize_bank_direction, normalize_tally_direction
from app.ingestion.parsers import parse_date, parse_decimal


def validate_sap_row(row: dict[str, str]) -> tuple[bool, str | None, dict[str, Any] | None]:
    doc_no = (row.get("Document No") or "").strip()
    if not doc_no:
        return False, "Missing Document No", None
    doc_type = (row.get("Document Type") or "").strip()
    if doc_type not in {"Sales", "Purchase"}:
        return False, f"Invalid Document Type: {doc_type!r}", None
    party_code = (row.get("Customer/Vendor ID") or "").strip()
    party_name = (row.get("Customer/Vendor Name") or "").strip()
    if not party_code or not party_name:
        return False, "Missing Customer/Vendor ID or Name", None
    try:
        posting_date = parse_date(row.get("Posting Date", ""))
        due_date = parse_date(row["Due Date"]) if (row.get("Due Date") or "").strip() else None
        net_amount = parse_decimal(row.get("Net Amount"))
        gst_amount = parse_decimal(row.get("GST Amount"))
        gross_amount = parse_decimal(row.get("Gross Amount"))
    except ValueError as exc:
        return False, str(exc), None

    if net_amount < 0 or gst_amount < 0 or gross_amount <= 0:
        return False, "SAP amounts must be non-negative with gross_amount > 0", None

    return True, None, {
        "doc_no": doc_no,
        "posting_date": posting_date,
        "due_date": due_date,
        "doc_type": doc_type,
        "party_code": party_code,
        "party_name": party_name,
        "reference": (row.get("Reference") or "").strip() or None,
        "net_amount": net_amount,
        "gst_amount": gst_amount,
        "gross_amount": gross_amount,
    }


def validate_tally_row(row: dict[str, str]) -> tuple[bool, str | None, dict[str, Any] | None]:
    voucher_no = (row.get("Voucher No") or "").strip()
    if not voucher_no:
        return False, "Missing Voucher No", None
    voucher_type = (row.get("Voucher Type") or "").strip()
    if voucher_type not in {"Receipt", "Payment", "Journal"}:
        return False, f"Invalid Voucher Type: {voucher_type!r}", None
    try:
        txn_date = parse_date(row.get("Date", ""))
        debit = parse_decimal(row.get("Debit"), allow_empty=True)
        credit = parse_decimal(row.get("Credit"), allow_empty=True)
        direction, amount = normalize_tally_direction(debit, credit)
    except ValueError as exc:
        return False, str(exc), None

    return True, None, {
        "voucher_no": voucher_no,
        "txn_date": txn_date,
        "voucher_type": voucher_type,
        "party_ledger": (row.get("Party Ledger") or "").strip() or None,
        "narration": (row.get("Narration") or "").strip() or None,
        "debit": debit,
        "credit": credit,
        "amount": amount,
        "direction": direction,
    }


def validate_bank_row(row: dict[str, str]) -> tuple[bool, str | None, dict[str, Any] | None]:
    txn_id = (row.get("Txn ID") or "").strip()
    if not txn_id:
        return False, "Missing Txn ID", None
    try:
        txn_date = parse_date(row.get("Txn Date", ""))
        value_date = parse_date(row["Value Date"]) if (row.get("Value Date") or "").strip() else None
        debit = parse_decimal(row.get("Debit"), allow_empty=True)
        credit = parse_decimal(row.get("Credit"), allow_empty=True)
        direction, amount = normalize_bank_direction(debit, credit)
        balance = parse_decimal(row.get("Balance"))
    except ValueError as exc:
        return False, str(exc), None

    return True, None, {
        "txn_id": txn_id,
        "txn_date": txn_date,
        "value_date": value_date,
        "description": (row.get("Description") or "").strip() or None,
        "ref_cheque_no": (row.get("Ref / Cheque No") or "").strip() or None,
        "debit": debit,
        "credit": credit,
        "amount": amount,
        "direction": direction,
        "balance": balance,
    }


def validate_opening_balance(data: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any] | None]:
    try:
        effective_date = parse_date(str(data.get("as_of", "")))
        tally_bal = parse_decimal(data.get("tally_bank_ledger_opening_balance"))
        bank_bal = parse_decimal(data.get("bank_statement_opening_balance"))
    except ValueError as exc:
        return False, str(exc), None

    return True, None, {
        "account_name": "Primary Current Account",
        "effective_date": effective_date,
        "tally_opening_balance": tally_bal,
        "bank_opening_balance": bank_bal,
        "note": (data.get("note") or "").strip() or None,
    }
