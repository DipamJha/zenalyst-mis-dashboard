import csv
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.allocation import BankAllocation, PaymentAllocation
from app.models.bank_transaction import BankTransaction
from app.models.exception import ExceptionRecord
from app.models.reconciliation import ReconciliationLink
from app.models.sap_invoice import SapInvoice
from app.models.tally_voucher import TallyVoucher


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    os.replace(tmp_path, path)


def export_matches_csv(db: Session, output_dir: Path) -> Path:
    links = list(
        db.scalars(
            select(ReconciliationLink).order_by(
                ReconciliationLink.match_id,
                ReconciliationLink.left_source,
                ReconciliationLink.left_id,
                ReconciliationLink.right_source,
                ReconciliationLink.right_id,
            )
        ).all()
    )
    out_path = output_dir / "matches.csv"
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".csv.tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["match_id", "left_source", "left_id", "right_source", "right_id", "match_type", "confidence", "reason"])
        for l in links:
            writer.writerow([
                l.match_id,
                l.left_source,
                l.left_id,
                l.right_source,
                l.right_id,
                l.match_type,
                f"{Decimal(l.confidence):.2f}",
                l.reason,
            ])
    os.replace(tmp_path, out_path)
    return out_path


def export_exceptions_csv(db: Session, output_dir: Path) -> Path:
    excs = list(
        db.scalars(
            select(ExceptionRecord).order_by(
                ExceptionRecord.source,
                ExceptionRecord.record_id,
            )
        ).all()
    )
    out_path = output_dir / "exceptions.csv"
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".csv.tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["source", "record_id", "exception_type", "note"])
        for e in excs:
            writer.writerow([e.source, e.record_id, e.exception_type, e.note])
    os.replace(tmp_path, out_path)
    return out_path


def compute_mis_summary(db: Session) -> dict[str, Any]:
    sap_rows = list(db.scalars(select(SapInvoice)).all())
    tally_rows = list(db.scalars(select(TallyVoucher)).all())
    bank_rows = list(db.scalars(select(BankTransaction).order_by(BankTransaction.txn_date, BankTransaction.txn_id)).all())
    pay_allocs = list(db.scalars(select(PaymentAllocation)).all())
    bank_allocs = list(db.scalars(select(BankAllocation)).all())

    months = sorted({r.month for r in bank_rows} | {r.month for r in sap_rows if r.month >= "2026-07"})
    tally_date_map = {t.voucher_no: t.txn_date.strftime("%Y-%m") for t in tally_rows}
    bank_linked_ids = {ba.bank_txn_id for ba in bank_allocs}

    summary: dict[str, Any] = {}
    for m in months:
        rev = sum((s.net_amount for s in sap_rows if s.month == m and s.doc_type == "Sales"), Decimal("0.00"))
        exp = sum((s.net_amount for s in sap_rows if s.month == m and s.doc_type == "Purchase"), Decimal("0.00"))

        m_bank = [b for b in bank_rows if b.month == m]
        net_cf = sum((b.credit - b.debit for b in m_bank), Decimal("0.00"))
        closing_bal = m_bank[-1].balance if m_bank else Decimal("0.00")

        # Receivables & payables outstanding as of month end m
        rec_out = Decimal("0.00")
        pay_out = Decimal("0.00")
        for s in sap_rows:
            if s.month > m:
                continue
            settled = sum(
                (pa.allocated_amount + pa.tds_deducted for pa in pay_allocs if pa.sap_doc_no == s.doc_no and tally_date_map.get(pa.tally_voucher_no, "9999-99") <= m),
                Decimal("0.00"),
            )
            if settled < s.gross_amount:
                if s.doc_type == "Sales":
                    rec_out += s.gross_amount
                elif s.doc_type == "Purchase":
                    pay_out += s.gross_amount

        vendor_totals: dict[str, Decimal] = {}
        for s in sap_rows:
            if s.month == m and s.doc_type == "Purchase":
                vendor_totals[s.party_name] = vendor_totals.get(s.party_name, Decimal("0.00")) + s.net_amount
        top_5 = [
            {"vendor": v, "net_amount": float(amt.quantize(Decimal("0.01")))}
            for v, amt in sorted(vendor_totals.items(), key=lambda x: (-x[1], x[0]))[:5]
        ]

        unrec = [b for b in m_bank if b.txn_id not in bank_linked_ids]
        summary[m] = {
            "revenue": float(rev.quantize(Decimal("0.01"))),
            "expenses": float(exp.quantize(Decimal("0.01"))),
            "net_cash_flow": float(net_cf.quantize(Decimal("0.01"))),
            "closing_bank_balance": float(closing_bal.quantize(Decimal("0.01"))),
            "receivables_outstanding": float(rec_out.quantize(Decimal("0.01"))),
            "payables_outstanding": float(pay_out.quantize(Decimal("0.01"))),
            "top_5_vendors": top_5,
            "unreconciled_count": len(unrec),
            "unreconciled_amount": float(sum((b.amount for b in unrec), Decimal("0.00")).quantize(Decimal("0.01"))),
        }
    return summary


def export_mis_summary_json(db: Session, output_dir: Path) -> Path:
    summary = compute_mis_summary(db)
    out_path = output_dir / "mis_summary.json"
    _atomic_write_text(out_path, json.dumps(summary, indent=2))
    return out_path


def export_all_outputs(db: Session, output_dir: Path) -> dict[str, Path]:
    return {
        "matches": export_matches_csv(db, output_dir),
        "exceptions": export_exceptions_csv(db, output_dir),
        "mis_summary": export_mis_summary_json(db, output_dir),
    }
