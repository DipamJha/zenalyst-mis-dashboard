from pathlib import Path

from run import main


def test_cli_missing_input_folder_returns_nonzero(tmp_path: Path) -> None:
    rc = main(["--input", str(tmp_path / "does_not_exist"), "--output", str(tmp_path / "out")])
    assert rc != 0


def test_cli_missing_required_files_returns_nonzero(tmp_path: Path) -> None:
    in_dir = tmp_path / "partial_in"
    in_dir.mkdir()
    (in_dir / "sap_invoices.csv").write_text("Document No\n", encoding="utf-8")
    rc = main(["--input", str(in_dir), "--output", str(tmp_path / "out")])
    assert rc != 0


def test_cli_valid_run_creates_outputs(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    rc = main(["--input", "Zenalyst_MIS_Assignment_Data", "--output", str(out_dir)])
    assert rc == 0
    assert (out_dir / "matches.csv").is_file()
    assert (out_dir / "exceptions.csv").is_file()
    assert (out_dir / "mis_summary.json").is_file()
