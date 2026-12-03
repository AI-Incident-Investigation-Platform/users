from contextlib import AbstractAsyncContextManager

from aiip_kit.messaging.message import MessageV1
from aiip_kit.outbox.inbox import InboxGuard
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db.models import inbox
from src.core.db.repositories.user import UserRepository


class UnitOfWork:
    users: UserRepository

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.users = UserRepository(self._session)
        self._inbox = InboxGuard(inbox)

    async def accept_message(self, handler: str, message: MessageV1) -> bool:
        return await self._inbox.accept(self._session, handler, message)

    def savepoint(self) -> AbstractAsyncContextManager[object]:
        return self._session.begin_nested()

    async def ping(self) -> None:
        await self._session.execute(text("SELECT 1"))

    async def flush(self) -> None:
        await self._session.flush()

    async def commit(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()
