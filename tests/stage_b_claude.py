"""Stage B: Tally vouchers <-> Bank transactions.

Safety principles (financial correctness over recall):

* A bank transaction is only ever allocated through a persisted ``exact``/``fuzzy`` link with
  confidence >= 0.75 (enforced again by ``allocate_tally_bank``).
* ``review`` links never allocate.
* Journal matching requires independent evidence beyond keyword + direction + date + amount, searches
  *all* valid 1..MAX_SUBSET_SIZE combinations before declaring one unique, and detects bank lines claimed by
  several Journal vouchers globally (before any Journal allocation) so the outcome never depends on
  processing order.
* Party-prefix matching (truncated bank descriptions) is disabled for prefixes shared by different parties.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TypeVar

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ingestion.normalizers import normalize_name
from app.models.allocation import BankAllocation
from app.models.bank_transaction import BankTransaction
from app.models.party import Party
from app.models.reconciliation import ReconciliationGroup, ReconciliationLink
from app.models.tally_voucher import TallyVoucher
from app.reconciliation.allocations import allocate_tally_bank
from app.reconciliation.scoring import score_date_proximity, score_party

MAX_SUBSET_SIZE = 6

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
MIN_ALLOC_CONFIDENCE = Decimal("0.75")
REVIEW_CONFIDENCE = Decimal("0.70")

# Exact/combined amount tolerance (INR). Journal combinations use the same tolerance.
AMOUNT_TOL = CENT
PARTY_THRESHOLD = Decimal("0.65")
PARTY_PREFIX_LEN = 12

# Deterministic bounds for combination search (reaching either bound => not provably unique => review).
MAX_COMBOS_ENUMERATED = 25
SEARCH_NODE_BUDGET = 200_000

# --------------------------------------------------------------------------------------------------------------
# Classification helpers (Journal <-> bank line)
# --------------------------------------------------------------------------------------------------------------

_CHARGE_RE = re.compile(r"\b(charges?|chgs?|fees?|commission|sms)\b", re.IGNORECASE)
_INTEREST_RE = re.compile(r"\b(interest|int)\b", re.IGNORECASE)
# Beneficiary/remitter transfers ("RTGS DR-BANK-PARTY NAME") are principal movements, never charges/interest,
# even when a party name happens to contain a keyword.
_TRANSFER_RE = re.compile(r"\b(rtgs|neft|imps|upi)\s+(cr|dr)\s*-", re.IGNORECASE)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_ALT = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
# e.g. "JUL26", "17JUL26", "Jul 2026", "Jul-26"
_PERIOD_RE = re.compile(
    rf"(?<![a-z])(?:\d{{1,2}}[\s\-/]?)?({_MONTH_ALT})[\s\-/']?(\d{{4}}|\d{{2}})(?![0-9a-z])",
    re.IGNORECASE,
)
_PERIOD_TOKEN_RE = re.compile(rf"^\d{{0,2}}(?:{_MONTH_ALT})\d{{2,4}}$")

_GENERIC_TOKENS = frozenset(
    {
        "bank", "charge", "charges", "chg", "chgs", "fee", "fees", "commission", "incl", "gst", "for", "as", "per",
        "statement", "the", "and", "on", "of", "to", "by", "in", "being", "booked", "entry", "entries", "account",
        "interest", "int", "cr", "dr", "credit", "debit", "ledger", "monthly", "month", "paid", "received",
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
    }
)


def _periods(text: str | None) -> set[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    for m in _PERIOD_RE.finditer(text or ""):
        month = _MONTHS[m.group(1).lower()[:3]]
        yr = int(m.group(2))
        found.add((yr + 2000 if yr < 100 else yr, month))
    return found


def _specific_tokens(text: str | None) -> set[str]:
    """Distinguishing alphanumeric tokens (no generic bank words, month names, period tags or short numbers)."""
    out: set[str] = set()
    for tok in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(tok) < 3 or tok in _GENERIC_TOKENS or _PERIOD_TOKEN_RE.match(tok):
            continue
        if tok.isdigit() and len(tok) < 6:
            continue
        out.add(tok)
    return out


def _classify_journal(t: TallyVoucher) -> str | None:
    """bank_charge (Journal credits bank) or interest (Journal debits bank); None if not clearly classifiable."""
    text = f"{t.party_ledger or ''} {t.narration or ''}"
    is_charge = bool(_CHARGE_RE.search(text))
    is_interest = bool(_INTEREST_RE.search(text))
    if is_charge == is_interest:  # neither, or contradictory
        return None
    if is_charge and t.direction == "out":
        return "bank_charge"
    if is_interest and t.direction == "in":
        return "interest"
    return None


def _classify_bank(b: BankTransaction) -> str | None:
    desc = b.description or ""
    if _TRANSFER_RE.search(desc):
        return None
    is_charge = bool(_CHARGE_RE.search(desc))
    is_interest = bool(_INTEREST_RE.search(desc))
    if is_charge == is_interest:
        return None
    if is_charge and b.direction == "out":
        return "bank_charge"
    if is_interest and b.direction == "in":
        return "interest"
    return None


# --------------------------------------------------------------------------------------------------------------
# Party matching with prefix-collision detection
# --------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PartyMatch:
    sim: Decimal
    # strong: full similarity >= 0.65 | prefix: truncated-description match on a unique prefix
    # collision: the bank text is only a truncated fragment that also fits a different known party
    #            (never auto-confirmable; routed to manual review)
    # none: no match
    kind: str

    @property
    def confirmable(self) -> bool:
        return self.kind in {"strong", "prefix"}


class PartyIndex:
    """Distinct normalized party names known to the books (Tally ledgers + parties master)."""

    def __init__(self, names: set[str]):
        self.names = set(names)
        self._by_prefix: dict[str, set[str]] = {}
        for n in self.names:
            p = self.prefix_of(n)
            if p is not None:
                self._by_prefix.setdefault(p, set()).add(n)

    @staticmethod
    def prefix_of(normalized: str) -> str | None:
        # rstrip: a prefix cut right after a space ("sri lakshmi ") is just two whole words, not a truncation
        p = normalized[:PARTY_PREFIX_LEN].rstrip()
        return p if len(p) >= PARTY_PREFIX_LEN else None

    def names_sharing_prefix(self, normalized: str) -> set[str]:
        p = self.prefix_of(normalized)
        if p is None:
            return set()
        return self._by_prefix.get(p, set()) - {normalized}

    def other_names_containing(self, fragment: str, own: str) -> set[str]:
        return {n for n in self.names if n != own and fragment in n}

    @classmethod
    def from_db(cls, db: Session) -> "PartyIndex":
        names: set[str] = set()
        for (ledger,) in db.execute(select(TallyVoucher.party_ledger).distinct()).all():
            n = normalize_name(ledger)
            if n:
                names.add(n)
        for (cname,) in db.execute(select(Party.canonical_name).distinct()).all():
            n = normalize_name(cname)
            if n:
                names.add(n)
        return cls(names)


def _party_match(index: PartyIndex, tally_party: str | None, bank_description: str | None) -> PartyMatch:
    sim = (score_party(tally_party, bank_description) / Decimal("0.30")).quantize(CENT)
    n1 = normalize_name(tally_party)
    n2 = normalize_name(bank_description)
    if sim >= PARTY_THRESHOLD:
        # Truncation-only evidence: the bank text is a strict fragment of the Tally name ("KANCHI EDUCA").
        # If that fragment also fits another known party it cannot identify this one.
        if n2 and n2 != n1 and n2 in n1 and index.other_names_containing(n2, own=n1):
            return PartyMatch(sim, "collision")
        return PartyMatch(sim, "strong")
    # Directional normalized-prefix fallback for truncated bank descriptions (>= 12 chars of the Tally name).
    prefix = PartyIndex.prefix_of(n1)
    if prefix is not None and (n2.startswith(prefix) or any(tok.startswith(prefix) for tok in n2.split())):
        if index.names_sharing_prefix(n1):
            return PartyMatch(sim, "collision")
        return PartyMatch(Decimal("0.85"), "prefix")
    return PartyMatch(sim, "none")


# --------------------------------------------------------------------------------------------------------------
# Availability / link persistence
# --------------------------------------------------------------------------------------------------------------


def _load_tally_bank_available(db: Session, tally_vouchers: list[TallyVoucher]) -> dict[str, Decimal]:
    rows = db.execute(
        select(
            BankAllocation.tally_voucher_no,
            func.coalesce(func.sum(BankAllocation.allocated_amount), ZERO),
        ).group_by(BankAllocation.tally_voucher_no)
    ).all()
    used_map = {vno: used for vno, used in rows}
    return {t.voucher_no: t.amount - used_map.get(t.voucher_no, ZERO) for t in tally_vouchers}


def _load_bank_available(db: Session, bank_txns: list[BankTransaction]) -> dict[str, Decimal]:
    rows = db.execute(
        select(
            BankAllocation.bank_txn_id,
            func.coalesce(func.sum(BankAllocation.allocated_amount), ZERO),
        ).group_by(BankAllocation.bank_txn_id)
    ).all()
    used_map = {tid: used for tid, used in rows}
    return {b.txn_id: b.amount - used_map.get(b.txn_id, ZERO) for b in bank_txns}


def _clear_revalidation_and_review_links(db: Session) -> None:
    """Drop stale review/revalidation Tally<->Bank links (and allocations of revalidation links).

    Confirmed (exact/fuzzy, not needing revalidation) links and their allocations are never touched.
    """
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
    """Persist the link first, then (only for confirmed links) allocate through the guarded service."""
    if match_type in {"exact", "fuzzy"} and confidence < MIN_ALLOC_CONFIDENCE:
        raise ValueError(f"Confirmed link requires confidence >= {MIN_ALLOC_CONFIDENCE}, got {confidence}")

    existing_link = db.scalar(
        select(ReconciliationLink).where(
            ReconciliationLink.left_source == "tally",
            ReconciliationLink.left_id == tally_vch.voucher_no,
            ReconciliationLink.right_source == "bank",
            ReconciliationLink.right_id == bank_txn.txn_id,
        )
    )
    effective_type = match_type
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
    elif existing_link.match_type in {"exact", "fuzzy"}:
        # Already confirmed (e.g. earlier run): keep the persisted link authoritative, never downgrade it.
        effective_type = existing_link.match_type

    if effective_type in {"exact", "fuzzy"} and alloc_amount > ZERO:
        allocate_tally_bank(
            db=db,
            tally_voucher_no=tally_vch.voucher_no,
            bank_txn_id=bank_txn.txn_id,
            allocated_amount=alloc_amount,
            allocation_type=allocation_type,
            match_type=effective_type,
        )


# --------------------------------------------------------------------------------------------------------------
# Combination search
# --------------------------------------------------------------------------------------------------------------

T = TypeVar("T")


@dataclass
class ComboSearch:
    combos: list[tuple]
    complete: bool  # False => result cap or node budget reached; absence of further combos is NOT proven


def _search_combos(
    items: list[T],
    amount: Callable[[T], Decimal],
    order_key: Callable[[T], tuple],
    target: Decimal,
    *,
    min_size: int,
    max_size: int = MAX_SUBSET_SIZE,
    tol: Decimal = AMOUNT_TOL,
    max_results: int = MAX_COMBOS_ENUMERATED,
    node_budget: int = SEARCH_NODE_BUDGET,
) -> ComboSearch:
    """Enumerate every subset (size min_size..max_size) whose amounts sum to target +/- tol.

    Deterministic (items sorted by descending amount then ``order_key``) and pruned with an upper bound on the
    largest attainable remaining sum. Amounts must be positive.
    """
    ordered = sorted(items, key=lambda x: (-amount(x),) + order_key(x))
    amts = [amount(x) for x in ordered]
    n = len(ordered)
    prefix = [ZERO]
    for a in amts:
        prefix.append(prefix[-1] + a)

    results: list[tuple] = []
    state = {"nodes": 0, "complete": True}

    def dfs(idx: int, cur: list[T], running: Decimal) -> None:
        if not state["complete"]:
            return
        state["nodes"] += 1
        if state["nodes"] > node_budget:
            state["complete"] = False
            return
        if len(cur) >= min_size and abs(running - target) <= tol:
            results.append(tuple(cur))
            if len(results) >= max_results:
                state["complete"] = False
                return
        if len(cur) >= max_size:
            return
        slots = max_size - len(cur)
        for i in range(idx, n):
            # Largest sum reachable from position i using the remaining slots (items sorted descending).
            if running + (prefix[min(i + slots, n)] - prefix[i]) < target - tol:
                break
            if running + amts[i] > target + tol:
                continue
            cur.append(ordered[i])
            dfs(i + 1, cur, running + amts[i])
            cur.pop()
            if not state["complete"]:
                return

    dfs(0, [], ZERO)
    return ComboSearch(results, bool(state["complete"]))


def _find_tally_subsets(
    pool: list[TallyVoucher],
    tally_avail: dict[str, Decimal],
    target: Decimal,
    max_size: int = MAX_SUBSET_SIZE,
    tol: Decimal = AMOUNT_TOL,
) -> list[tuple[TallyVoucher, ...]]:
    """All 2..max_size voucher subsets summing to target (capped); kept for API compatibility."""
    return _search_combos(
        pool,
        amount=lambda t: tally_avail[t.voucher_no],
        order_key=lambda t: (t.txn_date, t.voucher_no),
        target=target,
        min_size=2,
        max_size=max_size,
        tol=tol,
    ).combos


# --------------------------------------------------------------------------------------------------------------
# Journal planning (pure: reads state, never writes)
# --------------------------------------------------------------------------------------------------------------


@dataclass
class _LineEvidence:
    period_match: bool
    shared_tokens: frozenset[str]

    @property
    def score(self) -> Decimal:
        # base 0.50 = class + direction + date window + amount; period tag +0.25; specific shared token +0.15
        s = Decimal("0.50")
        if self.period_match:
            s += Decimal("0.25")
        if self.shared_tokens:
            s += Decimal("0.15")
        return s


@dataclass
class _JournalPlan:
    voucher: TallyVoucher
    kind: str
    pool: list[BankTransaction]
    evidence: dict[str, _LineEvidence]
    search: ComboSearch
    claims: set[str] = field(default_factory=set)


def _journal_line_evidence(t: TallyVoucher, b: BankTransaction) -> _LineEvidence | None:
    """Independent evidence for a Journal<->bank line; None if the bank line contradicts the Journal's period."""
    j_text = f"{t.party_ledger or ''} {t.narration or ''}"
    j_periods = _periods(j_text)
    b_periods = _periods(b.description)
    if j_periods and b_periods and not (j_periods & b_periods):
        return None  # statement tag names a different period than the Journal books
    period_match = bool(j_periods and b_periods and (j_periods & b_periods))
    shared = frozenset(_specific_tokens(j_text) & _specific_tokens(b.description))
    return _LineEvidence(period_match=period_match, shared_tokens=shared)


def _journal_in_date_window(t: TallyVoucher, b: BankTransaction) -> bool:
    return b.month == t.month or abs((b.txn_date - t.txn_date).days) <= 5


def _plan_journal(
    t: TallyVoucher,
    kind: str,
    bank_txns: list[BankTransaction],
    bank_avail: dict[str, Decimal],
    blocked_bank_ids: set[str],
) -> _JournalPlan:
    pool: list[BankTransaction] = []
    evidence: dict[str, _LineEvidence] = {}
    for b in bank_txns:
        if b.txn_id in blocked_bank_ids or bank_avail[b.txn_id] != b.amount:  # untouched lines only
            continue
        if b.direction != t.direction or _classify_bank(b) != kind or not _journal_in_date_window(t, b):
            continue
        ev = _journal_line_evidence(t, b)
        if ev is None:
            continue
        pool.append(b)
        evidence[b.txn_id] = ev
    search = _search_combos(
        pool,
        amount=lambda b: b.amount,
        order_key=lambda b: (b.txn_date, b.txn_id),
        target=t.amount,
        min_size=1,  # single-line AND multi-line combinations are always both searched
    )
    plan = _JournalPlan(voucher=t, kind=kind, pool=pool, evidence=evidence, search=search)
    # Claim = every bank line in ANY valid combination. If the search is incomplete we cannot bound the claim,
    # so be conservative and claim the whole candidate pool.
    plan.claims = {b.txn_id for c in search.combos for b in c} if search.complete else {b.txn_id for b in pool}
    return plan


def _combo_confidence(plan: _JournalPlan, combo: tuple[BankTransaction, ...]) -> Decimal:
    score = min(plan.evidence[b.txn_id].score for b in combo)
    if len(combo) > 1:
        score -= Decimal("0.05")  # coincidental-sum risk grows with the number of lines
    return score.quantize(CENT)


def _evidence_note(plan: _JournalPlan, combo: tuple[BankTransaction, ...]) -> str:
    periods = sum(1 for b in combo if plan.evidence[b.txn_id].period_match)
    tokens = sorted({tok for b in combo for tok in plan.evidence[b.txn_id].shared_tokens})
    note = f"period tag on {periods}/{len(combo)} line(s)"
    if tokens:
        note += f"; shared tokens: {', '.join(tokens)}"
    return note


# --------------------------------------------------------------------------------------------------------------
# Main entry point
# --------------------------------------------------------------------------------------------------------------


def run_stage_b(db: Session, match_counter_start: int = 1) -> int:
    """Execute Stage B (Tally <-> Bank) reconciliation within the caller's transaction."""
    _clear_revalidation_and_review_links(db)

    tally_vouchers = list(
        db.scalars(select(TallyVoucher).order_by(TallyVoucher.txn_date, TallyVoucher.voucher_no)).all()
    )
    bank_txns = list(
        db.scalars(select(BankTransaction).order_by(BankTransaction.txn_date, BankTransaction.txn_id)).all()
    )

    tally_avail = _load_tally_bank_available(db, tally_vouchers)
    bank_avail = _load_bank_available(db, bank_txns)
    party_index = PartyIndex.from_db(db)
    counter = _next_match_counter(db, match_counter_start)

    # Bank lines carrying a review link from this run: never auto-allocated by a later pass.
    review_bank_ids: set[str] = set()

    def new_match_id() -> str:
        nonlocal counter
        mid = f"M{counter:05d}"
        counter += 1
        return mid

    def write_review(
        t: TallyVoucher, banks: list[BankTransaction], confidence: Decimal, reason: str, allocation_type: str
    ) -> None:
        mid = new_match_id()
        with db.begin_nested():
            for b in banks:
                _persist_link_and_allocate(db, mid, t, b, "review", confidence, reason, ZERO, allocation_type)
        review_bank_ids.update(b.txn_id for b in banks)

    # ---- Pass 1: Exact Receipt/Payment <-> Bank (amount +/-0.01, party >= 0.65, date [-1, +10]) ----------------
    for t in tally_vouchers:
        if t.voucher_type not in {"Receipt", "Payment"}:
            continue
        expected_dir = "in" if t.voucher_type == "Receipt" else "out"
        if t.direction != expected_dir:
            continue
        t_avail = tally_avail[t.voucher_no]
        if t_avail <= ZERO:
            continue
        strong: list[tuple[int, BankTransaction]] = []
        weak: list[tuple[int, BankTransaction]] = []
        for b in bank_txns:
            b_avail = bank_avail[b.txn_id]
            if b_avail <= ZERO or b.direction != t.direction:
                continue
            if abs(b_avail - t_avail) > AMOUNT_TOL:
                continue
            dd = (b.txn_date - t.txn_date).days
            if not (-1 <= dd <= 10):
                continue
            pm = _party_match(party_index, t.party_ledger, b.description)
            if pm.confirmable:
                strong.append((abs(dd), b))
            elif pm.kind == "collision":
                weak.append((abs(dd), b))

        if strong:
            strong.sort(key=lambda x: (x[0], x[1].txn_date, x[1].txn_id))
            tied = [b for d, b in strong if d == strong[0][0]]
            if len(tied) > 1:
                write_review(
                    t, tied, REVIEW_CONFIDENCE, "Ambiguous closest-date bank candidates", "exact"
                )
                continue
            best_b = strong[0][1]
            alloc_amt = min(t_avail, bank_avail[best_b.txn_id])
            mid = new_match_id()
            with db.begin_nested():
                _persist_link_and_allocate(
                    db, mid, t, best_b, "exact", Decimal("1.00"),
                    "Same amount, party and date window", alloc_amt, "exact",
                )
            tally_avail[t.voucher_no] -= alloc_amt
            bank_avail[best_b.txn_id] -= alloc_amt
        elif weak:
            weak.sort(key=lambda x: (x[0], x[1].txn_date, x[1].txn_id))
            write_review(
                t, [b for _, b in weak], REVIEW_CONFIDENCE,
                "Party prefix shared by different parties; manual review required", "exact",
            )

    # ---- Pass 2: Journal vouchers (bank_charge / interest) ---------------------------------------------------
    # Phase 2a: plan every Journal against the same availability snapshot (pure, order independent).
    journal_plans: list[_JournalPlan] = []
    for t in tally_vouchers:
        if t.voucher_type != "Journal" or t.direction not in {"in", "out"}:
            continue
        if tally_avail[t.voucher_no] != t.amount:  # already (partially) allocated => not an open Journal
            continue
        kind = _classify_journal(t)
        if kind is None:
            continue
        plan = _plan_journal(t, kind, bank_txns, bank_avail, review_bank_ids)
        if plan.pool:
            journal_plans.append(plan)

    # Phase 2b: global claim map over ALL valid combinations of ALL Journals, before any allocation.
    claimants: dict[str, set[str]] = {}
    for plan in journal_plans:
        for bid in plan.claims:
            claimants.setdefault(bid, set()).add(plan.voucher.voucher_no)

    # Phase 2c: decide and persist (stable order: tally date, voucher no).
    for plan in journal_plans:
        t, kind, search = plan.voucher, plan.kind, plan.search
        if not search.combos:
            continue  # no supported combination: stays unmatched (nothing manufactured)

        if len(search.combos) > 1 or not search.complete:
            competing: dict[str, BankTransaction] = {b.txn_id: b for c in search.combos for b in c}
            write_review(
                t, sorted(competing.values(), key=lambda b: (b.txn_date, b.txn_id)), REVIEW_CONFIDENCE,
                f"Multiple valid {kind} combinations; manual review required", kind,
            )
            continue

        combo = search.combos[0]
        if any(len(claimants.get(b.txn_id, set())) > 1 for b in combo):
            write_review(
                t, list(combo), REVIEW_CONFIDENCE,
                f"Overlapping {kind} candidates across Journal vouchers; manual review required", kind,
            )
            continue

        conf = _combo_confidence(plan, combo)
        if conf < MIN_ALLOC_CONFIDENCE:
            write_review(
                t, list(combo), conf if conf >= Decimal("0.50") else REVIEW_CONFIDENCE,
                f"Insufficient independent evidence for {kind} match (amount/keyword/date only); manual review required",
                kind,
            )
            continue

        mid = new_match_id()
        reason = (
            f"Journal books this {kind}; unique {'single-line' if len(combo) == 1 else f'{len(combo)}-line'} "
            f"combination; {_evidence_note(plan, combo)}"
        )
        with db.begin_nested():
            remaining = tally_avail[t.voucher_no]
            for b in combo:
                alloc_amt = min(remaining, bank_avail[b.txn_id])
                if alloc_amt <= ZERO:
                    continue
                _persist_link_and_allocate(db, mid, t, b, "fuzzy", conf, reason, alloc_amt, kind)
                remaining -= alloc_amt
                bank_avail[b.txn_id] -= alloc_amt
            tally_avail[t.voucher_no] = remaining

    # ---- Pass 3: Combined 1 Bank -> N Tally vouchers ---------------------------------------------------------
    for b in bank_txns:
        b_avail = bank_avail[b.txn_id]
        if b_avail <= ZERO or b.txn_id in review_bank_ids:
            continue
        pool = [
            t for t in tally_vouchers
            if t.voucher_type != "Journal"
            and tally_avail[t.voucher_no] > ZERO
            and tally_avail[t.voucher_no] < b_avail
            and t.direction == b.direction
            and -1 <= (b.txn_date - t.txn_date).days <= 7
            and _party_match(party_index, t.party_ledger, b.description).confirmable
        ]
        if len(pool) < 2:
            continue
        if len(pool) > MAX_SUBSET_SIZE:
            mid = new_match_id()
            with db.begin_nested():
                for t in pool:
                    _persist_link_and_allocate(
                        db, mid, t, b, "review", Decimal("0.60"),
                        f"Combined Tally pool ({len(pool)}) exceeds MAX_SUBSET_SIZE={MAX_SUBSET_SIZE}",
                        ZERO, "combined",
                    )
            review_bank_ids.add(b.txn_id)
            continue

        search = _search_combos(
            pool,
            amount=lambda t: tally_avail[t.voucher_no],
            order_key=lambda t: (t.txn_date, t.voucher_no),
            target=b_avail,
            min_size=2,
        )
        if len(search.combos) > 1 or (search.combos and not search.complete):
            mid = new_match_id()
            competing_t = {t.voucher_no: t for sub in search.combos for t in sub}
            with db.begin_nested():
                for t in competing_t.values():
                    _persist_link_and_allocate(
                        db, mid, t, b, "review", Decimal("0.65"),
                        "Multiple valid combined Tally subsets; manual review required", ZERO, "combined",
                    )
            review_bank_ids.add(b.txn_id)
        elif len(search.combos) == 1:
            chosen = search.combos[0]
            subset_sum = sum((tally_avail[t.voucher_no] for t in chosen), ZERO)
            amt_sc = Decimal("0.20") if abs(subset_sum - b_avail) <= AMOUNT_TOL else Decimal("0.15")
            desc = b.description or ""
            per_vch_scores = []
            for t in chosen:
                p_sc = score_party(t.party_ledger, b.description)
                d_sc = score_date_proximity(t.txn_date, b.txn_date, -1, 7)
                # Reference evidence: voucher number appears as a whole token in the bank description
                has_ref = re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(t.voucher_no)}(?![A-Za-z0-9])", desc, re.IGNORECASE
                )
                r_sc = Decimal("0.40") if has_ref else ZERO
                per_vch_scores.append((r_sc + p_sc + amt_sc + d_sc).quantize(CENT))
            conf = min(per_vch_scores)
            mid = new_match_id()
            if conf < MIN_ALLOC_CONFIDENCE:
                with db.begin_nested():
                    for t in chosen:
                        _persist_link_and_allocate(
                            db, mid, t, b, "review", conf,
                            "Combined Tally-Bank confidence below 0.75; manual review required",
                            ZERO, "combined",
                        )
                review_bank_ids.add(b.txn_id)
                continue
            with db.begin_nested():
                for t in chosen:
                    alloc_amt = min(tally_avail[t.voucher_no], bank_avail[b.txn_id])
                    if alloc_amt > ZERO:
                        _persist_link_and_allocate(
                            db, mid, t, b, "fuzzy", conf, "One bank line for several vouchers",
                            alloc_amt, "combined",
                        )
                        tally_avail[t.voucher_no] -= alloc_amt
                        bank_avail[b.txn_id] -= alloc_amt

    # ---- Pass 4: Amount mismatch -> review only (never allocate) ---------------------------------------------
    for t in tally_vouchers:
        if t.voucher_type == "Journal" or tally_avail[t.voucher_no] <= ZERO:
            continue
        for b in bank_txns:
            b_avail = bank_avail[b.txn_id]
            if b_avail <= ZERO or b.direction != t.direction:
                continue
            dd = (b.txn_date - t.txn_date).days
            if not (0 <= dd <= 3):
                continue
            pm = _party_match(party_index, t.party_ledger, b.description)
            if pm.confirmable and pm.sim >= Decimal("0.75"):
                diff = abs(b_avail - tally_avail[t.voucher_no])
                if CENT < diff <= max(Decimal("100.00"), tally_avail[t.voucher_no] * Decimal("0.01")):
                    mid = new_match_id()
                    with db.begin_nested():
                        _persist_link_and_allocate(
                            db, mid, t, b, "review", REVIEW_CONFIDENCE,
                            f"Amount mismatch: voucher {tally_avail[t.voucher_no]} vs bank {b_avail}",
                            ZERO, "exact",
                        )
                    break

    return counter