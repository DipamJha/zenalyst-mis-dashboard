from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Party(Base):
    __tablename__ = "parties"

    party_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sap_party_code: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    canonical_name: Mapped[str] = mapped_column(Text, nullable=False)
    party_type: Mapped[str] = mapped_column(String(16), nullable=False)
    normalized_name: Mapped[str] = mapped_column(Text, nullable=False)

    aliases: Mapped[list["PartyAlias"]] = relationship(
        back_populates="party", cascade="all, delete-orphan"
    )
    sap_invoices: Mapped[list["SapInvoice"]] = relationship(back_populates="party")
    tally_vouchers: Mapped[list["TallyVoucher"]] = relationship(back_populates="party")

    __table_args__ = (Index("idx_parties_normalized_name", "normalized_name"),)


class PartyAlias(Base):
    __tablename__ = "party_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    party_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("parties.party_id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    alias_name: Mapped[str] = mapped_column(Text, nullable=False)

    party: Mapped["Party"] = relationship(back_populates="aliases")

    __table_args__ = (UniqueConstraint("source", "alias_name", name="uq_party_alias_source_name"),)
