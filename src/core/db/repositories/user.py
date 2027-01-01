from collections.abc import AsyncIterator, Collection, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import Select, column, select, text

from src.core.db.dto.user import UserDTO
from src.core.db.models.user import User
from src.core.db.repositories.base import BaseRepository

# ProjectSet отдаёт варианты по мере чтения. Отрицательные позиции — случайная
# выборка перед сериями из 100, 10 000 и 1 000 000 числовых суффиксов.
USERNAME_CANDIDATES = """
    SELECT pos, CASE
        WHEN pos < 0 THEN names[cardinality(names) + pos + 1]
        WHEN pos < 100 THEN :base || lpad(pos::text, 2, '0')
        WHEN pos < 10100 THEN :base || lpad((pos - 100)::text, 4, '0')
        ELSE :base || lpad((pos - 10100)::text, 6, '0')
    END AS candidate
    FROM (SELECT generate_series(CAST(:start AS integer), 1010099) AS pos,
                 CAST(:candidates AS text[]) AS names) AS series
"""


class UserRepository(BaseRepository[User]):
    model = User

    async def get_for_update(self, user_id: UUID) -> User | None:
        return await self._session.scalar(select(User).where(User.id == user_id).with_for_update())

    async def exists(self, user_id: UUID) -> bool:
        return await self._session.scalar(select(User.id).where(User.id == user_id)) is not None

    async def insert_available(
        self, user: User, base: str, candidates: Sequence[str]
    ) -> User | None:
        """Последняя попытка: PG пропускает занятые имена, в том числе при гонке.

        После проигрыша за имя продолжаем со следующей позиции в свежем
        снимке READ COMMITTED. Если выиграл другой создатель того же id,
        вызывающий перечитает профиль под блокировкой.
        """
        query = text(f"""
            WITH choice AS (
                SELECT pos, candidate FROM ({USERNAME_CANDIDATES}) AS options
                WHERE NOT EXISTS (SELECT FROM users WHERE id = :id)
                  AND (pos < 0 OR candidate <> ALL(CAST(:candidates AS text[])))
                  AND (SELECT 1 FROM users WHERE username = candidate) IS NULL
                LIMIT 1
            ), inserted AS (
                INSERT INTO users (id, email, email_synced_at, email_source_version,
                                   email_is_versioned, username)
                SELECT :id, :email, :synced_at, :version, :versioned, candidate FROM choice
                ON CONFLICT DO NOTHING RETURNING *
            )
            SELECT inserted.*, choice.pos FROM choice LEFT JOIN inserted ON true
        """)
        statement = select(User, column("pos")).from_statement(query)
        params = {
            "id": user.id,
            "email": user.email,
            "synced_at": user.email_synced_at,
            "version": user.email_source_version,
            "versioned": user.email_is_versioned,
            "base": base,
            "candidates": candidates,
            "start": -len(candidates),
        }
        while True:
            row = (await self._session.execute(statement, params)).one_or_none()
            if row is None:
                return None
            inserted, pos = row
            if inserted is not None:
                return inserted
            params["start"] = pos + 1

    async def insert_with_savepoint(self, user: User) -> None:
        async with self._session.begin_nested():
            self.add(user)
            await self._session.flush()

    @staticmethod
    def _profiles() -> Select[Any]:
        c = User.__table__.c
        return select(
            c.id,
            c.email,
            c.username,
            c.display_name,
            c.timezone,
            c.work_starts_at,
            c.work_ends_at,
            c.work_days,
            c.avatar_id,
            c.onboarded_at,
            c.created_at,
        )

    async def profile(self, user_id: UUID) -> UserDTO | None:
        query = self._profiles().where(User.__table__.c.id == user_id)
        row = (await self._session.execute(query)).one_or_none()
        return UserDTO.from_orm(row) if row is not None else None

    async def avatar_id(self, user_id: UUID) -> UUID | None:
        c = User.__table__.c
        return await self._session.scalar(select(c.avatar_id).where(c.id == user_id))

    async def email(self, user_id: UUID) -> str | None:
        c = User.__table__.c
        return await self._session.scalar(select(c.email).where(c.id == user_id))

    async def list_by_ids(self, user_ids: Collection[UUID]) -> tuple[UserDTO, ...]:
        c = User.__table__.c
        query = self._profiles().where(c.id.in_(user_ids)).order_by(c.id)
        return tuple(UserDTO.from_orm(row) for row in await self._session.execute(query))

    async def username_exists(self, username: str, except_user_id: UUID | None = None) -> bool:
        query = select(User.id).where(User.username == username)
        if except_user_id is not None:
            query = query.where(User.id != except_user_id)
        return await self._session.scalar(query.limit(1)) is not None

    async def taken_usernames(self, candidates: Collection[str]) -> set[str]:
        query = select(User.username).where(User.username.in_(candidates))
        return set(await self._session.scalars(query))

    async def free_username(self, base: str) -> str | None:
        """Ищет пропуск среди допустимых суффиксов, когда вся случайная выборка занята."""
        query = text(f"""
            SELECT candidate
            FROM ({USERNAME_CANDIDATES}) AS names
            WHERE (SELECT 1 FROM users WHERE username = candidate) IS NULL
            LIMIT 1
        """)
        return await self._session.scalar(query, {"base": base, "start": 0, "candidates": []})

    async def search(self, term: str, page: int, per_page: int) -> tuple[tuple[UserDTO, ...], int]:
        """Юзернейм или почта начинаются с `term`, либо имя его содержит; порядок — id."""
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        # После коротких запросов общий план может сканировать всю таблицу даже
        # для редкого префикса. Настройка действует до конца транзакции поиска.
        await self._session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
        # Неполная страница даёт точный total, кроме пустой страницы за последней.
        query = text("""
            WITH matches AS NOT MATERIALIZED (
                SELECT id, email, username, display_name, timezone,
                       work_starts_at, work_ends_at, work_days, avatar_id, onboarded_at, created_at
                FROM users
                WHERE username LIKE :prefix OR email LIKE :prefix OR lower(display_name) LIKE :part
            ), items AS (
                SELECT * FROM matches ORDER BY id LIMIT :size OFFSET :skip
            ), totals AS (
                SELECT CASE
                    WHEN count(*) = :size OR (count(*) = 0 AND :skip > 0)
                    THEN (SELECT count(*) FROM matches)
                    ELSE count(*) + :skip
                END AS total
                FROM items
            )
            SELECT items.*, totals.total
            FROM totals LEFT JOIN items ON true ORDER BY items.id
        """)
        result = await self._session.execute(
            query,
            {
                "prefix": f"{escaped}%",
                "part": f"%{escaped}%",
                "size": per_page,
                "skip": (page - 1) * per_page,
            },
        )
        rows = result.all()
        return tuple(UserDTO.from_orm(row) for row in rows if row.id is not None), rows[0].total

    async def stream_usernames(self, batch_size: int) -> AsyncIterator[Sequence[str]]:
        result = await self._session.stream_scalars(
            select(User.username).execution_options(yield_per=batch_size)
        )
        async for batch in result.partitions():
            yield batch
