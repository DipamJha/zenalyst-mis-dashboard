from datetime import date, datetime
from decimal import Decimal, InvalidOperation

DATE_FORMATS = ("%d.%m.%Y", "%d-%b-%y", "%d/%m/%Y", "%Y-%m-%d")


def parse_date(val: str) -> date:
    s = (val or "").strip()
    if not s:
        raise ValueError("Empty date value")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {val!r}")


def parse_decimal(val: str | int | float | Decimal | None, allow_empty: bool = False) -> Decimal:
    if val is None:
        if allow_empty:
            return Decimal("0.00")
        raise ValueError("Missing monetary value")
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"))
    s = str(val).strip().replace(",", "")
    if not s:
        if allow_empty:
            return Decimal("0.00")
        raise ValueError("Empty monetary value")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary value: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite monetary value: {val!r}")
    return d.quantize(Decimal("0.01"))
