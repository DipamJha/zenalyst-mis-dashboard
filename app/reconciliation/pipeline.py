import argparse
import sys
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.ingestion.service import ingest_all
from app.reconciliation.outputs import export_all_outputs
from app.reconciliation.stage_a import run_stage_a
from app.reconciliation.stage_b import run_stage_b
from app.reconciliation.stage_c import run_stage_c


def run_pipeline(
    db: Session,
    output_dir: Path,
    input_dir: Path | None = None,
    run_ingest: bool = False,
) -> dict[str, Path]:
    """Run reconciliation pipeline (optional ingest -> Stage A -> Stage B -> Stage C -> exports)."""
    try:
        if run_ingest:
            if input_dir is None:
                raise ValueError("input_dir is required when run_ingest=True")
            ingest_all(db, input_dir)

        next_id = run_stage_a(db, match_counter_start=1)
        run_stage_b(db, match_counter_start=next_id)
        run_stage_c(db)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return export_all_outputs(db, output_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zenalyst MIS Reconciliation Pipeline CLI")
    parser.add_argument("--input", type=Path, default=None, help="Input folder containing CSVs and opening_balances.json")
    parser.add_argument("--output", type=Path, required=True, help="Output folder for matches.csv, exceptions.csv, mis_summary.json")
    parser.add_argument("--ingest", action="store_true", help="Run ingestion before reconciliation")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        paths = run_pipeline(db, output_dir=args.output, input_dir=args.input, run_ingest=args.ingest)
        for k, p in paths.items():
            print(f"Exported {k}: {p}")
        return 0
    except Exception as exc:
        print(f"Pipeline failed: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
