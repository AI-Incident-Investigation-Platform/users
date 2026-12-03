import json
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from aiip_kit.messaging.message import MessageV1
from pydantic import AwareDatetime, BaseModel, Field

from src.worker.auth_events.dto import UserEvent
from src.worker.auth_events.enums import UserEventType

type Email = Annotated[str, Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")]


class UserEventMessage(BaseModel):
    event_id: Annotated[str, Field(min_length=1, max_length=64)]
    type: UserEventType
    occurred_at: AwareDatetime
    user_id: UUID
    email: Email

    def to_event(self) -> UserEvent:
        try:
            message_id = UUID(self.event_id)
        except ValueError:
            message_id = uuid5(NAMESPACE_URL, f"aiip:auth:legacy:{self.event_id}")
        message = MessageV1.event(
            self.type,
            "auth",
            {"user_id": str(self.user_id), "email": self.email, "legacy_event_id": self.event_id},
            message_id=message_id,
            occurred_at=self.occurred_at,
        )
        return UserEvent(message, self.type, self.user_id, self.email.lower(), None)


class VersionedUserData(BaseModel):
    user_id: UUID
    email: Email
    source_version: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class VersionedUserEvent(MessageV1):
    schema_version: Literal[1]
    message_id: UUID
    kind: Literal["event"]
    producer: Literal["auth"]
    occurred_at: AwareDatetime

    def to_event(self) -> UserEvent:
        data = VersionedUserData.model_validate(self.data)
        if self.aggregate_id is not None and self.aggregate_id != data.user_id:
            raise ValueError("aggregate_id does not match user_id")
        if self.aggregate_version is not None and self.aggregate_version != data.source_version:
            raise ValueError("aggregate_version does not match source_version")
        return UserEvent(
            self, UserEventType(self.type), data.user_id, data.email.lower(), data.source_version
        )


def parse_user_event(body: bytes) -> UserEvent:
    payload = json.loads(body)
    if isinstance(payload, dict) and "schema_version" in payload:
        return VersionedUserEvent.model_validate(payload).to_event()
    return UserEventMessage.model_validate(payload).to_event()
