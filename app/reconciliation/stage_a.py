from decimal import Decimal
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.allocation import PaymentAllocation
from app.models.reconciliation import ReconciliationGroup, ReconciliationLink
from app.models.sap_invoice import SapInvoice
from app.models.tally_voucher import TallyVoucher
from app.reconciliation.allocations import allocate_sap_tally
from app.reconciliation.scoring import (
    MatchScore,
    evaluate_tds_match,
    score_date_proximity,
    score_party,
    score_reference,
    score_sap_tally_candidate,
)

AMBIGUITY_MARGIN = Decimal("0.05")
MAX_SUBSET_SIZE = 6

_NEGATED_TDS_RE = re.compile(
    r"\b(no\s+tds|tds\s+not\s+deducted|tds\s+not\s+applicable|tds\s+not\s+required|without\s+tds)\b",
    re.IGNORECASE,
)
_POSITIVE_TDS_RE = re.compile(r"\btds\b", re.IGNORECASE)


def _has_positive_tds_evidence(narration: str | None) -> bool:
    s = narration or ""
    if _NEGATED_TDS_RE.search(s):
        return False
    return bool(_POSITIVE_TDS_RE.search(s))


def _load_sap_outstanding(db: Session, sap_invoices: list[SapInvoice]) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    rows = db.execute(
        select(
            PaymentAllocation.sap_doc_no,
            func.coalesce(func.sum(PaymentAllocation.allocated_amount), Decimal("0.00")),
            func.coalesce(func.sum(PaymentAllocation.tds_deducted), Decimal("0.00")),
        ).group_by(PaymentAllocation.sap_doc_no)
    ).all()
    cash_map = {doc_no: cash for doc_no, cash, _ in rows}
    tds_map = {doc_no: tds for doc_no, _, tds in rows}
    outst = {
        s.doc_no: s.gross_amount - cash_map.get(s.doc_no, Decimal("0.00")) - tds_map.get(s.doc_no, Decimal("0.00"))
        for s in sap_invoices
    }
    tds_used = {s.doc_no: tds_map.get(s.doc_no, Decimal("0.00")) for s in sap_invoices}
    return outst, tds_used


def _load_tally_available(db: Session, tally_vouchers: list[TallyVoucher]) -> dict[str, Decimal]:
    rows = db.execute(
        select(
            PaymentAllocation.tally_voucher_no,
            func.coalesce(func.sum(PaymentAllocation.allocated_amount), Decimal("0.00")),
        ).group_by(PaymentAllocation.tally_voucher_no)
    ).all()
    used_map = {vno: used for vno, used in rows}
    return {t.voucher_no: t.amount - used_map.get(t.voucher_no, Decimal("0.00")) for t in tally_vouchers}


def _clear_revalidation_and_review_links(db: Session) -> None:
    stale_links = list(
        db.scalars(
            select(ReconciliationLink).where(
                ReconciliationLink.left_source == "sap",
                ReconciliationLink.right_source == "tally",
                (ReconciliationLink.needs_revalidation.is_(True)) | (ReconciliationLink.match_type == "review"),
            )
        ).all()
    )
    affected_group_ids = {link.match_id for link in stale_links}
    for link in stale_links:
        if link.needs_revalidation:
            db.query(PaymentAllocation).filter(
                PaymentAllocation.sap_doc_no == link.left_id,
                PaymentAllocation.tally_voucher_no == link.right_id,
            ).delete(synchronize_session=False)
        db.delete(link)
    db.flush()

    # Delete only groups that became orphaned (0 remaining links)
    for gid in affected_group_ids:
        remaining = db.scalar(
            select(func.count(ReconciliationLink.id)).where(ReconciliationLink.match_id == gid)
        )
        if remaining == 0:
            db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == gid).delete(synchronize_session=False)
    db.flush()


def _persist_link_and_allocate(
    db: Session,
    match_id: str,
    sap_inv: SapInvoice,
    tally_vch: TallyVoucher,
    match_type: str,
    confidence: Decimal,
    reason: str,
    alloc_amount: Decimal,
    tds_deducted: Decimal,
) -> None:
    existing_link = db.scalar(
        select(ReconciliationLink).where(
            ReconciliationLink.left_source == "sap",
            ReconciliationLink.left_id == sap_inv.doc_no,
            ReconciliationLink.right_source == "tally",
            ReconciliationLink.right_id == tally_vch.voucher_no,
        )
    )
    if existing_link is None:
        if db.get(ReconciliationGroup, match_id) is None:
            db.add(ReconciliationGroup(match_id=match_id))
            db.flush()
        db.add(
            ReconciliationLink(
                match_id=match_id,
                left_source="sap",
                left_id=sap_inv.doc_no,
                right_source="tally",
                right_id=tally_vch.voucher_no,
                match_type=match_type,
                confidence=confidence,
                reason=reason,
                needs_revalidation=False,
            )
        )
        db.flush()
    elif existing_link.match_type == "review" and match_type in {"exact", "fuzzy"}:
        existing_link.match_type = match_type
        existing_link.confidence = confidence
        existing_link.reason = reason
        existing_link.needs_revalidation = False
        db.flush()

    if match_type in {"exact", "fuzzy"} and alloc_amount > Decimal("0.00"):
        allocate_sap_tally(
            db=db,
            sap_doc_no=sap_inv.doc_no,
            tally_voucher_no=tally_vch.voucher_no,
            allocated_amount=alloc_amount,
            tds_deducted=tds_deducted,
            match_type=match_type,
        )


def _find_subsets_with_pruning(
    pool: list[SapInvoice],
    sap_outst: dict[str, Decimal],
    target: Decimal,
    max_size: int = MAX_SUBSET_SIZE,
    tol: Decimal = Decimal("2.00"),
) -> list[tuple[SapInvoice, ...]]:
    results: list[tuple[SapInvoice, ...]] = []

    def _dfs(idx: int, current: list[SapInvoice], running_sum: Decimal) -> None:
        if len(results) > 1:
            return  # Early exit once ambiguity (>1 valid subset) is proven
        if len(current) >= 2 and abs(running_sum - target) <= tol:
            results.append(tuple(current))
            return  # Minimal valid subset: do not treat supersets as competing ambiguity
        if len(current) >= max_size or running_sum > target + tol or idx >= len(pool):
            return
        for i in range(idx, len(pool)):
            s = pool[i]
            _dfs(i + 1, current + [s], running_sum + sap_outst[s.doc_no])

    _dfs(0, [], Decimal("0.00"))
    return results


def _next_match_counter(db: Session, start: int) -> int:
    existing_ids = list(db.scalars(select(ReconciliationGroup.match_id)).all())
    max_num = start - 1
    for mid in existing_ids:
        m = re.match(r"^M(\d+)$", mid)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def run_stage_a(db: Session, match_counter_start: int = 1) -> int:
    """Execute Stage A (SAP <-> Tally) reconciliation within caller's transaction."""
    _clear_revalidation_and_review_links(db)

    sap_invoices = list(
        db.scalars(select(SapInvoice).order_by(SapInvoice.posting_date, SapInvoice.doc_no)).all()
    )
    tally_vouchers = list(
        db.scalars(
            select(TallyVoucher)
            .where(TallyVoucher.voucher_type.in_(["Receipt", "Payment"]))
            .order_by(TallyVoucher.txn_date, TallyVoucher.voucher_no)
        ).all()
    )

    sap_outst, sap_tds_used = _load_sap_outstanding(db, sap_invoices)
    tally_avail = _load_tally_available(db, tally_vouchers)
    counter = _next_match_counter(db, match_counter_start)

    for pass_num in (1, 2):
        for t in tally_vouchers:
            avail = tally_avail[t.voucher_no]
            if avail <= Decimal("0.00"):
                continue
            expected_dir = "in" if t.voucher_type == "Receipt" else "out"
            if t.direction != expected_dir:
                continue

            expected_doc_type = "Sales" if t.voucher_type == "Receipt" else "Purchase"
            scored = []
            for s in sap_invoices:
                if s.doc_type != expected_doc_type:
                    continue
                outst = sap_outst[s.doc_no]
                if outst <= Decimal("0.00"):
                    continue

                is_partially_paid = outst < s.gross_amount
                ms = score_sap_tally_candidate(
                    sap_doc_type=s.doc_type,
                    sap_net=s.net_amount,
                    sap_gross=s.gross_amount,
                    sap_date=s.posting_date,
                    sap_party=s.party_name,
                    sap_ref=s.reference,
                    tally_voucher_type=t.voucher_type,
                    tally_amount=avail,
                    tally_date=t.txn_date,
                    tally_party=t.party_ledger,
                    tally_narration=t.narration,
                    is_ambiguous=False,
                )
                # Negated TDS narration must never authorize a TDS deduction
                if ms.tds_deducted > Decimal("0.00") and _NEGATED_TDS_RE.search(t.narration or ""):
                    ms = MatchScore(Decimal("0.65"), "review", None, Decimal("0.00"), "Negated TDS in narration; manual review required")
                # For partially paid invoices, evaluate final cash + TDS ONLY if non-TDS evidence (ref+party+date) >= 0.75
                elif is_partially_paid and ms.total >= Decimal("0.75"):
                    has_tds_ev = _has_positive_tds_evidence(t.narration)
                    if sap_tds_used[s.doc_no] == Decimal("0.00"):
                        amt_ok, tds_rate, tds_amt = evaluate_tds_match(
                            s.net_amount, outst, avail, has_tds_evidence=has_tds_ev
                        )
                        if amt_ok:
                            reason = "Final settlement against remaining outstanding"
                            if tds_amt > Decimal("0.00") and tds_rate is not None:
                                reason += f"; TDS {tds_rate * 100:.1f}% ({tds_amt}) ROUND_HALF_UP (narration TDS evidence)"
                            ms = MatchScore(min(ms.total, Decimal("0.95")), "fuzzy", tds_rate, tds_amt, reason)
                    elif abs(avail - outst) <= Decimal("2.00"):
                        ms = MatchScore(
                            Decimal("0.90"), "fuzzy", None, Decimal("0.00"),
                            "Final settlement against remaining outstanding (TDS already deducted)",
                        )

                if pass_num == 1 and ms.match_type == "exact":
                    scored.append((s, ms, outst))
                elif pass_num == 2 and ms.match_type in {"fuzzy", "review"}:
                    scored.append((s, ms, outst))

            if not scored:
                continue

            scored.sort(key=lambda x: (-x[1].total, x[0].posting_date, x[0].doc_no))
            best_s, best_ms, best_outst = scored[0]

            # Ambiguity check: tied or close competing candidates within AMBIGUITY_MARGIN
            is_close = len(scored) > 1 and (scored[0][1].total - scored[1][1].total) <= AMBIGUITY_MARGIN
            if is_close:
                match_id = f"M{counter:05d}"
                counter += 1
                _persist_link_and_allocate(
                    db, match_id, best_s, t, "review", best_ms.total,
                    f"Ambiguous candidates: {best_s.doc_no} ({best_ms.total}) vs {scored[1][0].doc_no} ({scored[1][1].total})",
                    Decimal("0.00"), Decimal("0.00"),
                )
                continue

            if best_ms.match_type == "review":
                match_id = f"M{counter:05d}"
                counter += 1
                _persist_link_and_allocate(
                    db, match_id, best_s, t, "review", best_ms.total, best_ms.reason,
                    Decimal("0.00"), Decimal("0.00"),
                )
                continue

            is_part = bool(re.search(r"\bpart\b", t.narration or "", re.IGNORECASE))
            if is_part or best_ms.tds_deducted == Decimal("0.00"):
                alloc_amt = min(avail, best_outst)
                tds_amt = Decimal("0.00")
            else:
                tds_amt = best_ms.tds_deducted
                alloc_amt = min(avail, best_outst - tds_amt)
                if alloc_amt <= Decimal("0.00"):
                    continue

            match_id = f"M{counter:05d}"
            counter += 1
            _persist_link_and_allocate(
                db, match_id, best_s, t, best_ms.match_type, best_ms.total, best_ms.reason,
                alloc_amt, tds_amt,
            )
            tally_avail[t.voucher_no] -= alloc_amt
            sap_outst[best_s.doc_no] -= (alloc_amt + tds_amt)
            sap_tds_used[best_s.doc_no] += tds_amt

    # Pass 3: Combined settlement (1 Tally voucher settling multiple open SAP invoices)
    for t in tally_vouchers:
        avail = tally_avail[t.voucher_no]
        if avail <= Decimal("0.00"):
            continue
        expected_dir = "in" if t.voucher_type == "Receipt" else "out"
        if t.direction != expected_dir:
            continue
        expected_doc_type = "Sales" if t.voucher_type == "Receipt" else "Purchase"
        pool = [
            s for s in sap_invoices
            if s.doc_type == expected_doc_type
            and sap_outst[s.doc_no] > Decimal("0.00")
            and sap_outst[s.doc_no] < avail
            and -2 <= (t.txn_date - s.posting_date).days <= 120
            and score_party(s.party_name, t.party_ledger) >= Decimal("0.22")
        ]
        if len(pool) < 2:
            continue
        if len(pool) > MAX_SUBSET_SIZE:
            match_id = f"M{counter:05d}"
            counter += 1
            for s in pool:
                _persist_link_and_allocate(
                    db, match_id, s, t, "review", Decimal("0.60"),
                    f"Combined candidate pool ({len(pool)}) exceeds MAX_SUBSET_SIZE={MAX_SUBSET_SIZE}",
                    Decimal("0.00"), Decimal("0.00"),
                )
            continue

        matches_found = _find_subsets_with_pruning(pool, sap_outst, avail, MAX_SUBSET_SIZE)
        if len(matches_found) > 1:
            match_id = f"M{counter:05d}"
            counter += 1
            competing = {s.doc_no: s for sub in matches_found for s in sub}
            for s in competing.values():
                _persist_link_and_allocate(
                    db, match_id, s, t, "review", Decimal("0.65"),
                    "Multiple valid combined invoice subsets; manual review required",
                    Decimal("0.00"), Decimal("0.00"),
                )
        elif len(matches_found) == 1:
            chosen = matches_found[0]
            # Combined amount score: 0.20 if subset total matches voucher within 0.01, else 0.15 within 2.00
            subset_total = sum(sap_outst[s.doc_no] for s in chosen)
            comb_amt_score = Decimal("0.20") if abs(subset_total - avail) <= Decimal("0.01") else Decimal("0.15")
            # Per-invoice evidence scoring: ref(0.40) + party(0.30) + combined_amt(0.15/0.20) + date(0.10)
            per_inv_scores = []
            for s in chosen:
                s_ref, _ = score_reference(s.reference, t.narration)
                s_party = score_party(s.party_name, t.party_ledger)
                s_date = score_date_proximity(s.posting_date, t.txn_date, -2, 120)
                per_inv_scores.append((s_ref + s_party + comb_amt_score + s_date).quantize(Decimal("0.01")))
            conf = min(per_inv_scores)
            if conf < Decimal("0.75"):
                match_id = f"M{counter:05d}"
                counter += 1
                for s in chosen:
                    _persist_link_and_allocate(
                        db, match_id, s, t, "review", conf,
                        "Combined settlement confidence below 0.75; manual review required",
                        Decimal("0.00"), Decimal("0.00"),
                    )
                continue
            # Pre-validate complete combined allocation plan before persisting
            plan: list[tuple[SapInvoice, Decimal]] = []
            rem_avail = avail
            for s in chosen:
                alloc_amt = min(rem_avail, sap_outst[s.doc_no])
                if alloc_amt <= Decimal("0.00"):
                    continue
                plan.append((s, alloc_amt))
                rem_avail -= alloc_amt

            planned_total = sum(a for _, a in plan)
            if not plan or planned_total > avail or abs(planned_total - avail) > Decimal("2.00"):
                match_id = f"M{counter:05d}"
                counter += 1
                for s in chosen:
                    _persist_link_and_allocate(
                        db, match_id, s, t, "review", Decimal("0.65"),
                        "Combined allocation plan failed tolerance/balance validation",
                        Decimal("0.00"), Decimal("0.00"),
                    )
                continue

            residual = avail - subset_total
            comb_reason = "Combined settlement: one Tally voucher for multiple SAP invoices"
            if residual > Decimal("0.00"):
                comb_reason += f"; Tally residual {residual}"
            elif residual < Decimal("0.00"):
                comb_reason += f"; SAP residual {-residual}"

            match_id = f"M{counter:05d}"
            counter += 1
            for s, alloc_amt in plan:
                _persist_link_and_allocate(
                    db, match_id, s, t, "fuzzy", conf,
                    comb_reason,
                    alloc_amt, Decimal("0.00"),
                )
                tally_avail[t.voucher_no] -= alloc_amt
                sap_outst[s.doc_no] -= alloc_amt

    return counter
