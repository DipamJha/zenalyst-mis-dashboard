"""Stage B (Tally <-> Bank) tests.

All reconciliation tests use persisted PostgreSQL rows (``SB-*`` ids, dates in 2031 so they cannot interact with
ingested assignment data) and verify BOTH ReconciliationLink rows and BankAllocation rows.
"""

import hashlib
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import BankAllocation, BankTransaction, ReconciliationGroup, ReconciliationLink, TallyVoucher
from app.reconciliation.allocations import AllocationError, allocate_tally_bank
from tests.stage_b_claude import (
    MAX_SUBSET_SIZE,
    PartyIndex,
    _classify_bank,
    _classify_journal,
    _party_match,
    _periods,
    _search_combos,
    run_stage_b,
)

D = Decimal


# ----------------------------------------------------------------------------------------------------------------
# Fixtures / builders
# ----------------------------------------------------------------------------------------------------------------


def _cleanup(db: Session) -> None:
    db.rollback()
    link_rows = db.execute(
        select(ReconciliationLink.match_id).where(
            ReconciliationLink.left_id.like("SB-%") | ReconciliationLink.right_id.like("SB-%")
        )
    ).all()
    match_ids = {r[0] for r in link_rows}
    db.query(BankAllocation).filter(
        BankAllocation.tally_voucher_no.like("SB-%") | BankAllocation.bank_txn_id.like("SB-%")
    ).delete(synchronize_session=False)
    db.query(ReconciliationLink).filter(
        ReconciliationLink.left_id.like("SB-%") | ReconciliationLink.right_id.like("SB-%")
    ).delete(synchronize_session=False)
    for gid in match_ids:
        if db.query(ReconciliationLink).filter(ReconciliationLink.match_id == gid).count() == 0:
            db.query(ReconciliationGroup).filter(ReconciliationGroup.match_id == gid).delete(synchronize_session=False)
    db.query(TallyVoucher).filter(TallyVoucher.voucher_no.like("SB-%")).delete(synchronize_session=False)
    db.query(BankTransaction).filter(BankTransaction.txn_id.like("SB-%")).delete(synchronize_session=False)
    db.commit()


@pytest.fixture()
def db() -> Session:
    session = SessionLocal()
    _cleanup(session)
    try:
        yield session
    finally:
        _cleanup(session)
        session.close()


def _h(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def tally(no: str, d: date, vtype: str, party: str, amount: str, direction: str | None = None,
          narration: str = "") -> TallyVoucher:
    direction = direction or ("in" if vtype == "Receipt" else "out")
    amt = D(amount)
    return TallyVoucher(
        voucher_no=no, txn_date=d, voucher_type=vtype, party_ledger=party, narration=narration,
        debit=amt if direction == "in" else D("0.00"), credit=amt if direction == "out" else D("0.00"),
        amount=amt, direction=direction, month=f"{d:%Y-%m}", raw_payload={}, row_hash=_h(no),
    )


def bank(txn_id: str, d: date, desc: str, amount: str, direction: str) -> BankTransaction:
    amt = D(amount)
    return BankTransaction(
        txn_id=txn_id, txn_date=d, description=desc,
        debit=amt if direction == "out" else D("0.00"), credit=amt if direction == "in" else D("0.00"),
        amount=amt, direction=direction, balance=D("0.00"), month=f"{d:%Y-%m}", raw_payload={}, row_hash=_h(txn_id),
    )


def journal_charge(no: str, d: date, amount: str, narration: str) -> TallyVoucher:
    return tally(no, d, "Journal", "Bank Charges", amount, "out", narration)


def journal_interest(no: str, d: date, amount: str, narration: str) -> TallyVoucher:
    return tally(no, d, "Journal", "Interest on FD", amount, "in", narration)


def commit(db: Session, *rows) -> None:
    db.add_all(rows)
    db.commit()


def run(db: Session) -> None:
    run_stage_b(db)
    db.commit()


def links_for(db: Session, voucher_no: str) -> list[ReconciliationLink]:
    return list(
        db.scalars(
            select(ReconciliationLink)
            .where(ReconciliationLink.left_source == "tally", ReconciliationLink.left_id == voucher_no)
            .order_by(ReconciliationLink.right_id)
        ).all()
    )


def allocs_for_voucher(db: Session, voucher_no: str) -> list[BankAllocation]:
    return list(
        db.scalars(
            select(BankAllocation).where(BankAllocation.tally_voucher_no == voucher_no).order_by(BankAllocation.bank_txn_id)
        ).all()
    )


def all_sb_allocs(db: Session) -> list[BankAllocation]:
    return list(db.scalars(select(BankAllocation).where(BankAllocation.tally_voucher_no.like("SB-%"))).all())


def snapshot(db: Session):
    links = sorted(
        (l.left_id, l.right_id, l.match_type, l.confidence, l.reason, l.needs_revalidation)
        for l in db.scalars(select(ReconciliationLink).where(ReconciliationLink.left_id.like("SB-%"))).all()
    )
    allocs = sorted(
        (a.id, a.tally_voucher_no, a.bank_txn_id, a.allocated_amount, a.allocation_type) for a in all_sb_allocs(db)
    )
    return links, allocs


def assert_invariants(db: Session) -> None:
    """Financial invariants that must hold after every Stage B run."""
    db.expire_all()
    allocs = all_sb_allocs(db)
    vouchers = {t.voucher_no: t for t in db.scalars(select(TallyVoucher).where(TallyVoucher.voucher_no.like("SB-%"))).all()}
    banks = {b.txn_id: b for b in db.scalars(select(BankTransaction).where(BankTransaction.txn_id.like("SB-%"))).all()}
    per_voucher: dict[str, Decimal] = {}
    per_bank: dict[str, Decimal] = {}
    for a in allocs:
        link = db.scalar(
            select(ReconciliationLink).where(
                ReconciliationLink.left_source == "tally", ReconciliationLink.left_id == a.tally_voucher_no,
                ReconciliationLink.right_source == "bank", ReconciliationLink.right_id == a.bank_txn_id,
            )
        )
        assert link is not None, f"allocation without persisted link: {a.tally_voucher_no}/{a.bank_txn_id}"
        assert link.match_type in {"exact", "fuzzy"}
        assert link.confidence >= D("0.75")
        assert link.needs_revalidation is False
        assert vouchers[a.tally_voucher_no].direction == banks[a.bank_txn_id].direction
        per_voucher[a.tally_voucher_no] = per_voucher.get(a.tally_voucher_no, D("0")) + a.allocated_amount
        per_bank[a.bank_txn_id] = per_bank.get(a.bank_txn_id, D("0")) + a.allocated_amount
    for vno, total in per_voucher.items():
        assert total <= vouchers[vno].amount, f"voucher {vno} over-allocated"
    for bid, total in per_bank.items():
        assert total <= banks[bid].amount, f"bank {bid} over-allocated"
    # review links never carry allocations
    for l in db.scalars(select(ReconciliationLink).where(ReconciliationLink.left_id.like("SB-%"))).all():
        if l.match_type == "review":
            assert db.scalar(
                select(BankAllocation).where(
                    BankAllocation.tally_voucher_no == l.left_id, BankAllocation.bank_txn_id == l.right_id
                )
            ) is None


# ----------------------------------------------------------------------------------------------------------------
# Pure helper unit tests (no database)
# ----------------------------------------------------------------------------------------------------------------


def test_period_parsing_and_classification_helpers() -> None:
    assert _periods("Bank charges for Jul 2026 as per statement") == {(2026, 7)}
    assert _periods("ECS RTN CHGS INCL GST 17JUL26") == {(2026, 7)}
    assert _periods("SWEEP FD INT CR AUG26 A/C 50300099187") == {(2026, 8)}
    assert _periods("MARUTI 26 PARTS") == set()
    assert _classify_bank(bank("X", date(2031, 7, 1), "RTGS CHGS INCL GST 89356459", "29.50", "out")) == "bank_charge"
    assert _classify_bank(bank("X", date(2031, 7, 1), "SWEEP FD INT CR JUL31", "10.00", "in")) == "interest"
    # transfers to parties whose name contains a keyword are never charges/interest
    assert _classify_bank(bank("X", date(2031, 7, 1), "RTGS DR-HDFC0001-INTEREST HOLDINGS", "10.00", "out")) is None
    # wrong direction for the class
    assert _classify_bank(bank("X", date(2031, 7, 1), "SMS ALERT CHGS JUL31", "10.00", "in")) is None
    assert _classify_journal(journal_charge("J", date(2031, 7, 31), "10.00", "Bank charges for Jul 2031")) == "bank_charge"
    assert _classify_journal(journal_interest("J", date(2031, 7, 31), "10.00", "FD sweep interest")) == "interest"
    # Journal whose ledger/narration says nothing about charges/interest is not classifiable
    assert _classify_journal(tally("J", date(2031, 7, 31), "Journal", "Suspense", "10.00", "out", "adjustment")) is None


def test_combo_search_finds_single_and_multi_line_and_is_deterministic() -> None:
    items = [("A", D("1000.00")), ("B", D("400.00")), ("C", D("600.00"))]
    res = _search_combos(items, amount=lambda x: x[1], order_key=lambda x: (x[0],), target=D("1000.00"), min_size=1)
    names = sorted(tuple(sorted(n for n, _ in c)) for c in res.combos)
    assert names == [("A",), ("B", "C")] and res.complete
    res2 = _search_combos(list(reversed(items)), amount=lambda x: x[1], order_key=lambda x: (x[0],),
                          target=D("1000.00"), min_size=1)
    assert res.combos == res2.combos  # input order does not matter


def test_combo_search_respects_max_size_and_bounds_work() -> None:
    items = [(f"L{i:02d}", D("10.00")) for i in range(40)]
    # 7 x 10.00 needs 7 lines > MAX_SUBSET_SIZE -> no combination may be reported
    res = _search_combos(items, amount=lambda x: x[1], order_key=lambda x: (x[0],), target=D("70.00"), min_size=1)
    assert res.combos == [] and res.complete and MAX_SUBSET_SIZE == 6
    # many symmetric combinations -> capped, flagged incomplete (=> cannot be declared unique)
    res = _search_combos(items, amount=lambda x: x[1], order_key=lambda x: (x[0],), target=D("20.00"), min_size=1)
    assert len(res.combos) > 1 and not res.complete


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 1/2: legitimate Journal matches with sufficient evidence
# ----------------------------------------------------------------------------------------------------------------


def test_01_legit_exact_590_journal_match_with_evidence(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-590", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031 as per statement"),
        bank("SB-BNK-590", date(2031, 7, 17), "ECS RTN CHGS INCL GST 17JUL31", "590.00", "out"),
    )
    run(db)
    [link] = links_for(db, "SB-JNL-590")
    assert link.right_id == "SB-BNK-590" and link.match_type == "fuzzy" and link.confidence >= D("0.75")
    assert link.needs_revalidation is False
    [alloc] = allocs_for_voucher(db, "SB-JNL-590")
    assert alloc.bank_txn_id == "SB-BNK-590" and alloc.allocated_amount == D("590.00")
    assert alloc.allocation_type == "bank_charge"
    assert_invariants(db)


def test_02_legit_exact_350_journal_match_with_evidence(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-350", date(2031, 8, 31), "350.00", "Bank charges for Aug 2031 as per statement"),
        bank("SB-BNK-350", date(2031, 8, 29), "FOLIO MAINT CHGS AUG31", "350.00", "out"),
    )
    run(db)
    [link] = links_for(db, "SB-JNL-350")
    assert link.match_type == "fuzzy" and link.confidence >= D("0.75")
    [alloc] = allocs_for_voucher(db, "SB-JNL-350")
    assert alloc.allocated_amount == D("350.00") and alloc.allocation_type == "bank_charge"
    assert_invariants(db)


def test_journal_interest_match_with_evidence(db: Session) -> None:
    commit(
        db,
        journal_interest("SB-JNL-INT", date(2031, 7, 31), "41236.00", "FD sweep interest for Jul 2031"),
        bank("SB-BNK-INT", date(2031, 7, 31), "SWEEP FD INT CR JUL31 A/C 50300099187", "41236.00", "in"),
    )
    run(db)
    [alloc] = allocs_for_voucher(db, "SB-JNL-INT")
    assert alloc.allocation_type == "interest" and alloc.allocated_amount == D("41236.00")
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 3: unsupported 590 transaction associated with JNL-0089
# ----------------------------------------------------------------------------------------------------------------


def test_03_unsupported_590_next_to_monthly_journal_is_never_allocated(db: Session) -> None:
    """Shape of the real JNL-0089: 80 RTGS charges (29.50) + SMS (17.70) = 2,377.70 booked by the Journal.

    The 590.00 'ECS RTN CHGS' debit is NOT part of that total. Nothing may be allocated to it (or to anything),
    even though it carries the same month tag, direction and a charge keyword.
    """
    rows = [journal_charge("SB-JNL-0089", date(2031, 7, 31), "2377.70", "Bank charges for Jul 2031 as per statement")]
    for i in range(80):
        rows.append(bank(f"SB-R-{i:03d}", date(2031, 7, 3 + (i % 25)), f"RTGS CHGS INCL GST {89000000 + i}", "29.50", "out"))
    rows.append(bank("SB-SMS", date(2031, 7, 31), "SMS ALERT CHGS JUL31", "17.70", "out"))
    rows.append(bank("SB-ECS-590", date(2031, 7, 17), "ECS RTN CHGS INCL GST 17JUL31", "590.00", "out"))
    commit(db, *rows)
    run(db)
    assert all_sb_allocs(db) == []
    assert [l for l in links_for(db, "SB-JNL-0089") if l.match_type in {"exact", "fuzzy"}] == []
    assert db.scalar(select(BankAllocation).where(BankAllocation.bank_txn_id == "SB-ECS-590")) is None
    assert_invariants(db)


def test_03b_590_with_only_generic_keyword_amount_and_date_goes_to_review(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-0089B", date(2031, 7, 31), "590.00", "Charges"),
        bank("SB-BNK-GEN590", date(2031, 7, 17), "BANK CHARGES", "590.00", "out"),
    )
    run(db)
    [link] = links_for(db, "SB-JNL-0089B")
    assert link.match_type == "review"
    assert "independent evidence" in link.reason
    assert all_sb_allocs(db) == []
    assert_invariants(db)


def test_03c_590_tagged_with_a_different_period_is_not_even_a_candidate(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-0089C", date(2031, 7, 31), "590.00", "Bank charges for Jul 2031 as per statement"),
        bank("SB-BNK-JUN590", date(2031, 7, 2), "ECS RTN CHGS INCL GST 28JUN31", "590.00", "out"),
    )
    run(db)
    assert links_for(db, "SB-JNL-0089C") == [] and all_sb_allocs(db) == []


# ----------------------------------------------------------------------------------------------------------------
# Mandatory cases 4/5: competing combinations (incl. the single-candidate shortcut defect)
# ----------------------------------------------------------------------------------------------------------------


def test_04_journal_1000_single_vs_two_line_combination_goes_to_review(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-1000", date(2031, 7, 31), "1000.00", "Bank charges for Jul 2031 as per statement"),
        bank("SB-BNK-A", date(2031, 7, 10), "ADHOC CHGS INCL GST JUL31 A", "1000.00", "out"),
        bank("SB-BNK-B", date(2031, 7, 11), "ADHOC CHGS INCL GST JUL31 B", "400.00", "out"),
        bank("SB-BNK-C", date(2031, 7, 12), "ADHOC CHGS INCL GST JUL31 C", "600.00", "out"),
    )
    run(db)
    links = links_for(db, "SB-JNL-1000")
    assert [l.right_id for l in links] == ["SB-BNK-A", "SB-BNK-B", "SB-BNK-C"]
    assert all(l.match_type == "review" for l in links)
    assert all("Multiple valid" in l.reason for l in links)
    assert all_sb_allocs(db) == []
    assert_invariants(db)


def test_05_multiple_valid_multi_line_subsets_go_to_review(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-MULTI", date(2031, 7, 31), "1000.00", "SMS alert charges Jul 2031"),
        bank("SB-BNK-M4", date(2031, 7, 5), "SMS ALERT CHGS JUL31 A", "400.00", "out"),
        bank("SB-BNK-M6", date(2031, 7, 6), "SMS ALERT CHGS JUL31 B", "600.00", "out"),
        bank("SB-BNK-M3", date(2031, 7, 7), "SMS ALERT CHGS JUL31 C", "300.00", "out"),
        bank("SB-BNK-M7", date(2031, 7, 8), "SMS ALERT CHGS JUL31 D", "700.00", "out"),
    )
    run(db)
    links = links_for(db, "SB-JNL-MULTI")
    assert len(links) == 4 and all(l.match_type == "review" for l in links)
    assert all_sb_allocs(db) == []
    assert_invariants(db)


def test_05b_unique_multi_line_combination_with_strong_evidence_is_allocated(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-U2", date(2031, 7, 31), "1000.00", "SMS alert charges Jul 2031"),
        bank("SB-BNK-U4", date(2031, 7, 5), "SMS ALERT CHGS JUL31 A", "400.00", "out"),
        bank("SB-BNK-U6", date(2031, 7, 6), "SMS ALERT CHGS JUL31 B", "600.00", "out"),
        bank("SB-BNK-U9", date(2031, 7, 7), "SMS ALERT CHGS JUL31 C", "900.00", "out"),
    )
    run(db)
    allocs = allocs_for_voucher(db, "SB-JNL-U2")
    assert [(a.bank_txn_id, a.allocated_amount) for a in allocs] == [("SB-BNK-U4", D("400.00")), ("SB-BNK-U6", D("600.00"))]
    assert all(l.match_type == "fuzzy" and l.confidence >= D("0.75") for l in links_for(db, "SB-JNL-U2"))
    assert db.scalar(select(BankAllocation).where(BankAllocation.bank_txn_id == "SB-BNK-U9")) is None
    assert_invariants(db)


def test_05c_multi_line_with_period_tag_only_is_not_enough(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-P2", date(2031, 7, 31), "1000.00", "Bank charges for Jul 2031 as per statement"),
        bank("SB-BNK-P4", date(2031, 7, 5), "CHGS INCL GST JUL31 A", "400.00", "out"),
        bank("SB-BNK-P6", date(2031, 7, 6), "CHGS INCL GST JUL31 B", "600.00", "out"),
    )
    run(db)
    links = links_for(db, "SB-JNL-P2")
    assert len(links) == 2 and all(l.match_type == "review" for l in links)
    assert all_sb_allocs(db) == []


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 6: Journal vouchers competing for the same bank transaction (order independent)
# ----------------------------------------------------------------------------------------------------------------


def test_06_two_journals_competing_for_same_bank_line_both_go_to_review(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-C1", date(2031, 7, 30), "590.00", "ECS return charges for Jul 2031"),
        journal_charge("SB-JNL-C2", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031"),
        bank("SB-BNK-ONE", date(2031, 7, 17), "ECS RTN CHGS INCL GST 17JUL31", "590.00", "out"),
    )
    run(db)
    for vno in ("SB-JNL-C1", "SB-JNL-C2"):
        [l] = links_for(db, vno)
        assert l.right_id == "SB-BNK-ONE" and l.match_type == "review"
    assert all_sb_allocs(db) == []
    assert_invariants(db)


def test_06b_overlap_detected_through_multi_line_combination_before_any_allocation(db: Session) -> None:
    """J1 (590) is uniquely {B590}; J2 (1000) is uniquely {B590, B410}. B590 is claimed by both -> neither allocates.

    The claim map is computed over ALL valid combinations of ALL Journals up front, so the result does not depend
    on which Journal is processed first (J1 sorts before J2 here; swap the voucher numbers and nothing changes).
    """
    for first, second in (("SB-JNL-D1", "SB-JNL-D2"), ("SB-JNL-D2", "SB-JNL-D1")):
        _cleanup(db)
        commit(
            db,
            journal_charge(first, date(2031, 7, 30), "590.00", "SMS alert charges Jul 2031"),
            journal_charge(second, date(2031, 7, 31), "1000.00", "SMS alert charges Jul 2031"),
            bank("SB-BNK-590", date(2031, 7, 5), "SMS ALERT CHGS JUL31 A", "590.00", "out"),
            bank("SB-BNK-410", date(2031, 7, 6), "SMS ALERT CHGS JUL31 B", "410.00", "out"),
        )
        run(db)
        assert all_sb_allocs(db) == []
        for vno in (first, second):
            ls = links_for(db, vno)
            assert ls and all(l.match_type == "review" for l in ls)
            assert all("Overlapping" in l.reason for l in ls)
        assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 7: coincidental bank-charge sums without independent evidence
# ----------------------------------------------------------------------------------------------------------------


def test_07_coincidental_sum_of_generic_charge_lines_is_not_allocated(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-COIN", date(2031, 7, 31), "1000.00", "Charges"),
        bank("SB-BNK-G1", date(2031, 7, 5), "BANK CHARGES", "400.00", "out"),
        bank("SB-BNK-G2", date(2031, 7, 6), "BANK CHARGES", "600.00", "out"),
    )
    run(db)
    links = links_for(db, "SB-JNL-COIN")
    assert len(links) == 2 and all(l.match_type == "review" for l in links)
    assert all_sb_allocs(db) == []
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory cases 8/9: direction and date window
# ----------------------------------------------------------------------------------------------------------------


def test_08_wrong_direction_never_matches(db: Session) -> None:
    commit(
        db,
        # Journal charge (out) vs bank CREDIT with matching evidence
        journal_charge("SB-JNL-DIR1", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031"),
        bank("SB-BNK-DIR1", date(2031, 7, 17), "ECS RTN CHGS INCL GST 17JUL31", "590.00", "in"),
        # Journal interest (in) vs bank DEBIT
        journal_interest("SB-JNL-DIR2", date(2031, 7, 31), "1250.00", "FD sweep interest for Jul 2031"),
        bank("SB-BNK-DIR2", date(2031, 7, 31), "SWEEP FD INT DR JUL31", "1250.00", "out"),
        # Receipt vs bank DEBIT, same party, same amount
        tally("SB-RCT-DIR", date(2031, 7, 12), "Receipt", "Alpha Builders", "1500.00"),
        bank("SB-BNK-DIR3", date(2031, 7, 12), "RTGS DR-ALPHA BUILDERS", "1500.00", "out"),
    )
    run(db)
    for vno in ("SB-JNL-DIR1", "SB-JNL-DIR2", "SB-RCT-DIR"):
        assert links_for(db, vno) == []
    assert all_sb_allocs(db) == []


def test_09_journal_date_window_same_month_or_within_5_days(db: Session) -> None:
    commit(
        db,
        # same month, far apart -> allowed
        journal_charge("SB-JNL-W1", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031"),
        bank("SB-BNK-W1", date(2031, 7, 2), "ECS RTN CHGS INCL GST JUL31", "590.00", "out"),
        # different month but 2 days apart -> allowed
        journal_charge("SB-JNL-W2", date(2031, 10, 2), "350.00", "ECS return charges for Sep 2031"),
        bank("SB-BNK-W2", date(2031, 9, 30), "ECS RTN CHGS INCL GST SEP31", "350.00", "out"),
        # different month and 6 days apart -> outside the window
        journal_charge("SB-JNL-W3", date(2031, 12, 7), "410.00", "ECS return charges for Nov 2031"),
        bank("SB-BNK-W3", date(2031, 11, 30), "ECS RTN CHGS INCL GST NOV31", "410.00", "out"),
    )
    run(db)
    assert [a.bank_txn_id for a in allocs_for_voucher(db, "SB-JNL-W1")] == ["SB-BNK-W1"]
    assert [a.bank_txn_id for a in allocs_for_voucher(db, "SB-JNL-W2")] == ["SB-BNK-W2"]
    assert links_for(db, "SB-JNL-W3") == [] and allocs_for_voucher(db, "SB-JNL-W3") == []
    assert_invariants(db)


def test_exact_pass_date_window_boundaries(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-DM1", date(2031, 7, 10), "Receipt", "Beta Infra", "2500.00"),
        bank("SB-BNK-DM1", date(2031, 7, 9), "RTGS CR-BETA INFRA", "2500.00", "in"),  # -1 day: ok
        tally("SB-RCT-D10", date(2031, 7, 1), "Receipt", "Delta Infra", "2600.00"),
        bank("SB-BNK-D10", date(2031, 7, 11), "RTGS CR-DELTA INFRA", "2600.00", "in"),  # +10 days: ok
        tally("SB-RCT-D11", date(2031, 7, 1), "Receipt", "Gamma Infra", "2700.00"),
        bank("SB-BNK-D11", date(2031, 7, 12), "RTGS CR-GAMMA INFRA", "2700.00", "in"),  # +11 days: outside
        tally("SB-RCT-DM2", date(2031, 7, 10), "Receipt", "Omega Infra", "2800.00"),
        bank("SB-BNK-DM2", date(2031, 7, 8), "RTGS CR-OMEGA INFRA", "2800.00", "in"),  # -2 days: outside
    )
    run(db)
    assert len(allocs_for_voucher(db, "SB-RCT-DM1")) == 1
    assert len(allocs_for_voucher(db, "SB-RCT-D10")) == 1
    assert allocs_for_voucher(db, "SB-RCT-D11") == []
    assert allocs_for_voucher(db, "SB-RCT-DM2") == []
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 10: idempotent rerun
# ----------------------------------------------------------------------------------------------------------------


def test_10_idempotent_rerun_keeps_confirmed_allocations_and_review_state(db: Session) -> None:
    commit(
        db,
        # confirmed exact
        tally("SB-RCT-I1", date(2031, 7, 1), "Receipt", "Quillon Logistics Parks", "5000.00"),
        bank("SB-BNK-I1", date(2031, 7, 2), "RTGS CR-QUILLON LOGISTICS PARKS", "5000.00", "in"),
        # confirmed journal
        journal_charge("SB-JNL-I2", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031"),
        bank("SB-BNK-I2", date(2031, 7, 17), "ECS RTN CHGS INCL GST 17JUL31", "590.00", "out"),
        # review: tie
        tally("SB-RCT-I3", date(2031, 7, 20), "Receipt", "Gamma Works", "3333.00"),
        bank("SB-BNK-I3A", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        bank("SB-BNK-I3B", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        # review: journal combos
        journal_charge("SB-JNL-I4", date(2031, 8, 31), "1000.00", "Bank charges for Aug 2031"),
        bank("SB-BNK-I4A", date(2031, 8, 5), "ADHOC CHGS AUG31 A", "1000.00", "out"),
        bank("SB-BNK-I4B", date(2031, 8, 6), "ADHOC CHGS AUG31 B", "400.00", "out"),
        bank("SB-BNK-I4C", date(2031, 8, 7), "ADHOC CHGS AUG31 C", "600.00", "out"),
    )
    run(db)
    first = snapshot(db)
    assert len(first[1]) == 2  # only the two confirmed allocations
    for _ in range(3):
        run(db)
        links, allocs = snapshot(db)
        assert allocs == first[1]  # identical rows, identical ids: nothing deleted/re-created
        assert links == first[0]
        assert_invariants(db)


def test_10b_rerun_does_not_duplicate_review_groups_or_links(db: Session) -> None:
    commit(
        db,
        journal_charge("SB-JNL-RG", date(2031, 8, 31), "1000.00", "Bank charges for Aug 2031"),
        bank("SB-BNK-RGA", date(2031, 8, 5), "ADHOC CHGS AUG31 A", "1000.00", "out"),
        bank("SB-BNK-RGB", date(2031, 8, 6), "ADHOC CHGS AUG31 B", "400.00", "out"),
        bank("SB-BNK-RGC", date(2031, 8, 7), "ADHOC CHGS AUG31 C", "600.00", "out"),
    )
    run(db)
    run(db)
    run(db)
    assert len(links_for(db, "SB-JNL-RG")) == 3
    groups = {l.match_id for l in links_for(db, "SB-JNL-RG")}
    assert len(groups) == 1


def test_10c_needs_revalidation_link_never_allocates_and_is_recomputed(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-RV", date(2031, 7, 1), "Receipt", "Quillon Logistics Parks", "5000.00"),
        bank("SB-BNK-RV", date(2031, 7, 2), "RTGS CR-QUILLON LOGISTICS PARKS", "5000.00", "in"),
    )
    run(db)
    [link] = links_for(db, "SB-RCT-RV")
    [alloc] = allocs_for_voucher(db, "SB-RCT-RV")
    # corrected source row -> link flagged; direct allocation attempts are refused
    link.needs_revalidation = True
    db.commit()
    with pytest.raises(AllocationError):
        allocate_tally_bank(db, "SB-RCT-RV", "SB-BNK-RV", D("1.00"), "exact", "exact")
    db.rollback()
    run(db)  # Stage B drops the revalidation link + its allocation and re-derives them
    [link2] = links_for(db, "SB-RCT-RV")
    [alloc2] = allocs_for_voucher(db, "SB-RCT-RV")
    assert link2.needs_revalidation is False and link2.match_type == "exact"
    assert alloc2.allocated_amount == D("5000.00")
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 11: party-prefix collisions
# ----------------------------------------------------------------------------------------------------------------


def test_party_match_unit_collision_detection() -> None:
    idx = PartyIndex({
        "marigold educational society", "marigold educational trust", "zephyrine infrastructure",
        "sri lakshmi sand aggregates", "sri lakshmi traders",
    })
    # truncated fragment shared by two parties -> collision (not confirmable)
    pm = _party_match(idx, "Marigold Educational Society", "MARIGOLD EDUCA")
    assert pm.kind == "collision" and not pm.confirmable
    # 12-char prefix path with a colliding party -> collision
    pm = _party_match(idx, "Marigold Educational Society", "MARIGOLD EDUCA 4471920 RTGS REF 5521")
    assert pm.kind == "collision" and not pm.confirmable
    # unique prefix -> still allowed (recall preserved)
    pm = _party_match(idx, "Zephyrine Infrastructure", "ZEPHYRINE INFR 4471920 RTGS REF 5521")
    assert pm.kind == "prefix" and pm.confirmable and pm.sim == D("0.85")
    pm = _party_match(idx, "Zephyrine Infrastructure", "ZEPHYRINE INFR")
    assert pm.kind == "strong"
    # full name in the description is unambiguous even though another party shares the 12-char prefix
    pm = _party_match(idx, "Marigold Educational Society", "RTGS CR-X-MARIGOLD EDUCATIONAL SOCIETY")
    assert pm.kind == "strong"
    # a "prefix" that is just two whole words (cut after a space) is not a truncation signal
    assert PartyIndex.prefix_of("sri lakshmi sand aggregates") is None  # "sri lakshmi " -> two whole words
    assert PartyIndex.prefix_of("marigold educational society") == "marigold edu"  # genuine mid-word cut


@pytest.mark.parametrize("description", ["MARIGOLD EDUCA", "MARIGOLD EDUCA 4471920 RTGS REF 5521"])
def test_11_colliding_12_char_prefix_parties_are_review_only(db: Session, description: str) -> None:
    commit(
        db,
        tally("SB-RCT-K1", date(2031, 7, 22), "Receipt", "Marigold Educational Society", "7777.00"),
        # second party sharing the same 12-char normalized prefix exists in the books
        tally("SB-RCT-K2", date(2031, 7, 22), "Receipt", "Marigold Educational Trust", "1111.00"),
        bank("SB-BNK-K1", date(2031, 7, 23), description, "7777.00", "in"),
    )
    run(db)
    [link] = links_for(db, "SB-RCT-K1")
    assert link.right_id == "SB-BNK-K1" and link.match_type == "review"
    assert "prefix shared by different parties" in link.reason
    assert all_sb_allocs(db) == []
    assert_invariants(db)


def test_11b_two_receipts_of_colliding_parties_do_not_grab_the_same_truncated_bank_line(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-K3", date(2031, 7, 22), "Receipt", "Marigold Educational Society", "7777.00"),
        tally("SB-RCT-K4", date(2031, 7, 22), "Receipt", "Marigold Educational Trust", "7777.00"),
        bank("SB-BNK-K3", date(2031, 7, 23), "MARIGOLD EDUCA", "7777.00", "in"),
    )
    run(db)
    for vno in ("SB-RCT-K3", "SB-RCT-K4"):
        [l] = links_for(db, vno)
        assert l.match_type == "review"
    assert all_sb_allocs(db) == []


def test_11c_unique_truncated_prefix_is_still_matched(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-KU", date(2031, 7, 22), "Receipt", "Zephyrine Infrastructure", "7777.00"),
        bank("SB-BNK-KU", date(2031, 7, 23), "ZEPHYRINE INFR 4471920 RTGS REF 5521", "7777.00", "in"),
    )
    run(db)
    [alloc] = allocs_for_voucher(db, "SB-RCT-KU")
    assert alloc.bank_txn_id == "SB-BNK-KU" and alloc.allocation_type == "exact"
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 12: allocation limits / no double counting
# ----------------------------------------------------------------------------------------------------------------


def test_12_no_double_allocation_of_a_bank_line_or_voucher(db: Session) -> None:
    commit(
        db,
        # two identical receipts, one bank line: only ONE voucher may consume it
        tally("SB-RCT-L1", date(2031, 7, 1), "Receipt", "Quillon Logistics Parks", "5000.00"),
        tally("SB-RCT-L2", date(2031, 7, 2), "Receipt", "Quillon Logistics Parks", "5000.00"),
        bank("SB-BNK-L1", date(2031, 7, 3), "RTGS CR-QUILLON LOGISTICS PARKS", "5000.00", "in"),
    )
    run(db)
    run(db)
    allocs = all_sb_allocs(db)
    assert len(allocs) == 1 and allocs[0].allocated_amount == D("5000.00")
    assert sum(a.allocated_amount for a in allocs if a.bank_txn_id == "SB-BNK-L1") == D("5000.00")
    assert_invariants(db)

    # the allocation service itself refuses to over-allocate either side
    consumed_voucher = allocs[0].tally_voucher_no
    other_voucher = "SB-RCT-L2" if consumed_voucher == "SB-RCT-L1" else "SB-RCT-L1"
    with pytest.raises(AllocationError):
        allocate_tally_bank(db, consumed_voucher, "SB-BNK-L1", D("0.01"), "exact", "exact")  # existing pair, new amount
    db.rollback()
    # a confirmed link between the other voucher and the (fully used) bank line must still be refused
    from app.models import ReconciliationGroup as G

    db.add(G(match_id="MSBX1"))
    db.add(ReconciliationLink(match_id="MSBX1", left_source="tally", left_id=other_voucher, right_source="bank",
                              right_id="SB-BNK-L1", match_type="exact", confidence=D("1.00"), reason="test",
                              needs_revalidation=False))
    db.flush()
    with pytest.raises(AllocationError):
        allocate_tally_bank(db, other_voucher, "SB-BNK-L1", D("5000.00"), "exact", "exact")
    db.rollback()
    assert_invariants(db)


def test_12b_journal_lines_already_consumed_by_exact_pass_are_not_reused(db: Session) -> None:
    commit(
        db,
        # a Payment whose party text is literally a charge-ish name consumes the bank line first (exact pass)
        tally("SB-PMT-FEE", date(2031, 7, 17), "Payment", "ECS Return Charges", "590.00"),
        bank("SB-BNK-FEE", date(2031, 7, 17), "ECS RETURN CHARGES", "590.00", "out"),
        journal_charge("SB-JNL-FEE", date(2031, 7, 31), "590.00", "ECS return charges for Jul 2031"),
    )
    run(db)
    assert [a.tally_voucher_no for a in all_sb_allocs(db)] == ["SB-PMT-FEE"]
    assert links_for(db, "SB-JNL-FEE") == []
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Mandatory case 13: review-only candidates never create allocations
# ----------------------------------------------------------------------------------------------------------------


def test_13_review_only_candidates_never_create_allocations(db: Session) -> None:
    commit(
        db,
        # tied closest-date exact candidates
        tally("SB-RCT-T", date(2031, 7, 20), "Receipt", "Gamma Works", "3333.00"),
        bank("SB-BNK-T1", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        bank("SB-BNK-T2", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        bank("SB-BNK-T3", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        # amount mismatch
        tally("SB-PMT-MIS", date(2031, 7, 8), "Payment", "Balaji Cements", "10000.00"),
        bank("SB-BNK-MIS", date(2031, 7, 9), "RTGS DR-BALAJI CEMENTS", "9980.00", "out"),
        # Journal with insufficient evidence
        journal_charge("SB-JNL-RV", date(2031, 7, 31), "590.00", "Charges"),
        bank("SB-BNK-RV", date(2031, 7, 17), "BANK CHARGES", "590.00", "out"),
    )
    run(db)
    t_links = links_for(db, "SB-RCT-T")
    assert [l.right_id for l in t_links] == ["SB-BNK-T1", "SB-BNK-T2", "SB-BNK-T3"]  # all tied lines are listed
    assert all(l.match_type == "review" for l in t_links)
    assert [l.match_type for l in links_for(db, "SB-PMT-MIS")] == ["review"]
    assert [l.match_type for l in links_for(db, "SB-JNL-RV")] == ["review"]
    assert all_sb_allocs(db) == []
    assert_invariants(db)
    # and the allocation service refuses to turn a review link into an allocation
    with pytest.raises(AllocationError):
        allocate_tally_bank(db, "SB-RCT-T", "SB-BNK-T1", D("3333.00"), "exact", "exact")
    with pytest.raises(AllocationError):
        allocate_tally_bank(db, "SB-RCT-T", "SB-BNK-T1", D("3333.00"), "exact", "review")
    db.rollback()
    assert all_sb_allocs(db) == []


def test_13b_review_linked_bank_line_is_not_auto_allocated_by_combined_pass(db: Session) -> None:
    commit(
        db,
        # single voucher with two tied bank candidates (review)...
        tally("SB-RCT-X", date(2031, 7, 20), "Receipt", "Gamma Works", "3000.00"),
        bank("SB-BNK-X1", date(2031, 7, 21), "RTGS CR-GAMMA WORKS SB-RCT-X1 SB-RCT-X2", "3000.00", "in"),
        bank("SB-BNK-X2", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3000.00", "in"),
        # ...while two other vouchers of the same party sum to the same bank line and are named in its description
        tally("SB-RCT-X1", date(2031, 7, 20), "Receipt", "Gamma Works", "1000.00"),
        tally("SB-RCT-X2", date(2031, 7, 20), "Receipt", "Gamma Works", "2000.00"),
    )
    run(db)
    assert all_sb_allocs(db) == []
    assert {l.match_type for l in links_for(db, "SB-RCT-X")} == {"review"}
    assert_invariants(db)


# ----------------------------------------------------------------------------------------------------------------
# Existing behaviour kept: exact pass, combined pass, amount mismatch, truncated prefix
# ----------------------------------------------------------------------------------------------------------------


def test_exact_receipt_payment_and_tied_candidates(db: Session) -> None:
    commit(
        db,
        tally("SB-PMT-1", date(2031, 7, 10), "Payment", "Balaji Cements", "4000.00"),
        bank("SB-BNK-P1", date(2031, 7, 11), "RTGS DR-BALAJI CEMENTS", "4000.00", "out"),
        tally("SB-RCT-TIE", date(2031, 7, 20), "Receipt", "Gamma Works", "3333.00"),
        bank("SB-BNK-T1", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
        bank("SB-BNK-T2", date(2031, 7, 21), "RTGS CR-GAMMA WORKS", "3333.00", "in"),
    )
    run(db)
    [a] = allocs_for_voucher(db, "SB-PMT-1")
    assert a.bank_txn_id == "SB-BNK-P1" and a.allocation_type == "exact" and a.allocated_amount == D("4000.00")
    [l] = links_for(db, "SB-PMT-1")
    assert l.match_type == "exact" and l.confidence == D("1.00")
    assert allocs_for_voucher(db, "SB-RCT-TIE") == []
    assert [l.match_type for l in links_for(db, "SB-RCT-TIE")] == ["review", "review"]
    assert_invariants(db)


def test_combined_bank_line_settles_two_vouchers_when_references_present(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-C1", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1000.00"),
        tally("SB-RCT-C2", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "2000.00"),
        bank("SB-BNK-COMB", date(2031, 7, 6), "RTGS CR-TUNGABHADRA BUILDERS SB-RCT-C1 SB-RCT-C2", "3000.00", "in"),
    )
    run(db)
    comb = db.query(BankAllocation).filter(BankAllocation.bank_txn_id == "SB-BNK-COMB").all()
    assert len(comb) == 2 and sum(a.allocated_amount for a in comb) == D("3000.00")
    assert {a.allocation_type for a in comb} == {"combined"}
    assert_invariants(db)


def test_combined_without_reference_evidence_stays_review(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-N1", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1000.00"),
        tally("SB-RCT-N2", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "2000.00"),
        bank("SB-BNK-NCOMB", date(2031, 7, 6), "RTGS CR-TUNGABHADRA BUILDERS", "3000.00", "in"),
    )
    run(db)
    assert all_sb_allocs(db) == []
    assert {l.match_type for l in links_for(db, "SB-RCT-N1")} == {"review"}


def test_combined_voucher_reference_must_be_whole_token(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-E1", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1000.00"),
        tally("SB-RCT-E2", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "2000.00"),
        # "SB-RCT-E10"/"SB-RCT-E20" merely START with the voucher numbers -> not evidence
        bank("SB-BNK-ECOMB", date(2031, 7, 6), "RTGS CR-TUNGABHADRA BUILDERS SB-RCT-E10 SB-RCT-E20", "3000.00", "in"),
    )
    run(db)
    assert all_sb_allocs(db) == []


def test_combined_ambiguous_subsets_go_to_review(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-A1", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1000.00"),
        tally("SB-RCT-A2", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "2000.00"),
        tally("SB-RCT-A3", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1500.00"),
        tally("SB-RCT-A4", date(2031, 7, 5), "Receipt", "Tungabhadra Builders", "1500.00"),
        bank("SB-BNK-ACOMB", date(2031, 7, 6),
             "RTGS CR-TUNGABHADRA BUILDERS SB-RCT-A1 SB-RCT-A2 SB-RCT-A3 SB-RCT-A4", "3000.00", "in"),
    )
    run(db)
    assert all_sb_allocs(db) == []
    assert {l.match_type for l in links_for(db, "SB-RCT-A1")} == {"review"}


def test_amount_mismatch_is_review_only(db: Session) -> None:
    commit(
        db,
        tally("SB-PMT-MIS", date(2031, 7, 8), "Payment", "Balaji Cements", "10000.00"),
        bank("SB-BNK-MIS", date(2031, 7, 9), "RTGS DR-BALAJI CEMENTS", "9980.00", "out"),
    )
    run(db)
    [l] = links_for(db, "SB-PMT-MIS")
    assert l.match_type == "review" and "Amount mismatch" in l.reason
    assert all_sb_allocs(db) == []


def test_truncated_bank_description_unique_party_still_matches(db: Session) -> None:
    commit(
        db,
        tally("SB-RCT-PRE", date(2031, 7, 22), "Receipt", "Kanchi Educational Society", "7777.00"),
        bank("SB-BNK-PRE", date(2031, 7, 23), "KANCHI EDUCA", "7777.00", "in"),
    )
    run(db)
    [a] = allocs_for_voucher(db, "SB-RCT-PRE")
    assert a.bank_txn_id == "SB-BNK-PRE" and a.allocated_amount == D("7777.00")
    assert_invariants(db)