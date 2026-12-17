import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from difflib import SequenceMatcher

from app.ingestion.normalizers import normalize_name

TDS_RATES: tuple[Decimal, ...] = (
    Decimal("0"),
    Decimal("0.001"),
    Decimal("0.01"),
    Decimal("0.02"),
    Decimal("0.05"),
    Decimal("0.10"),
)


@dataclass(frozen=True)
class MatchScore:
    total: Decimal
    match_type: str  # exact | fuzzy | review | rejected
    tds_rate: Decimal | None
    tds_deducted: Decimal
    reason: str


def compute_tds_deduction(net_amount: Decimal, rate: Decimal) -> Decimal:
    return (net_amount * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(Decimal("0.01"))


def evaluate_tds_match(
    net_amount: Decimal,
    gross_amount: Decimal,
    cash_amount: Decimal,
    has_tds_evidence: bool,
    tolerance: Decimal = Decimal("2.00"),
) -> tuple[bool, Decimal | None, Decimal]:
    if abs(gross_amount - cash_amount) <= tolerance:
        return True, Decimal("0"), Decimal("0.00")
    if not has_tds_evidence:
        return False, None, Decimal("0.00")
    for rate in TDS_RATES[1:]:
        tds = compute_tds_deduction(net_amount, rate)
        expected_cash = gross_amount - tds
        if abs(expected_cash - cash_amount) <= tolerance:
            return True, rate, tds
    return False, None, Decimal("0.00")


def extract_ref_variants(ref: str | None) -> list[str]:
    s = (ref or "").strip()
    if not s:
        return []
    variants = [s.lower()]
    m = re.match(r"^INV-(\d+)$", s, re.IGNORECASE)
    if m:
        num = m.group(1)
        variants.extend([f"inv {num}", f"inv-{num}", f"inv{num}"])
    return variants


def score_reference(sap_ref: str | None, text: str | None) -> tuple[Decimal, bool]:
    variants = extract_ref_variants(sap_ref)
    haystack = (text or "").lower()
    if not variants or not haystack:
        return Decimal("0.00"), False
    if any(v in haystack for v in variants):
        return Decimal("0.40"), True
    return Decimal("0.00"), False


def score_party(name1: str | None, name2: str | None) -> Decimal:
    n1 = normalize_name(name1)
    n2 = normalize_name(name2)
    if not n1 or not n2:
        return Decimal("0.00")
    if n1 == n2 or n1 in n2 or n2 in n1:
        return Decimal("0.30")
    t1, t2 = set(n1.split()), set(n2.split())
    if t1 and t2:
        overlap = len(t1 & t2) / min(len(t1), len(t2))
        if overlap >= 0.66:
            return Decimal("0.27")
    ratio = Decimal(str(round(SequenceMatcher(None, n1, n2).ratio(), 2)))
    return (ratio * Decimal("0.30")).quantize(Decimal("0.01"))


def score_date_proximity(d1: date, d2: date, min_days: int = -1, max_days: int = 10) -> Decimal:
    diff = (d2 - d1).days
    if diff < min_days or diff > max_days:
        return Decimal("0.00")
    if abs(diff) <= 1:
        return Decimal("0.10")
    if abs(diff) <= 3:
        return Decimal("0.08")
    return Decimal("0.05")


def classify_confidence(
    score: Decimal, is_exact_full: bool, is_ambiguous: bool = False
) -> str:
    if is_ambiguous:
        return "review" if score >= Decimal("0.50") else "rejected"
    if is_exact_full and score >= Decimal("1.00"):
        return "exact"
    if score >= Decimal("0.75"):
        return "fuzzy"
    if score >= Decimal("0.50"):
        return "review"
    return "rejected"


def score_sap_tally_candidate(
    sap_doc_type: str,
    sap_net: Decimal,
    sap_gross: Decimal,
    sap_date: date,
    sap_party: str,
    sap_ref: str | None,
    tally_voucher_type: str,
    tally_amount: Decimal,
    tally_date: date,
    tally_party: str | None,
    tally_narration: str | None,
    is_ambiguous: bool = False,
) -> MatchScore:
    if sap_doc_type not in {"Sales", "Purchase"}:
        return MatchScore(Decimal("0.00"), "rejected", None, Decimal("0.00"), f"Invalid SAP document type: {sap_doc_type!r}")
    expected_vtype = "Receipt" if sap_doc_type == "Sales" else "Payment"
    if tally_voucher_type != expected_vtype:
        return MatchScore(Decimal("0.00"), "rejected", None, Decimal("0.00"), "Direction/type mismatch")

    narr = tally_narration or ""
    is_part = bool(re.search(r"\bpart\b", narr, re.IGNORECASE))
    ref_score, has_ref = score_reference(sap_ref, narr)
    party_sc = score_party(sap_party, tally_party)
    has_tds_evidence = has_ref or party_sc >= Decimal("0.22") or "tds" in narr.lower()

    amt_ok, tds_rate, tds_amt = evaluate_tds_match(
        sap_net, sap_gross, tally_amount, has_tds_evidence=has_tds_evidence
    )
    date_sc = score_date_proximity(sap_date, tally_date, min_days=-2, max_days=120)

    if amt_ok and not is_part:
        amt_sc = Decimal("0.20")
    elif is_part and Decimal("0.00") < tally_amount < sap_gross and (has_ref or party_sc >= Decimal("0.22")):
        amt_sc = Decimal("0.15")
    else:
        amt_sc = Decimal("0.00")

    # Full-payment exact match requires exact ref + full/TDS-adjusted amount + NOT PART
    if has_ref and amt_ok and not is_part and not is_ambiguous:
        reason = f"Reference {sap_ref} in narration"
        if tds_amt > 0 and tds_rate is not None:
            reason += f"; TDS {tds_rate * 100:.1f}% ({tds_amt}) ROUND_HALF_UP"
        return MatchScore(Decimal("1.00"), "exact", tds_rate, tds_amt, reason)

    total = (ref_score + party_sc + amt_sc + date_sc).quantize(Decimal("0.01"))
    if amt_sc == Decimal("0.00"):
        # Never confirm on name similarity alone
        mtype = "review" if (has_ref or total >= Decimal("0.50")) else "rejected"
        return MatchScore(total, mtype, None, Decimal("0.00"), "Amount mismatch or insufficient evidence")

    mtype = classify_confidence(total, is_exact_full=False, is_ambiguous=is_ambiguous)
    reason = "Partial settlement" if is_part else "Party, amount (net of TDS) and date"
    if tds_amt > 0 and tds_rate is not None:
        reason += f"; TDS {tds_rate * 100:.1f}% ({tds_amt}) ROUND_HALF_UP"
    return MatchScore(total, mtype, tds_rate, tds_amt, reason)
