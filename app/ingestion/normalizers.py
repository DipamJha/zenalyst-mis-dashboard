import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from typing import Any


def normalize_name(name: str | None) -> str:
    s = (name or "").lower()
    s = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|corp|co|company|and|&)\b", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_reference(ref: str | None) -> str:
    return re.sub(r"\s+", " ", (ref or "").strip()).upper()


def extract_month(d: date) -> str:
    return d.strftime("%Y-%m")


def normalize_tally_direction(debit: Decimal, credit: Decimal) -> tuple[str, Decimal]:
    if debit > 0 and credit == 0:
        return "in", debit
    if credit > 0 and debit == 0:
        return "out", credit
    raise ValueError(f"Tally voucher must have either debit or credit > 0 (got debit={debit}, credit={credit})")


def normalize_bank_direction(debit: Decimal, credit: Decimal) -> tuple[str, Decimal]:
    if credit > 0 and debit == 0:
        return "in", credit
    if debit > 0 and credit == 0:
        return "out", debit
    raise ValueError(f"Bank transaction must have either debit or credit > 0 (got debit={debit}, credit={credit})")


def compute_row_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
