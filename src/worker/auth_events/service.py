from src.core.db.uow import UnitOfWork
from src.core.profiles.enums import ProfileSync
from src.core.profiles.service import Profiles
from src.worker.auth_events.dto import UserEvent
from src.worker.auth_events.enums import EventOutcome


class AuthEventsService:
    """Фиксирует полученное событие и копию почты в одной транзакции."""

    def __init__(self, profiles: Profiles, uow: UnitOfWork) -> None:
        self._profiles = profiles
        self._uow = uow

    async def apply(self, event: UserEvent) -> EventOutcome:
        if not await self._uow.accept_message("auth.user-email", event.message):
            return EventOutcome.DUPLICATE
        user, synced = await self._profiles.sync(
            event.user_id, event.email, event.message.occurred_at, event.source_version
        )
        await self._uow.commit()
        await self._profiles.committed(user, synced)
        return EventOutcome.STALE if synced == ProfileSync.STALE else EventOutcome.APPLIED
