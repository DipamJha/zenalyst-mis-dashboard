import json
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import text

from app.core.database import engine


def load_mis_summary(json_path: Path = Path("data/processed/mis_summary.json")) -> dict[str, Any]:
    if not json_path.exists():
        return {}
    return json.loads(json_path.read_text(encoding="utf-8"))


def load_sap_invoices() -> pd.DataFrame:
    query = text(
        """
        SELECT doc_no, posting_date, due_date, doc_type, party_name, reference,
               net_amount, gst_amount, gross_amount, month
        FROM sap_invoices
        ORDER BY posting_date, doc_no
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    for col in ("net_amount", "gst_amount", "gross_amount"):
        df[col] = df[col].astype(float)
    return df


def load_bank_transactions() -> pd.DataFrame:
    query = text(
        """
        SELECT txn_id, txn_date, value_date, description, ref_cheque_no,
               debit, credit, amount, direction, balance, month
        FROM bank_transactions
        ORDER BY txn_date, txn_id
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    for col in ("debit", "credit", "amount", "balance"):
        df[col] = df[col].astype(float)
    return df


def load_opening_balance() -> float:
    query = text("SELECT bank_opening_balance FROM opening_balances ORDER BY effective_date LIMIT 1")
    with engine.connect() as conn:
        val = conn.execute(query).scalar()
    return float(val) if val is not None else 0.0


def load_payment_allocations() -> pd.DataFrame:
    query = text(
        """
        SELECT pa.sap_doc_no, pa.tally_voucher_no, pa.allocated_amount, pa.tds_deducted
        FROM payment_allocations pa
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    for col in ("allocated_amount", "tds_deducted"):
        df[col] = df[col].astype(float)
    return df


def load_matches() -> pd.DataFrame:
    query = text(
        """
        SELECT match_id, left_source, left_id, right_source, right_id,
               match_type, confidence, reason, needs_revalidation
        FROM reconciliation_links
        ORDER BY match_id, left_source, left_id
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    df["confidence"] = df["confidence"].astype(float)
    return df


def load_exceptions() -> pd.DataFrame:
    query = text(
        """
        SELECT e.source, e.record_id, e.exception_type, e.note,
               COALESCE(t.amount, b.amount, 0.0) AS amount
        FROM exceptions e
        LEFT JOIN tally_vouchers t ON e.source = 'tally' AND e.record_id = t.voucher_no
        LEFT JOIN bank_transactions b ON e.source = 'bank' AND e.record_id = b.txn_id
        ORDER BY e.source, e.record_id
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    df["amount"] = df["amount"].astype(float)
    return df


def load_bounded_table(table_name: str, limit: int = 200, search: str = "") -> pd.DataFrame:
    allowed = {
        "sap_invoices": ("doc_no", "party_name", "reference"),
        "tally_vouchers": ("voucher_no", "party_ledger", "narration"),
        "bank_transactions": ("txn_id", "description", "ref_cheque_no"),
        "reconciliation_links": ("match_id", "left_id", "right_id"),
        "payment_allocations": ("sap_doc_no", "tally_voucher_no", "sap_doc_no"),
        "bank_allocations": ("tally_voucher_no", "bank_txn_id", "tally_voucher_no"),
    }
    if table_name not in allowed:
        raise ValueError(f"Unsupported table: {table_name}")
    c1, c2, c3 = allowed[table_name]
    if search.strip():
        q = text(
            f"SELECT * FROM {table_name} "
            f"WHERE CAST({c1} AS TEXT) ILIKE :pat OR CAST({c2} AS TEXT) ILIKE :pat OR CAST({c3} AS TEXT) ILIKE :pat "
            f"LIMIT :lim"
        )
        params = {"pat": f"%{search.strip()}%", "lim": limit}
    else:
        q = text(f"SELECT * FROM {table_name} LIMIT :lim")
        params = {"lim": limit}
    with engine.connect() as conn:
        return pd.read_sql(q, conn, params=params)


def compute_monthly_bank_balances(
    bank_df: pd.DataFrame, initial_opening_balance: float
) -> dict[str, dict[str, float]]:
    from decimal import Decimal

    init_bal = Decimal(str(initial_opening_balance)).quantize(Decimal("0.01"))
    if bank_df.empty:
        return {}
    months = sorted(bank_df["month"].unique().tolist())
    result: dict[str, dict[str, float]] = {}
    running_open = init_bal
    for m in months:
        m_df = bank_df[bank_df["month"] == m]
        credits = sum((Decimal(str(x)) for x in m_df["credit"]), Decimal("0.00")).quantize(Decimal("0.01"))
        debits = sum((Decimal(str(x)) for x in m_df["debit"]), Decimal("0.00")).quantize(Decimal("0.01"))
        net_cf = (credits - debits).quantize(Decimal("0.01"))
        closing = (running_open + net_cf).quantize(Decimal("0.01"))
        result[m] = {
            "opening": float(running_open),
            "credits": float(credits),
            "debits": float(debits),
            "net_cash_flow": float(net_cf),
            "closing": float(closing),
        }
        running_open = closing
    return result
