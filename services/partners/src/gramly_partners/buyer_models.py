"""Access to a paid bundle is scoped to its buyer, bot, instance and payment realm."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class BuyerGrant(Base):
    __tablename__ = "partners_buyer_grant"
    __table_args__ = (
        CheckConstraint("buyer_telegram_id > 0 AND publication_version >= 1", name="partners_buyer_grant_check"),
        Index("partners_buyer_grant_lookup", "instance_id", "buyer_telegram_id", "is_test", "id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("partners_payment_order.id", ondelete="RESTRICT"),
                                         unique=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    buyer_telegram_id: Mapped[int] = mapped_column(BigInteger)
    bundle_id: Mapped[int] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"))
    publication_version: Mapped[int] = mapped_column(Integer)
    is_test: Mapped[bool] = mapped_column(Boolean)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
