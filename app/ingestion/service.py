import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.ingestion.readers import read_csv_rows, read_json
from app.ingestion.upsert import (
    upsert_bank_transaction,
    upsert_opening_balance,
    upsert_sap_invoice,
    upsert_tally_voucher,
)
from app.ingestion.validators import (
    validate_bank_row,
    validate_opening_balance,
    validate_sap_row,
    validate_tally_row,
)


@dataclass
class SourceStats:
    processed: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    rejected: int = 0
    rejections: list[tuple[str, str]] = field(default_factory=list)


def _ingest_csv_source(
    db: Session,
    rows: list[dict[str, str]],
    validator,
    upserter,
    id_col: str,
) -> SourceStats:
    stats = SourceStats()
    seen_ids: set[str] = set()
    for row in rows:
        stats.processed += 1
        rec_id = (row.get(id_col) or "").strip() or f"row_{stats.processed}"
        if rec_id in seen_ids:
            stats.rejected += 1
            stats.rejections.append((rec_id, f"Duplicate {id_col} in input file"))
            continue
        ok, reason, parsed = validator(row)
        if not ok or parsed is None:
            stats.rejected += 1
            stats.rejections.append((rec_id, reason or "Validation failed"))
            continue
        seen_ids.add(rec_id)
        outcome = upserter(db, parsed, row)
        setattr(stats, outcome, getattr(stats, outcome) + 1)
    return stats


def ingest_all(
    db: Session, input_dir: Path, sources: list[str] | None = None
) -> dict[str, SourceStats]:
    selected = set(sources or ["opening_balances", "sap", "tally", "bank"])
    results: dict[str, SourceStats] = {}

    try:
        if "opening_balances" in selected:
            ob_data = read_json(input_dir / "opening_balances.json")
            st = SourceStats(processed=1)
            ok, reason, parsed = validate_opening_balance(ob_data)
            if not ok or parsed is None:
                st.rejected += 1
                st.rejections.append(("opening_balances", reason or "Invalid opening balance"))
            else:
                outcome = upsert_opening_balance(db, parsed)
                setattr(st, outcome, getattr(st, outcome) + 1)
            results["opening_balances"] = st

        if "sap" in selected:
            rows = read_csv_rows(input_dir / "sap_invoices.csv")
            results["sap"] = _ingest_csv_source(
                db, rows, validate_sap_row, upsert_sap_invoice, "Document No"
            )

        if "tally" in selected:
            rows = read_csv_rows(input_dir / "tally_vouchers.csv")
            results["tally"] = _ingest_csv_source(
                db, rows, validate_tally_row, upsert_tally_voucher, "Voucher No"
            )

        if "bank" in selected:
            rows = read_csv_rows(input_dir / "bank_statement.csv")
            results["bank"] = _ingest_csv_source(
                db, rows, validate_bank_row, upsert_bank_transaction, "Txn ID"
            )

        db.commit()
    except Exception:
        db.rollback()
        raise

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Zenalyst MIS Data Ingestion CLI")
    parser.add_argument(
        "--input",
        type=Path,
        default=Path("Zenalyst_MIS_Assignment_Data"),
        help="Directory containing source CSVs and opening_balances.json",
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        choices=["opening_balances", "sap", "tally", "bank"],
        help="Optional subset of sources to ingest",
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        results = ingest_all(db, args.input, args.sources)
        for src, st in results.items():
            print(
                f"[{src}] processed={st.processed} inserted={st.inserted} "
                f"updated={st.updated} unchanged={st.unchanged} rejected={st.rejected}"
            )
            for rec_id, reason in st.rejections[:5]:
                print(f"  REJECTED {rec_id}: {reason}")
        return 0
    except Exception as exc:
        print(f"Ingestion failed: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
