from pathlib import Path

from app.dashboard.queries import (
    load_bank_transactions,
    load_bounded_table,
    load_exceptions,
    load_matches,
    load_mis_summary,
    load_opening_balance,
    load_payment_allocations,
    load_sap_invoices,
)


def test_dashboard_queries_and_bounded_explorer() -> None:
    mis = load_mis_summary(Path("data/processed/mis_summary.json"))
    assert "2026-07" in mis
    assert load_opening_balance() == 36450000.0
    assert len(load_sap_invoices()) > 0
    assert len(load_bank_transactions()) > 0
    assert len(load_payment_allocations()) >= 0
    assert len(load_matches()) > 0
    assert len(load_exceptions()) > 0
    assert len(load_bounded_table("sap_invoices", limit=10)) <= 10


def test_monthly_opening_balance_roll_forward() -> None:
    import pandas as pd
    from app.dashboard.queries import compute_monthly_bank_balances

    df = pd.DataFrame([
        {"month": "2026-07", "credit": 1000.0, "debit": 400.0},
        {"month": "2026-08", "credit": 500.0, "debit": 200.0},
        {"month": "2026-09", "credit": 0.0, "debit": 0.0},
    ])
    bals = compute_monthly_bank_balances(df, 36450000.0)
    assert bals["2026-07"]["opening"] == 36450000.0
    assert bals["2026-07"]["closing"] == 36450600.0
    assert bals["2026-08"]["opening"] == bals["2026-07"]["closing"]
    assert bals["2026-08"]["closing"] == 36450900.0
    assert bals["2026-09"]["opening"] == bals["2026-08"]["closing"]
    assert bals["2026-09"]["closing"] == bals["2026-08"]["closing"]
