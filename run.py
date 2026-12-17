import argparse
import sys
from pathlib import Path

from app.core.database import SessionLocal
from app.reconciliation.pipeline import run_pipeline

REQUIRED_FILES = (
    "sap_invoices.csv",
    "tally_vouchers.csv",
    "bank_statement.csv",
    "opening_balances.json",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zenalyst Mini MIS Dashboard — One-Command Runner")
    parser.add_argument("--input", type=Path, required=True, help="Folder containing source CSVs and opening_balances.json")
    parser.add_argument("--output", type=Path, required=True, help="Output folder for matches.csv, exceptions.csv, mis_summary.json")
    args = parser.parse_args(argv)

    if not args.input.exists() or not args.input.is_dir():
        print(f"Error: input folder does not exist or is not a directory: {args.input}", file=sys.stderr)
        return 1

    missing = [f for f in REQUIRED_FILES if not (args.input / f).is_file()]
    if missing:
        print(f"Error: missing required source file(s) in {args.input}: {', '.join(missing)}", file=sys.stderr)
        return 1

    args.output.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        paths = run_pipeline(db, output_dir=args.output, input_dir=args.input, run_ingest=True)
        for name, path in paths.items():
            print(f"Exported {name}: {path}")
        return 0
    except Exception as exc:
        print(f"Pipeline failed: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
