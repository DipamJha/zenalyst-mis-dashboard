import pandas as pd
import streamlit as st

from app.dashboard.queries import (
    compute_monthly_bank_balances,
    load_bank_transactions,
    load_bounded_table,
    load_exceptions,
    load_matches,
    load_mis_summary,
    load_opening_balance,
    load_payment_allocations,
    load_sap_invoices,
)

st.set_page_config(page_title="Zenalyst Mini MIS Dashboard", layout="wide")
st.title("Zenalyst Mini MIS Dashboard")

mis = load_mis_summary()
sap_df = load_sap_invoices()
bank_df = load_bank_transactions()
opening_bal = load_opening_balance()
alloc_df = load_payment_allocations()
matches_df = load_matches()
exc_df = load_exceptions()

months = sorted(mis.keys()) if mis else sorted(bank_df["month"].unique().tolist())

page = st.sidebar.radio(
    "Navigation",
    [
        "1. Executive Overview",
        "2. Revenue and Expenses",
        "3. Cash Flow and Bank Position",
        "4. Receivables and Payables",
        "5. Reconciliation Overview",
        "6. Exceptions and Pending Reviews",
        "7. Transaction Explorer",
        "8. Reports and Downloads",
    ],
)

selected_month = st.sidebar.selectbox("Month", months, index=0 if months else None)


def fmt_inr(val: float) -> str:
    return f"₹{val:,.2f}"


if page == "1. Executive Overview" and selected_month and selected_month in mis:
    m = mis[selected_month]
    st.subheader(f"Executive Overview — {selected_month}")

    total_bank = len(bank_df[bank_df["month"] == selected_month])
    reconciled_pct = ((total_bank - m["unreconciled_count"]) / total_bank * 100) if total_bank else 0.0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Revenue (Net)", fmt_inr(m["revenue"]))
    c2.metric("Expenses (Net)", fmt_inr(m["expenses"]))
    c3.metric("Net Cash Flow", fmt_inr(m["net_cash_flow"]))
    c4.metric("Reconciliation %", f"{reconciled_pct:.1f}%")

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("Opening Bank Balance", fmt_inr(opening_bal))
    c6.metric("Closing Bank Balance", fmt_inr(m["closing_bank_balance"]))
    c7.metric("Receivables Outstanding", fmt_inr(m["receivables_outstanding"]))
    c8.metric("Payables Outstanding", fmt_inr(m["payables_outstanding"]))

    st.metric("Unreconciled Bank Amount", f"{fmt_inr(m['unreconciled_amount'])} ({m['unreconciled_count']} txns)")

    trend_df = pd.DataFrame(
        [
            {
                "Month": k,
                "Revenue": v["revenue"],
                "Expenses": v["expenses"],
                "Net Cash Flow": v["net_cash_flow"],
            }
            for k, v in sorted(mis.items())
        ]
    ).set_index("Month")
    st.subheader("Monthly Revenue vs Expenses")
    st.bar_chart(trend_df[["Revenue", "Expenses"]])
    st.subheader("Monthly Net Cash Flow")
    st.line_chart(trend_df[["Net Cash Flow"]])

elif page == "2. Revenue and Expenses":
    st.subheader(f"Revenue & Expenses — {selected_month}")
    m_sap = sap_df[sap_df["month"] == selected_month]
    sales = m_sap[m_sap["doc_type"] == "Sales"]
    purchases = m_sap[m_sap["doc_type"] == "Purchase"]

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Sales (Net)", fmt_inr(sales["net_amount"].sum()))
    c2.metric("Sales GST", fmt_inr(sales["gst_amount"].sum()))
    c3.metric("Purchases (Net)", fmt_inr(purchases["net_amount"].sum()))
    c4.metric("Purchases GST", fmt_inr(purchases["gst_amount"].sum()))

    doc_filter = st.radio("Document Type", ["All", "Sales", "Purchase"], horizontal=True)
    view_df = m_sap if doc_filter == "All" else m_sap[m_sap["doc_type"] == doc_filter]
    st.dataframe(view_df, use_container_width=True)

elif page == "3. Cash Flow and Bank Position":
    st.subheader(f"Cash Flow & Bank Position — {selected_month}")
    monthly_bals = compute_monthly_bank_balances(bank_df, opening_bal)
    m_bal = monthly_bals.get(selected_month, {"opening": opening_bal, "credits": 0.0, "debits": 0.0, "closing": opening_bal})
    m_bank = bank_df[bank_df["month"] == selected_month]

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(f"Opening Balance ({selected_month})", fmt_inr(m_bal["opening"]))
    c2.metric("Total Credits (In)", fmt_inr(m_bal["credits"]))
    c3.metric("Total Debits (Out)", fmt_inr(m_bal["debits"]))
    c4.metric(f"Closing Balance ({selected_month})", fmt_inr(m_bal["closing"]))

    st.dataframe(m_bank, use_container_width=True)

elif page == "4. Receivables and Payables":
    st.subheader("Receivables & Payables (Persisted Allocations)")
    settled = alloc_df.groupby("sap_doc_no", as_index=False)[["allocated_amount", "tds_deducted"]].sum()
    merged = sap_df.merge(settled, left_on="doc_no", right_on="sap_doc_no", how="left").fillna(0.0)
    merged["outstanding"] = (merged["gross_amount"] - merged["allocated_amount"] - merged["tds_deducted"]).clip(lower=0.0)

    tab1, tab2 = st.tabs(["Receivables (Sales)", "Payables (Purchases)"])
    for tab, dtype in [(tab1, "Sales"), (tab2, "Purchase")]:
        with tab:
            sub = merged[merged["doc_type"] == dtype]
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Total Gross", fmt_inr(sub["gross_amount"].sum()))
            c2.metric("Cash Settled", fmt_inr(sub["allocated_amount"].sum()))
            c3.metric("TDS Deducted", fmt_inr(sub["tds_deducted"].sum()))
            c4.metric("Outstanding", fmt_inr(sub["outstanding"].sum()))
            party_grp = sub.groupby("party_name", as_index=False)[["gross_amount", "allocated_amount", "tds_deducted", "outstanding"]].sum()
            st.dataframe(party_grp.sort_values("outstanding", ascending=False), use_container_width=True)

elif page == "5. Reconciliation Overview":
    st.subheader("Reconciliation Overview")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Exact Matches", int((matches_df["match_type"] == "exact").sum()))
    c2.metric("Fuzzy Matches", int((matches_df["match_type"] == "fuzzy").sum()))
    c3.metric("Pending Reviews", int((matches_df["match_type"] == "review").sum()))
    avg_conf = float(matches_df["confidence"].mean()) if not matches_df.empty else 0.0
    c4.metric("Avg Match Confidence", f"{avg_conf:.2f}")

    mtype_filter = st.multiselect("Match Type", ["exact", "fuzzy", "review"], default=["exact", "fuzzy", "review"])
    src_filter = st.multiselect("Left Source", ["sap", "tally"], default=["sap", "tally"])
    conf_range = st.slider("Confidence Range", 0.0, 1.0, (0.0, 1.0), step=0.05)
    filtered = matches_df[
        matches_df["match_type"].isin(mtype_filter)
        & matches_df["left_source"].isin(src_filter)
        & (matches_df["confidence"] >= conf_range[0])
        & (matches_df["confidence"] <= conf_range[1])
    ]
    st.dataframe(filtered, use_container_width=True)

    st.subheader("Match Confidence Distribution")
    if not filtered.empty:
        st.bar_chart(filtered["confidence"].value_counts().sort_index())

    st.subheader("Pending Reviews")
    pending_df = matches_df[matches_df["match_type"] == "review"]
    st.dataframe(pending_df, use_container_width=True)

elif page == "6. Exceptions and Pending Reviews":
    st.subheader("Exceptions & Pending Reviews")
    etype = st.multiselect("Exception Type", exc_df["exception_type"].unique().tolist(), default=exc_df["exception_type"].unique().tolist())
    view_exc = exc_df[exc_df["exception_type"].isin(etype)]
    st.dataframe(view_exc, use_container_width=True)

elif page == "7. Transaction Explorer":
    st.subheader("Transaction Explorer")
    table_choice = st.selectbox(
        "Table",
        [
            "sap_invoices",
            "tally_vouchers",
            "bank_transactions",
            "reconciliation_links",
            "payment_allocations",
            "bank_allocations",
        ],
    )
    search_q = st.text_input("Search (ID, party, reference, narration)")
    row_limit = st.slider("Max rows", 50, 500, 200, step=50)
    df_view = load_bounded_table(table_choice, limit=row_limit, search=search_q)
    st.dataframe(df_view, use_container_width=True)

elif page == "8. Reports and Downloads":
    from pathlib import Path
    st.subheader("Reports & Downloads")
    for label, fpath, mime in [
        ("Download matches.csv", Path("data/processed/matches.csv"), "text/csv"),
        ("Download exceptions.csv", Path("data/processed/exceptions.csv"), "text/csv"),
        ("Download mis_summary.json", Path("data/processed/mis_summary.json"), "application/json"),
    ]:
        if fpath.exists():
            st.download_button(label, data=fpath.read_bytes(), file_name=fpath.name, mime=mime)

    settled = alloc_df.groupby("sap_doc_no", as_index=False)[["allocated_amount", "tds_deducted"]].sum()
    merged = sap_df.merge(settled, left_on="doc_no", right_on="sap_doc_no", how="left").fillna(0.0)
    merged["outstanding"] = (merged["gross_amount"] - merged["allocated_amount"] - merged["tds_deducted"]).clip(lower=0.0)

    rec_csv = merged[merged["doc_type"] == "Sales"].to_csv(index=False).encode("utf-8")
    pay_csv = merged[merged["doc_type"] == "Purchase"].to_csv(index=False).encode("utf-8")
    cf_csv = bank_df[bank_df["month"] == selected_month].to_csv(index=False).encode("utf-8") if selected_month else bank_df.to_csv(index=False).encode("utf-8")

    st.download_button("Download Receivables Report (CSV)", data=rec_csv, file_name="receivables_report.csv", mime="text/csv")
    st.download_button("Download Payables Report (CSV)", data=pay_csv, file_name="payables_report.csv", mime="text/csv")
    st.download_button("Download Cash Flow Report (CSV)", data=cf_csv, file_name="cash_flow_report.csv", mime="text/csv")
