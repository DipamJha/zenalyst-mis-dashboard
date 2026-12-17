from decimal import Decimal
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.allocation import BankAllocation
from app.models.bank_transaction import BankTransaction
from app.models.reconciliation import ReconciliationGroup, ReconciliationLink
from app.models.tally_voucher import TallyVoucher
from app.reconciliation.allocations import allocate_tally_bank
from app.reconciliation.scoring import score_date_proximity, score_party

MAX_SUBSET_SIZE = 6

_BANK_CHARGE_RE = re.compile(r"\b(charge|charges|sms)\b", re.IGNORECASE)
_INTEREST_RE = re.compile(r"\b(interest|fd\s+int)\b", re.IGNORECASE)


def _party_sim(name1: str | None, name2: str | None) -> Decimal:
    sim = (score_party(name1, name2) / Decimal("0.30")).quantize(Decimal("0.01"))
    if sim >= Decimal("0.65"):
        return sim
    # Conservative directional normalized-prefix match for truncated bank descriptions (min 12 chars)
    from app.ingestion.normalizers import normalize_name
    n1 = normalize_name(name1)
    n2 = normalize_name(name2)
    if len(n1) >= 12:
        prefix = n1[:12]
        if n2.startswith(prefix) or any(tok.startswith(prefix) for tok in n2.split()):
            return Decimal("0.85")
    return sim


def _load_tally_bank_available(db: Session, tally_vouchers: list[TallyVoucher]) -> dict[str, Decimal]:
    rows = db.execute(
        select(
            BankAllocation.tally_voucher_no,
            func.coalesce(func.sum(BankAllocation.allocated_amount), Decimal("0.00")),
        ).group_by(BankAllocation.tally_voucher_no)
    ).all()
    used_map = {vno: used for vno, used in rows}
    return {t.voucher_no: t.amount - used_map.get(t.voucher_no, Decimal("0.00")) for t in tally_vouchers}


def _load_bank_available(db: Session, bank_txns: list[BankTransaction]) -> dict[str, Decimal]:
    rows = db.execute(
        select(
            BankAllocation.bank_txn_id,
            func.coalesce(func.sum(BankAllocation.allocated_amount), Decimal("0.00")),
        ).group_by(BankAllocation.bank_txn_id)
    ).all()
    used_map = {tid: used for tid, used in rows}
    return {b.txn_id: b.amount - used_map.get(b.txn_id, Decimal("0.00")) for b in bank_txns}


def _clear_revalidation_and_review_links(db: Session) -> None:
    stale_links = list(
        db.scalars(
            select(ReconciliationLink).where(
                ReconciliationLink.left_source == "tally",
                ReconciliationLink.right_source == "bank",
                (ReconciliationLink.needs_revalidation.is_(True)) | (ReconciliationLink.match_type == "review"),
            )
        ).all()
    )
    affected_group_ids = {link.match_id for link in stale_links}
    for link in stale_links:
        if link.needs_revalidation:
            db.query(BankAllocation).filter(
                BankAllocation.tally_voucher_no == link.left_id,
                BankAllocation.bank_txn_id == link.right_id,
            ).delete(synchronize_session=False)
        db.delete(link)
    db.flush()

    for gid in affected_group_ids:
        remaining = db.scalar(
            select(func.count(ReconciliationLink.id)).where(ReconciliationLink.match_id == gid)
        )
        if remaining == 0:
            db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == gid).delete(synchronize_session=False)
    db.flush()


def _next_match_counter(db: Session, start: int) -> int:
    existing_ids = list(db.scalars(select(ReconciliationGroup.match_id)).all())
    max_num = start - 1
    for mid in existing_ids:
        m = re.match(r"^M(\d+)$", mid)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def _persist_link_and_allocate(
    db: Session,
    match_id: str,
    tally_vch: TallyVoucher,
    bank_txn: BankTransaction,
    match_type: str,
    confidence: Decimal,
    reason: str,
    alloc_amount: Decimal,
    allocation_type: str,
) -> None:
    existing_link = db.scalar(
        select(ReconciliationLink).where(
            ReconciliationLink.left_source == "tally",
            ReconciliationLink.left_id == tally_vch.voucher_no,
            ReconciliationLink.right_source == "bank",
            ReconciliationLink.right_id == bank_txn.txn_id,
        )
    )
    if existing_link is None:
        if db.get(ReconciliationGroup, match_id) is None:
            db.add(ReconciliationGroup(match_id=match_id))
            db.flush()
        db.add(
            ReconciliationLink(
                match_id=match_id,
                left_source="tally",
                left_id=tally_vch.voucher_no,
                right_source="bank",
                right_id=bank_txn.txn_id,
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
        allocate_tally_bank(
            db=db,
            tally_voucher_no=tally_vch.voucher_no,
            bank_txn_id=bank_txn.txn_id,
            allocated_amount=alloc_amount,
            allocation_type=allocation_type,
            match_type=match_type,
        )


def _find_tally_subsets(
    pool: list[TallyVoucher],
    tally_avail: dict[str, Decimal],
    target: Decimal,
    max_size: int = MAX_SUBSET_SIZE,
    tol: Decimal = Decimal("0.05"),
) -> list[tuple[TallyVoucher, ...]]:
    results: list[tuple[TallyVoucher, ...]] = []

    def _dfs(idx: int, current: list[TallyVoucher], running_sum: Decimal) -> None:
        if len(results) > 1:
            return
        if len(current) >= 2 and abs(running_sum - target) <= tol:
            results.append(tuple(current))
            # Continue exploring to detect competing subsets
        if len(current) >= max_size or running_sum > target + tol or idx >= len(pool):
            return
        for i in range(idx, len(pool)):
            t = pool[i]
            _dfs(i + 1, current + [t], running_sum + tally_avail[t.voucher_no])

    _dfs(0, [], Decimal("0.00"))
    return results


def run_stage_b(db: Session, match_counter_start: int = 1) -> int:
    """Execute Stage B (Tally <-> Bank) reconciliation within caller's transaction."""
    _clear_revalidation_and_review_links(db)

    tally_vouchers = list(
        db.scalars(select(TallyVoucher).order_by(TallyVoucher.txn_date, TallyVoucher.voucher_no)).all()
    )
    bank_txns = list(
        db.scalars(select(BankTransaction).order_by(BankTransaction.txn_date, BankTransaction.txn_id)).all()
    )

    tally_avail = _load_tally_bank_available(db, tally_vouchers)
    bank_avail = _load_bank_available(db, bank_txns)
    counter = _next_match_counter(db, match_counter_start)

    # Pass 1: Exact Receipt/Payment <-> Bank (amount ±0.01, party >= 0.65, date [-1, +10])
    for t in tally_vouchers:
        if t.voucher_type not in {"Receipt", "Payment"}:
            continue
        expected_dir = "in" if t.voucher_type == "Receipt" else "out"
        if t.direction != expected_dir:
            continue
        t_avail = tally_avail[t.voucher_no]
        if t_avail <= Decimal("0.00"):
            continue
        candidates = []
        for b in bank_txns:
            b_avail = bank_avail[b.txn_id]
            if b_avail <= Decimal("0.00") or b.direction != t.direction:
                continue
            if abs(b_avail - t_avail) > Decimal("0.01"):
                continue
            dd = (b.txn_date - t.txn_date).days
            if not (-1 <= dd <= 10):
                continue
            if _party_sim(t.party_ledger, b.description) >= Decimal("0.65"):
                candidates.append((abs(dd), b))

        if not candidates:
            continue
        candidates.sort(key=lambda x: (x[0], x[1].txn_date, x[1].txn_id))
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            match_id = f"M{counter:05d}"
            counter += 1
            for _, b in candidates[:2]:
                _persist_link_and_allocate(
                    db, match_id, t, b, "review", Decimal("0.70"),
                    "Ambiguous closest-date bank candidates", Decimal("0.00"), "exact",
                )
            continue

        best_b = candidates[0][1]
        alloc_amt = min(t_avail, bank_avail[best_b.txn_id])
        match_id = f"M{counter:05d}"
        counter += 1
        _persist_link_and_allocate(
            db, match_id, t, best_b, "exact", Decimal("1.00"),
            "Same amount, party and date window", alloc_amt, "exact",
        )
        tally_avail[t.voucher_no] -= alloc_amt
        bank_avail[best_b.txn_id] -= alloc_amt

    # Pass 2: Journal vouchers (bank_charge / interest) with subset/overlap ambiguity detection
    journal_vouchers = [
        t for t in tally_vouchers
        if t.voucher_type == "Journal" and tally_avail[t.voucher_no] > Decimal("0.00") and t.direction in {"in", "out"}
    ]
    journal_candidates: dict[str, list[BankTransaction]] = {}
    for t in journal_vouchers:
        alloc_type = "bank_charge" if t.direction == "out" else "interest"
        kw_re = _BANK_CHARGE_RE if alloc_type == "bank_charge" else _INTEREST_RE
        journal_candidates[t.voucher_no] = [
            b for b in bank_txns
            if bank_avail[b.txn_id] > Decimal("0.00")
            and b.direction == t.direction
            and (b.month == t.month or abs((b.txn_date - t.txn_date).days) <= 5)
            and kw_re.search(b.description or "")
        ]

    # Count how many Journal vouchers could claim each bank transaction
    bank_claim_count: dict[str, int] = {}
    for cands in journal_candidates.values():
        for b in cands:
            bank_claim_count[b.txn_id] = bank_claim_count.get(b.txn_id, 0) + 1

    for t in journal_vouchers:
        alloc_type = "bank_charge" if t.direction == "out" else "interest"
        charge_lines = [b for b in journal_candidates[t.voucher_no] if bank_avail[b.txn_id] > Decimal("0.00")]
        if not charge_lines:
            continue
        target = tally_avail[t.voucher_no]
        exact_singles = [b for b in charge_lines if abs(bank_avail[b.txn_id] - target) <= Decimal("0.01")]
        if len(exact_singles) > 1:
            match_id = f"M{counter:05d}"
            counter += 1
            for b in exact_singles:
                _persist_link_and_allocate(
                    db, match_id, t, b, "review", Decimal("0.70"),
                    f"Ambiguous {alloc_type} bank candidates", Decimal("0.00"), alloc_type,
                )
            continue

        valid_combos: list[tuple[BankTransaction, ...]] = []
        if len(exact_singles) == 1:
            valid_combos.append((exact_singles[0],))
        elif len(charge_lines) <= MAX_SUBSET_SIZE:
            def _jdfs(idx: int, cur: list[BankTransaction], rsum: Decimal) -> None:
                if len(valid_combos) > 1:
                    return
                if len(cur) >= 2 and abs(rsum - target) <= Decimal("1.00"):
                    valid_combos.append(tuple(cur))
                if len(cur) >= MAX_SUBSET_SIZE or rsum > target + Decimal("1.00") or idx >= len(charge_lines):
                    return
                for i in range(idx, len(charge_lines)):
                    b = charge_lines[i]
                    _jdfs(i + 1, cur + [b], rsum + bank_avail[b.txn_id])
            _jdfs(0, [], Decimal("0.00"))

        if len(valid_combos) > 1:
            match_id = f"M{counter:05d}"
            counter += 1
            competing = {b.txn_id: b for c in valid_combos for b in c}
            for b in competing.values():
                _persist_link_and_allocate(
                    db, match_id, t, b, "review", Decimal("0.70"),
                    f"Multiple valid {alloc_type} combinations; manual review required",
                    Decimal("0.00"), alloc_type,
                )
            continue

        if len(valid_combos) == 1:
            chosen_lines = valid_combos[0]
            if any(bank_claim_count.get(b.txn_id, 0) > 1 for b in chosen_lines):
                match_id = f"M{counter:05d}"
                counter += 1
                for b in chosen_lines:
                    _persist_link_and_allocate(
                        db, match_id, t, b, "review", Decimal("0.70"),
                        f"Overlapping {alloc_type} candidates across Journal vouchers",
                        Decimal("0.00"), alloc_type,
                    )
                continue
            conf = Decimal("0.90") if len(chosen_lines) == 1 else Decimal("0.85")
            match_id = f"M{counter:05d}"
            counter += 1
            for b in chosen_lines:
                alloc_amt = min(tally_avail[t.voucher_no], bank_avail[b.txn_id])
                if alloc_amt > Decimal("0.00"):
                    _persist_link_and_allocate(
                        db, match_id, t, b, "fuzzy", conf,
                        f"Monthly journal books this {alloc_type}", alloc_amt, alloc_type,
                    )
                    tally_avail[t.voucher_no] -= alloc_amt
                    bank_avail[b.txn_id] -= alloc_amt

    # Pass 3: Combined 1 Bank -> N Tally vouchers
    for b in bank_txns:
        b_avail = bank_avail[b.txn_id]
        if b_avail <= Decimal("0.00"):
            continue
        pool = [
            t for t in tally_vouchers
            if t.voucher_type != "Journal"
            and tally_avail[t.voucher_no] > Decimal("0.00")
            and tally_avail[t.voucher_no] < b_avail
            and t.direction == b.direction
            and -1 <= (b.txn_date - t.txn_date).days <= 7
            and _party_sim(t.party_ledger, b.description) >= Decimal("0.65")
        ]
        if len(pool) < 2:
            continue
        if len(pool) > MAX_SUBSET_SIZE:
            match_id = f"M{counter:05d}"
            counter += 1
            for t in pool:
                _persist_link_and_allocate(
                    db, match_id, t, b, "review", Decimal("0.60"),
                    f"Combined Tally pool ({len(pool)}) exceeds MAX_SUBSET_SIZE={MAX_SUBSET_SIZE}",
                    Decimal("0.00"), "combined",
                )
            continue

        found = _find_tally_subsets(pool, tally_avail, b_avail, MAX_SUBSET_SIZE)
        if len(found) > 1:
            match_id = f"M{counter:05d}"
            counter += 1
            competing = {t.voucher_no: t for sub in found for t in sub}
            for t in competing.values():
                _persist_link_and_allocate(
                    db, match_id, t, b, "review", Decimal("0.65"),
                    "Multiple valid combined Tally subsets; manual review required",
                    Decimal("0.00"), "combined",
                )
        elif len(found) == 1:
            chosen = found[0]
            subset_sum = sum(tally_avail[t.voucher_no] for t in chosen)
            amt_sc = Decimal("0.20") if abs(subset_sum - b_avail) <= Decimal("0.01") else Decimal("0.15")
            per_vch_scores = []
            for t in chosen:
                p_sc = score_party(t.party_ledger, b.description)
                d_sc = score_date_proximity(t.txn_date, b.txn_date, -1, 7)
                # Reference evidence if voucher no or narration ref token appears in bank description
                r_sc = Decimal("0.40") if (t.voucher_no.lower() in (b.description or "").lower()) else Decimal("0.00")
                per_vch_scores.append((r_sc + p_sc + amt_sc + d_sc).quantize(Decimal("0.01")))
            conf = min(per_vch_scores)
            if conf < Decimal("0.75"):
                match_id = f"M{counter:05d}"
                counter += 1
                for t in chosen:
                    _persist_link_and_allocate(
                        db, match_id, t, b, "review", conf,
                        "Combined Tally-Bank confidence below 0.75; manual review required",
                        Decimal("0.00"), "combined",
                    )
                continue
            match_id = f"M{counter:05d}"
            counter += 1
            for t in chosen:
                alloc_amt = min(tally_avail[t.voucher_no], bank_avail[b.txn_id])
                if alloc_amt > Decimal("0.00"):
                    _persist_link_and_allocate(
                        db, match_id, t, b, "fuzzy", conf,
                        "One bank line for several vouchers", alloc_amt, "combined",
                    )
                    tally_avail[t.voucher_no] -= alloc_amt
                    bank_avail[b.txn_id] -= alloc_amt

    # Pass 4: Amount mismatch -> review only (never allocate)
    for t in tally_vouchers:
        if t.voucher_type == "Journal" or tally_avail[t.voucher_no] <= Decimal("0.00"):
            continue
        for b in bank_txns:
            b_avail = bank_avail[b.txn_id]
            if b_avail <= Decimal("0.00") or b.direction != t.direction:
                continue
            dd = (b.txn_date - t.txn_date).days
            if 0 <= dd <= 3 and _party_sim(t.party_ledger, b.description) >= Decimal("0.75"):
                diff = abs(b_avail - tally_avail[t.voucher_no])
                if Decimal("0.01") < diff <= max(Decimal("100.00"), tally_avail[t.voucher_no] * Decimal("0.01")):
                    match_id = f"M{counter:05d}"
                    counter += 1
                    _persist_link_and_allocate(
                        db, match_id, t, b, "review", Decimal("0.70"),
                        f"Amount mismatch: voucher {tally_avail[t.voucher_no]} vs bank {b_avail}",
                        Decimal("0.00"), "exact",
                    )
                    break

    return counter
