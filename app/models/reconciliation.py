from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class ReconciliationGroup(Base):
    __tablename__ = "reconciliation_groups"

    match_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    links: Mapped[list["ReconciliationLink"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class ReconciliationLink(Base):
    __tablename__ = "reconciliation_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("reconciliation_groups.match_id", ondelete="CASCADE"), nullable=False
    )
    left_source: Mapped[str] = mapped_column(String(16), nullable=False)
    left_id: Mapped[str] = mapped_column(String(32), nullable=False)
    right_source: Mapped[str] = mapped_column(String(16), nullable=False)
    right_id: Mapped[str] = mapped_column(String(32), nullable=False)
    match_type: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(3, 2), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    needs_revalidation: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    group: Mapped["ReconciliationGroup"] = relationship(back_populates="links")

    __table_args__ = (
        UniqueConstraint(
            "left_source", "left_id", "right_source", "right_id", name="uq_reconciliation_link_pair"
        ),
        Index("idx_reconciliation_left", "left_source", "left_id"),
        Index("idx_reconciliation_right", "right_source", "right_id"),
        Index("idx_reconciliation_match_type", "match_type"),
    )
