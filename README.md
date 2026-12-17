# Zenalyst Mini MIS Dashboard

An automated financial reconciliation and Monthly Management Information System (MIS) dashboard built with **Python 3.12**, **PostgreSQL 16**, **SQLAlchemy 2.0**, **Alembic**, **FastAPI**, and **Streamlit**.

---

## 1. Architecture & Tech Stack
- **Database:** PostgreSQL 16 (11 normalized tables managed via SQLAlchemy 2.0 & Alembic)
- **Ingestion (`app/ingestion/`):** Idempotent CSV/JSON ingestion with SHA-256 `row_hash`, `JSONB` `raw_payload`, `Decimal` monetary parsing, and multi-format date normalization.
- **Reconciliation (`app/reconciliation/`):**
  - **Stage A (`stage_a.py`):** SAP ↔ Tally matching (exact reference, fuzzy party/TDS/date, `PART` partial settlements, combined 1-to-many subsets).
  - **Stage B (`stage_b.py`):** Tally ↔ Bank matching (exact amount/party/date window, `Journal` bank charges & interest, combined 1-to-many subsets, `review` amount mismatches).
  - **Stage C (`stage_c.py`, `exceptions.py`):** End-to-end `SAP → Tally → Bank` chain tracing, 4 financial invariant checks, and exception classification (`amount_mismatch`, `duplicate`, `needs_review`, `unmatched`).
  - **Outputs (`outputs.py`):** Deterministic UTF-8 atomic exports (`matches.csv`, `exceptions.csv`, `mis_summary.json`).
- **API & Dashboard:** FastAPI (`/health` in `app/main.py`) and 8-page Streamlit dashboard (`app/dashboard/dashboard.py`).

---

## 2. Quick Start (Docker Compose)

```bash
# 1. Configure environment
cp .env.example .env

# 2. Start PostgreSQL 16
docker compose up -d db

# 3. Run Alembic migrations
docker compose run --rm app python -m alembic upgrade head

# 4. Run the one-command pipeline (ingest + reconcile + export)
docker compose run --rm app python run.py --input Zenalyst_MIS_Assignment_Data --output data/processed

# 5. Launch the 8-page Streamlit dashboard (http://localhost:8501)
docker compose run --rm -p 8501:8501 app streamlit run app/dashboard/dashboard.py --server.address 0.0.0.0
```

---

## 3. One-Command CLI
```bash
python run.py --input <input_folder> --output <output_folder>
```
- **Required inputs:** `sap_invoices.csv`, `tally_vouchers.csv`, `bank_statement.csv`, `opening_balances.json`.
- **Outputs:** `matches.csv`, `exceptions.csv`, `mis_summary.json` (keyed by `"2026-07"`, `"2026-08"`, `"2026-09"`).

---

## 4. Testing
```bash
docker compose run --rm app python -m pytest -v
```
- **Verified Suite:** 93 tests covering models, ingestion, scoring, allocations, Stage A/B/C, exceptions, outputs, pipeline, CLI, and dashboard.
