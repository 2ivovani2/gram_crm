from sqlalchemy import BigInteger, Boolean, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base


class TeamMember(Base):
    __tablename__ = "partners_team_member"
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sso_username: Mapped[str | None] = mapped_column(String(200), unique=True)
    permissions: Mapped[list[str]] = mapped_column(JSONB, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
