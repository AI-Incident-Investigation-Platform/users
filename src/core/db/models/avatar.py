from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Mapped, mapped_column

from src.core.db.models.base import Base


class AvatarState(StrEnum):
    PENDING = "pending"
    READY = "ready"
    DELETING = "deleting"


class AvatarScan(Base):
    # Строка создаётся при включении сверки после смены всех писателей.
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    after: Mapped[str]
    due: Mapped[datetime]


class Avatar(Base):
    # Без FK: уборка должна пережить удаление владельца.
    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID]
    state: Mapped[AvatarState]
    due: Mapped[datetime | None] = mapped_column(index=True)
