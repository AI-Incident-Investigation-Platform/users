import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg

from src.core.config import cfg
from src.core.db.exc import DatabaseUnavailableError


class AvatarGuard:
    """Одна сессия на процесс, без открытой транзакции и без занятия пула HTTP."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._connection: asyncpg.Connection | None = None

    @staticmethod
    def key(version: UUID) -> int:
        return int.from_bytes(version.bytes[-8:], signed=True)

    @asynccontextmanager
    async def hold(self, version: UUID) -> AsyncIterator[None]:
        async with self._lock:
            db = cfg.database
            try:
                if self._connection is None or self._connection.is_closed():
                    self._connection = await asyncpg.connect(
                        db.async_database_url.replace("postgresql+asyncpg:", "postgresql:"),
                        timeout=db.pool_timeout_seconds,
                        command_timeout=db.statement_timeout_ms / 1000,
                    )
                connection = self._connection
                await connection.execute("SELECT pg_advisory_lock($1::bigint)", self.key(version))
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
                self.close()
                raise DatabaseUnavailableError() from exc
            except asyncio.CancelledError:
                self.close()
                raise
        try:
            yield
        finally:
            try:
                async with self._lock:
                    if not connection.is_closed():
                        await connection.execute(
                            "SELECT pg_advisory_unlock($1::bigint)", self.key(version)
                        )
            except asyncpg.PostgresError, asyncpg.InterfaceError, OSError:
                connection.terminate()
            except asyncio.CancelledError:
                connection.terminate()
                raise

    def close(self) -> None:
        if self._connection is not None:
            self._connection.terminate()
            self._connection = None
