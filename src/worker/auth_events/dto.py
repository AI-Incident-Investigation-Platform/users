from dataclasses import dataclass
from uuid import UUID

from aiip_kit.messaging.message import MessageV1

from src.worker.auth_events.enums import UserEventType


@dataclass(frozen=True)
class UserEvent:
    message: MessageV1
    type: UserEventType
    user_id: UUID
    email: str
    source_version: int | None
