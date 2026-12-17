# Zenalyst Mini MIS Dashboard — 5-Minute Demo Script

## 0:00–0:30 — Project Introduction & Architecture
- Show project root (`app/`, `alembic/`, `tests/`, `run.py`, `docker-compose.yml`).
- Explain the 3-source reconciliation problem (SAP invoices, Tally vouchers, Bank statement) and the 11-table PostgreSQL schema.

## 0:30–1:15 — One-Command Pipeline Execution
- Run:
  ```bash
  docker compose run --rm app python run.py --input Zenalyst_MIS_Assignment_Data --output data/processed
  ```
- Highlight idempotent ingestion (0 duplicates on re-run), Stage A/B/C execution, and atomic export of `matches.csv`, `exceptions.csv`, and `mis_summary.json`.

## 1:15–2:00 — Generated Output Files
- Open `data/processed/mis_summary.json` (show `2026-07`, `2026-08`, `2026-09` metrics and `top_5_vendors`).
- Open `data/processed/matches.csv` and `data/processed/exceptions.csv` to show exact schemas and audit reasons.

## 2:00–3:30 — Streamlit MIS Dashboard & Month Filter
- Launch:
  ```bash
  docker compose run --rm -p 8501:8501 app streamlit run app/dashboard/dashboard.py --server.address 0.0.0.0
  ```
- Walk through **Executive Overview**, **Revenue and Expenses**, **Cash Flow and Bank Position** (showing rolled-forward monthly opening/closing balances), and **Receivables and Payables** (persisted cash + TDS allocations).

## 3:30–4:30 — Reconciliation & Exceptions
- Show **Reconciliation Overview** (Exact, Fuzzy, Pending Reviews, Confidence Range slider, Confidence Distribution).
- Show **Exceptions and Pending Reviews** and **Transaction Explorer** (bounded search).

## 4:30–5:00 — Matching Methodology & Design Decisions
- Summarize `Decimal` precision, `review`-only safety for ambiguous/low-confidence candidates, `Journal` exclusion from SAP allocations, and `DESIGN_NOTE.md` scaling to 50 clients × 10 lakh txns/month.
