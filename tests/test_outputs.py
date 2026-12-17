import csv
import json
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.reconciliation.outputs import export_all_outputs


def test_outputs_export_schemas_and_determinism(tmp_path: Path) -> None:
    db: Session = SessionLocal()
    try:
        paths1 = export_all_outputs(db, tmp_path / "run1")
        paths2 = export_all_outputs(db, tmp_path / "run2")

        with open(paths1["matches"], "r", encoding="utf-8") as f:
            header = next(csv.reader(f))
            assert header == ["match_id", "left_source", "left_id", "right_source", "right_id", "match_type", "confidence", "reason"]

        with open(paths1["exceptions"], "r", encoding="utf-8") as f:
            header = next(csv.reader(f))
            assert header == ["source", "record_id", "exception_type", "note"]

        assert paths1["matches"].read_text(encoding="utf-8") == paths2["matches"].read_text(encoding="utf-8")
        assert paths1["exceptions"].read_text(encoding="utf-8") == paths2["exceptions"].read_text(encoding="utf-8")
        assert paths1["mis_summary"].read_text(encoding="utf-8") == paths2["mis_summary"].read_text(encoding="utf-8")

        summary = json.loads(paths1["mis_summary"].read_text(encoding="utf-8"))
        assert isinstance(summary, dict)
    finally:
        db.close()
