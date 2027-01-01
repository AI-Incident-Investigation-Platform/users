from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from sqlalchemy import BigInteger, case, column, delete, func, select, tuple_, update, values
from sqlalchemy.dialects.postgresql import insert

from src.core.db.avatar_guard import AvatarGuard
from src.core.db.exc import DatabaseUnavailableError
from src.core.db.models.avatar import Avatar, AvatarScan, AvatarState
from src.core.db.models.user import User
from src.core.db.repositories.base import BaseRepository


class AvatarRepository(BaseRepository[Avatar]):
    model = Avatar

    def reserve(self, owner: UUID, version: UUID) -> None:
        self.add(
            Avatar(
                id=version,
                owner_id=owner,
                state=AvatarState.PENDING,
                due=func.now() + timedelta(minutes=1),
            )
        )

    async def publish(self, version: UUID) -> None:
        changed = await self._session.scalar(
            update(Avatar)
            .where(Avatar.id == version, Avatar.state == AvatarState.PENDING)
            .values(state=AvatarState.READY, due=None)
            .returning(Avatar.id)
        )
        if changed is None:
            raise DatabaseUnavailableError({"reason": "avatar_reservation_lost"})

    async def retire(self, owner: UUID, version: UUID | None) -> None:
        if version is None:
            return
        # Старые версии могли появиться до журнала.
        fields = {"state": AvatarState.DELETING, "due": func.now() + timedelta(minutes=1)}
        await self._session.execute(
            insert(Avatar)
            .values(id=version, owner_id=owner, **fields)
            .on_conflict_do_update(index_elements=[Avatar.id], set_=fields)
        )

    async def scan_cursor(self) -> str | None:
        return await self._session.scalar(
            update(AvatarScan)
            .where(AvatarScan.id == 1, AvatarScan.due <= func.now())
            .values(due=func.now() + timedelta(minutes=2))
            .returning(AvatarScan.after)
        )

    async def advance(self, after: str, last: str) -> None:
        delay = timedelta(minutes=1) if last else timedelta(hours=1)
        await self._session.execute(
            update(AvatarScan)
            .where(AvatarScan.id == 1, AvatarScan.after == after)
            .values(after=last, due=func.now() + delay)
        )

    async def discover(self, keys: list[tuple[UUID, UUID]]) -> None:
        if not keys:
            return
        live = set(
            (
                await self._session.execute(
                    select(User.id, User.avatar_id).where(tuple_(User.id, User.avatar_id).in_(keys))
                )
            ).tuples()
        )
        rows = [
            {"id": v, "owner_id": o, "state": AvatarState.DELETING, "due": func.now()}
            for o, v in keys
            if (o, v) not in live
        ]
        if rows:
            # PUT начинается после регистрации. Никогда не перезаписываем pending.
            await self._session.execute(insert(Avatar).values(rows).on_conflict_do_nothing())
            # Прежний писатель мог снять ready без журнала. Проверяем ссылку
            # в том же снимке, что и ready: за время LIST могла пройти публикация.
            linked = (
                select(User.id)
                .where(User.id == Avatar.owner_id, User.avatar_id == Avatar.id)
                .exists()
            )
            await self._session.execute(
                update(Avatar)
                .where(
                    Avatar.id.in_([v for o, v in keys if (o, v) not in live]),
                    Avatar.state == AvatarState.READY,
                    ~linked,
                )
                .values(state=AvatarState.DELETING, due=func.now())
            )

    async def claim(self) -> Sequence[tuple[UUID, UUID]]:
        batch = (
            await self._session.scalars(
                select(Avatar)
                .execution_options(populate_existing=True)
                .where(Avatar.due <= func.now(), Avatar.state != AvatarState.READY)
                .order_by(Avatar.due)
                .limit(32)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not batch:
            return []
        pending = [(AvatarGuard.key(row.id),) for row in batch if row.state == AvatarState.PENDING]
        active: set[int] = set()
        if pending:
            locks = values(column("key", BigInteger), name="locks").data(pending)
            active.update(
                await self._session.scalars(
                    select(locks.c.key).where(~func.pg_try_advisory_xact_lock(locks.c.key))
                )
            )
        protected = [
            row.id
            for row in batch
            if row.state == AvatarState.PENDING and AvatarGuard.key(row.id) in active
        ]
        result = await self._session.execute(
            update(Avatar)
            .where(Avatar.id.in_([row.id for row in batch]))
            .values(
                due=func.now() + timedelta(minutes=1),
                state=case(
                    (Avatar.id.in_(protected), AvatarState.PENDING.value),
                    else_=AvatarState.DELETING.value,
                ),
            )
            .returning(Avatar.owner_id, Avatar.id, Avatar.state)
            .execution_options(synchronize_session=False)
        )
        return [(o, v) for o, v, state in result if state == AvatarState.DELETING]

    async def finish(self, versions: list[UUID]) -> None:
        await self._session.execute(
            delete(Avatar).where(Avatar.id.in_(versions), Avatar.state == AvatarState.DELETING)
        )
