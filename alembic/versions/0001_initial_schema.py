"""Initial schema for all 11 tables

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "parties",
        sa.Column("party_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sap_party_code", sa.String(length=32), nullable=True),
        sa.Column("canonical_name", sa.Text(), nullable=False),
        sa.Column("party_type", sa.String(length=16), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("party_id"),
        sa.UniqueConstraint("sap_party_code"),
    )
    op.create_index("idx_parties_normalized_name", "parties", ["normalized_name"])

    op.create_table(
        "party_aliases",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("party_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("alias_name", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["party_id"], ["parties.party_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "alias_name", name="uq_party_alias_source_name"),
    )

    op.create_table(
        "opening_balances",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_name", sa.String(length=128), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("tally_opening_balance", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("bank_opening_balance", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_name", "effective_date", name="uq_opening_balance_account_date"),
    )

    op.create_table(
        "sap_invoices",
        sa.Column("doc_no", sa.String(length=32), nullable=False),
        sa.Column("posting_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("doc_type", sa.String(length=16), nullable=False),
        sa.Column("party_id", sa.Integer(), nullable=False),
        sa.Column("party_name", sa.Text(), nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=True),
        sa.Column("net_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("gst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("gross_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("month", sa.CHAR(length=7), nullable=False),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("row_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["party_id"], ["parties.party_id"]),
        sa.PrimaryKeyConstraint("doc_no"),
    )
    op.create_index("idx_sap_posting_date", "sap_invoices", ["posting_date"])
    op.create_index("idx_sap_month", "sap_invoices", ["month"])
    op.create_index("idx_sap_month_doc_type", "sap_invoices", ["month", "doc_type"])
    op.create_index("idx_sap_reference", "sap_invoices", ["reference"])
    op.create_index("idx_sap_gross_amount", "sap_invoices", ["gross_amount"])

    op.create_table(
        "tally_vouchers",
        sa.Column("voucher_no", sa.String(length=32), nullable=False),
        sa.Column("txn_date", sa.Date(), nullable=False),
        sa.Column("voucher_type", sa.String(length=16), nullable=False),
        sa.Column("party_id", sa.Integer(), nullable=True),
        sa.Column("party_ledger", sa.Text(), nullable=True),
        sa.Column("narration", sa.Text(), nullable=True),
        sa.Column("debit", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("credit", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("month", sa.CHAR(length=7), nullable=False),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("row_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["party_id"], ["parties.party_id"]),
        sa.PrimaryKeyConstraint("voucher_no"),
    )
    op.create_index("idx_tally_txn_date", "tally_vouchers", ["txn_date"])
    op.create_index("idx_tally_month", "tally_vouchers", ["month"])
    op.create_index("idx_tally_amount", "tally_vouchers", ["amount"])
    op.create_index("idx_tally_direction_txn_date", "tally_vouchers", ["direction", "txn_date"])

    op.create_table(
        "bank_transactions",
        sa.Column("txn_id", sa.String(length=32), nullable=False),
        sa.Column("txn_date", sa.Date(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("ref_cheque_no", sa.String(length=64), nullable=True),
        sa.Column("debit", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("credit", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("balance", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("month", sa.CHAR(length=7), nullable=False),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("row_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("txn_id"),
    )
    op.create_index("idx_bank_txn_date", "bank_transactions", ["txn_date"])
    op.create_index("idx_bank_month", "bank_transactions", ["month"])
    op.create_index("idx_bank_amount", "bank_transactions", ["amount"])
    op.create_index("idx_bank_direction_txn_date", "bank_transactions", ["direction", "txn_date"])

    op.create_table(
        "reconciliation_groups",
        sa.Column("match_id", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("match_id"),
    )

    op.create_table(
        "reconciliation_links",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("match_id", sa.String(length=16), nullable=False),
        sa.Column("left_source", sa.String(length=16), nullable=False),
        sa.Column("left_id", sa.String(length=32), nullable=False),
        sa.Column("right_source", sa.String(length=16), nullable=False),
        sa.Column("right_id", sa.String(length=32), nullable=False),
        sa.Column("match_type", sa.String(length=16), nullable=False),
        sa.Column("confidence", sa.Numeric(precision=3, scale=2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("needs_revalidation", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["match_id"], ["reconciliation_groups.match_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("left_source", "left_id", "right_source", "right_id", name="uq_reconciliation_link_pair"),
    )
    op.create_index("idx_reconciliation_left", "reconciliation_links", ["left_source", "left_id"])
    op.create_index("idx_reconciliation_right", "reconciliation_links", ["right_source", "right_id"])
    op.create_index("idx_reconciliation_match_type", "reconciliation_links", ["match_type"])

    op.create_table(
        "payment_allocations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sap_doc_no", sa.String(length=32), nullable=False),
        sa.Column("tally_voucher_no", sa.String(length=32), nullable=False),
        sa.Column("allocated_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tds_deducted", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.CheckConstraint("allocated_amount > 0", name="ck_payment_allocation_positive"),
        sa.ForeignKeyConstraint(["sap_doc_no"], ["sap_invoices.doc_no"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tally_voucher_no"], ["tally_vouchers.voucher_no"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sap_doc_no", "tally_voucher_no", name="uq_payment_allocation_pair"),
    )

    op.create_table(
        "bank_allocations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tally_voucher_no", sa.String(length=32), nullable=False),
        sa.Column("bank_txn_id", sa.String(length=32), nullable=False),
        sa.Column("allocated_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("allocation_type", sa.String(length=32), nullable=False),
        sa.CheckConstraint("allocated_amount > 0", name="ck_bank_allocation_positive"),
        sa.ForeignKeyConstraint(["bank_txn_id"], ["bank_transactions.txn_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tally_voucher_no"], ["tally_vouchers.voucher_no"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tally_voucher_no", "bank_txn_id", name="uq_bank_allocation_pair"),
    )

    op.create_table(
        "exceptions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("record_id", sa.String(length=32), nullable=False),
        sa.Column("exception_type", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "record_id", name="uq_exception_source_record"),
    )


def downgrade() -> None:
    op.drop_table("exceptions")
    op.drop_table("bank_allocations")
    op.drop_table("payment_allocations")
    op.drop_index("idx_reconciliation_match_type", table_name="reconciliation_links")
    op.drop_index("idx_reconciliation_right", table_name="reconciliation_links")
    op.drop_index("idx_reconciliation_left", table_name="reconciliation_links")
    op.drop_table("reconciliation_links")
    op.drop_table("reconciliation_groups")
    op.drop_index("idx_bank_direction_txn_date", table_name="bank_transactions")
    op.drop_index("idx_bank_amount", table_name="bank_transactions")
    op.drop_index("idx_bank_month", table_name="bank_transactions")
    op.drop_index("idx_bank_txn_date", table_name="bank_transactions")
    op.drop_table("bank_transactions")
    op.drop_index("idx_tally_direction_txn_date", table_name="tally_vouchers")
    op.drop_index("idx_tally_amount", table_name="tally_vouchers")
    op.drop_index("idx_tally_month", table_name="tally_vouchers")
    op.drop_index("idx_tally_txn_date", table_name="tally_vouchers")
    op.drop_table("tally_vouchers")
    op.drop_index("idx_sap_gross_amount", table_name="sap_invoices")
    op.drop_index("idx_sap_reference", table_name="sap_invoices")
    op.drop_index("idx_sap_month_doc_type", table_name="sap_invoices")
    op.drop_index("idx_sap_month", table_name="sap_invoices")
    op.drop_index("idx_sap_posting_date", table_name="sap_invoices")
    op.drop_table("sap_invoices")
    op.drop_table("opening_balances")
    op.drop_table("party_aliases")
    op.drop_index("idx_parties_normalized_name", table_name="parties")
    op.drop_table("parties")
