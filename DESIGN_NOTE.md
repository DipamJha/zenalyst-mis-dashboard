# Zenalyst Mini MIS Dashboard — Design Note

## 1. Current Architecture & Relational Schema (PostgreSQL 16)
The system separates **idempotent ingestion** (`app/ingestion/`), **multi-stage reconciliation** (`app/reconciliation/`), **deterministic exports** (`outputs.py`), and **visualization** (`app/dashboard/`), backed by 11 normalized PostgreSQL tables managed via SQLAlchemy 2.0 and Alembic:
- **Master & Opening Data:** `parties` (surrogate `party_id` PK, nullable unique `sap_party_code`), `party_aliases` (`UNIQUE(source, alias_name)`), `opening_balances` (`UNIQUE(account_name, effective_date)`).
- **Source Tables:** `sap_invoices` (`doc_no` PK), `tally_vouchers` (`voucher_no` PK), `bank_transactions` (`txn_id` PK) — each stores `NUMERIC(14,2)` monetary columns, `JSONB` `raw_payload`, `CHAR(64)` SHA-256 `row_hash`, and `updated_at`.
- **Reconciliation & Audit:** `reconciliation_groups` (`match_id` PK), `reconciliation_links` (`UNIQUE(left_source, left_id, right_source, right_id)`, `needs_revalidation`), `payment_allocations` (`CHECK(allocated_amount > 0)`, `tds_deducted`), `bank_allocations` (`CHECK(allocated_amount > 0)`), and `exceptions` (`UNIQUE(source, record_id)`).

## 2. Key Indexes & Why
- **Period & MIS Aggregation:** `sap_invoices(month, doc_type)`, `tally_vouchers(direction, txn_date)`, `bank_transactions(direction, txn_date)` accelerate monthly revenue/expense/cash-flow rollups.
- **Matching & Lookup:** `parties(normalized_name)`, `sap_invoices(reference)`, `sap_invoices(gross_amount)`, `tally_vouchers(amount)`, `bank_transactions(amount)`, and `reconciliation_links(left_source, left_id)` / `(right_source, right_id)` keep multi-pass candidate filtering fast without full-table scans.

## 3. Financial & Idempotency Safeguards
- **Idempotent Ingestion:** Identical re-imports (`row_hash` match) are no-ops; corrected rows update normalized fields and set `needs_revalidation=True` on linked `reconciliation_links`.
- **Allocation Safety:** `Decimal` arithmetic only, `SELECT ... FOR UPDATE` deterministic row locking, two-sided sum checks, `Journal` exclusion from SAP allocations, and `review` links never creating allocations.

## 4. Proposed Scaling Architecture (50 Clients × 10 Lakh Txns/Month)
*Note: The following describes proposed future scaling beyond the current single-tenant implementation:*
- **Multi-Tenancy:** Add `client_id` to all tables with PostgreSQL **Row-Level Security (RLS)** and composite PKs/indexes `(client_id, month, ...)`.
- **Partitioning:** Monthly **range partitioning** on `sap_invoices`, `tally_vouchers`, and `bank_transactions` by `posting_date`/`txn_date` (50 × 10L = 50M rows/month) so active month-end reconciliation only scans hot partitions.
- **Compute & Pooling:** PgBouncer transaction-level connection pooling, async worker queues (Celery/ARQ) per `client_id` for parallel ingestion/reconciliation, and materialized views for dashboard KPIs.
