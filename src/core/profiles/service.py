import logging
from datetime import datetime
from uuid import UUID

from src.core.config import cfg
from src.core.db.exc import IntegrityViolationError
from src.core.db.models.user import User
from src.core.db.uow import UnitOfWork
from src.core.errors import InternalError
from src.core.profiles.enums import ProfileSync
from src.core.usernames.service import Usernames

log = logging.getLogger(__name__)


class Profiles:
    """Профиль по сведениям auth: «у пользователя такая почта на такой момент».

    Профиля нет — он создаётся с юзернеймом из почты; есть — почта меняется, только
    если сведения новее записанных. Так событие, его повтор, обгон и чтение
    `auth/me` при отсутствии профиля сходятся к одному состоянию.
    """

    def __init__(self, uow: UnitOfWork, usernames: Usernames) -> None:
        self.uow = uow
        self._usernames = usernames

    async def ensure(self, user_id: UUID, email: str, as_of: datetime) -> tuple[User, ProfileSync]:
        """Создаёт профиль по auth/me, если событие ещё не успело его создать."""
        return await self._sync(user_id, email, as_of, source_version=None, create_only=True)

    async def sync(
        self, user_id: UUID, email: str, as_of: datetime, source_version: int | None
    ) -> tuple[User, ProfileSync]:
        return await self._sync(user_id, email, as_of, source_version, create_only=False)

    async def committed(self, user: User, outcome: ProfileSync) -> None:
        if outcome == ProfileSync.CREATED:
            await self._usernames.remember(user.username)
            log.info(
                "Профиль пользователя создан",
                extra={"event": "users.profile_created", "user_id": str(user.id)},
            )
        elif outcome == ProfileSync.UPDATED:
            log.info(
                "Почта в профиле обновлена",
                extra={"event": "users.email_synced", "user_id": str(user.id)},
            )

    async def _sync(
        self,
        user_id: UUID,
        email: str,
        as_of: datetime,
        source_version: int | None,
        *,
        create_only: bool,
    ) -> tuple[User, ProfileSync]:
        conflicts: set[str] = set()
        for attempt in range(cfg.auth_events.conflict_retries):
            user = await self.uow.users.get_for_update(user_id)
            if user is not None:
                break
            base = self._usernames.base_from_email(email)
            profile = User(
                id=user_id,
                email=email,
                email_synced_at=as_of,
                email_source_version=source_version,
                email_is_versioned=source_version is not None,
            )
            if conflicts and attempt == cfg.auth_events.conflict_retries - 1:
                inserted = await self.uow.users.insert_available(
                    profile,
                    base,
                    self._usernames.candidates(base, conflicts),
                )
                if inserted is not None:
                    return inserted, ProfileSync.CREATED
                user = await self.uow.users.get_for_update(user_id)
                break
            username = await self._usernames.generate(base, conflicts)
            profile.username = username
            try:
                await self.uow.users.insert_with_savepoint(profile)
            except IntegrityViolationError as exc:
                if exc.constraint == "uq_users_username":
                    conflicts.add(username)
                elif exc.constraint != "pk_users":
                    raise
                continue
            return profile, ProfileSync.CREATED
        if user is None:
            raise InternalError({"user_id": str(user_id), "reason": "conflict_retries"})
        if create_only:
            return user, ProfileSync.STALE
        return user, self._sync_email(user, email, as_of, source_version)

    @staticmethod
    def _sync_email(
        user: User, email: str, as_of: datetime, source_version: int | None
    ) -> ProfileSync:
        if source_version is not None:
            if (
                user.email_source_version is not None
                and source_version <= user.email_source_version
            ):
                return ProfileSync.STALE
            user.email_source_version = source_version
        # Время нужно только для старых сообщений и на границе двух форматов.
        if (
            source_version is None or not user.email_is_versioned
        ) and as_of <= user.email_synced_at:
            return ProfileSync.STALE
        user.email = email
        user.email_synced_at = max(user.email_synced_at, as_of)
        user.email_is_versioned = source_version is not None
        return ProfileSync.UPDATED
