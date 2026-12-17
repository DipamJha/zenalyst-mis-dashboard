from datetime import date
from decimal import Decimal

from app.reconciliation.scoring import score_sap_tally_candidate


def test_exact_full_payment_with_tds() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("1389607.00"),
        sap_gross=Decimal("1639736.26"),
        sap_date=date(2026, 5, 21),
        sap_party="Kanchi Educational Society",
        sap_ref="INV-2113",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("1611944.26"),
        tally_date=date(2026, 7, 4),
        tally_party="Kanchi Edu Society",
        tally_narration="Recd from Kanchi Edu Society against Inv 2113, TDS deducted",
    )
    assert res.match_type == "exact"
    assert res.total == Decimal("1.00")
    assert res.tds_deducted == Decimal("27792.00")


def test_part_narration_never_exact() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders Pvt Ltd",
        sap_ref="INV-2231",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("50000.00"),
        tally_date=date(2026, 7, 5),
        tally_party="Alpha Builders",
        tally_narration="NEFT/INV-2231 PART",
    )
    assert res.match_type != "exact"
    assert res.match_type == "fuzzy"


def test_invalid_direction_rejected() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("1000.00"),
        sap_gross=Decimal("1180.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders",
        sap_ref="INV-1",
        tally_voucher_type="Payment",
        tally_amount=Decimal("1180.00"),
        tally_date=date(2026, 7, 2),
        tally_party="Alpha Builders",
        tally_narration="INV-1",
    )
    assert res.match_type == "rejected"


def test_amount_mismatch_not_confirmed() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Purchase",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Sri Balaji Cements Pvt Ltd",
        sap_ref="SBC/100/26-27",
        tally_voucher_type="Payment",
        tally_amount=Decimal("95000.00"),
        tally_date=date(2026, 7, 2),
        tally_party="Balaji Cements",
        tally_narration="SBC/100/26-27",
    )
    assert res.match_type in {"review", "rejected"}


def test_ambiguous_candidate_routed_to_review() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders",
        sap_ref="INV-500",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("118000.00"),
        tally_date=date(2026, 7, 2),
        tally_party="Alpha Builders",
        tally_narration="INV-500",
        is_ambiguous=True,
    )
    assert res.match_type == "review"


def test_partnership_does_not_trigger_part() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Partnership LLP",
        sap_ref="INV-700",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("118000.00"),
        tally_date=date(2026, 7, 2),
        tally_party="Alpha Partnership",
        tally_narration="Recd from Alpha Partnership against INV-700",
    )
    assert res.match_type == "exact"
    assert res.total == Decimal("1.00")


def test_invalid_sap_doc_type_rejected() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="CreditNote",
        sap_net=Decimal("1000.00"),
        sap_gross=Decimal("1180.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders",
        sap_ref="INV-1",
        tally_voucher_type="Payment",
        tally_amount=Decimal("1180.00"),
        tally_date=date(2026, 7, 2),
        tally_party="Alpha Builders",
        tally_narration="INV-1",
    )
    assert res.match_type == "rejected"


def test_partial_without_sufficient_evidence_rejected() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders Pvt Ltd",
        sap_ref="INV-2231",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("50000.00"),
        tally_date=date(2026, 7, 5),
        tally_party="Unknown Party",
        tally_narration="PART payment",
    )
    assert res.match_type == "rejected"


def test_tds_outside_tolerance_not_confirmed() -> None:
    res = score_sap_tally_candidate(
        sap_doc_type="Sales",
        sap_net=Decimal("100000.00"),
        sap_gross=Decimal("118000.00"),
        sap_date=date(2026, 7, 1),
        sap_party="Alpha Builders",
        sap_ref="INV-800",
        tally_voucher_type="Receipt",
        tally_amount=Decimal("110000.00"),  # 8000 diff != any standard TDS rate
        tally_date=date(2026, 7, 2),
        tally_party="Alpha Builders",
        tally_narration="INV-800 TDS deducted",
    )
    assert res.match_type == "review"
