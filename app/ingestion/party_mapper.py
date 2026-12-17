from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.normalizers import normalize_name
from app.models.party import Party, PartyAlias


def resolve_or_create_sap_party(
    db: Session, sap_party_code: str, canonical_name: str, doc_type: str
) -> Party:
    party = db.scalar(select(Party).where(Party.sap_party_code == sap_party_code))
    party_type = "Customer" if doc_type == "Sales" else "Vendor"
    norm = normalize_name(canonical_name)

    if party is None:
        party = Party(
            sap_party_code=sap_party_code,
            canonical_name=canonical_name,
            party_type=party_type,
            normalized_name=norm,
        )
        db.add(party)
        db.flush()
    return party


def resolve_tally_party_id(db: Session, party_ledger: str | None) -> int | None:
    """Resolve Tally party_ledger via exact alias or unique normalized_name.

    Never guesses on ambiguous matches; returns None if unresolved or ambiguous.
    """
    if not party_ledger:
        return None
    alias = db.scalar(
        select(PartyAlias).where(
            PartyAlias.source == "tally",
            PartyAlias.alias_name == party_ledger,
        )
    )
    if alias is not None:
        return alias.party_id

    norm = normalize_name(party_ledger)
    if not norm:
        return None
    matches = list(db.scalars(select(Party).where(Party.normalized_name == norm)).all())
    if len(matches) == 1:
        return matches[0].party_id
    return None
