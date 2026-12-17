from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.reconciliation.pipeline import run_pipeline


def test_pipeline_rollback_on_missing_input_dir(tmp_path: Path) -> None:
    db: Session = SessionLocal()
    try:
        with pytest.raises(FileNotFoundError):
            run_pipeline(db, output_dir=tmp_path / "out", input_dir=tmp_path / "missing", run_ingest=True)
        assert not (tmp_path / "out" / "matches.csv").exists()
    finally:
        db.close()
