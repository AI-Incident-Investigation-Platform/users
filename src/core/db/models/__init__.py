from aiip_kit.outbox.tables import inbox_table

from src.core.db.models.base import Base
from src.core.db.models.user import User

inbox = inbox_table(Base.metadata)

__all__ = ["Base", "User", "inbox"]
