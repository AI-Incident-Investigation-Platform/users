import logging
from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID, uuid7

from src.api.exc.users import AvatarNotFoundError, UsernameTakenError, UserNotFoundError
from src.api.users.dto import ProfileChanges
from src.api.users.parser import AvatarImageParser
from src.core.auth.service import AuthService
from src.core.db.dto.user import UserDTO
from src.core.db.exc import IntegrityViolationError
from src.core.db.models.user import User
from src.core.db.pagination import Page, calc_pages
from src.core.db.uow import UnitOfWork
from src.core.errors import ErrorReport, IntegrationError, InternalError
from src.core.profiles.enums import ProfileSync
from src.core.profiles.service import Profiles
from src.core.s3.dto import StoredObject
from src.core.s3.service import S3Service
from src.core.security.dto import CurrentUser
from src.core.usernames.service import Usernames

log = logging.getLogger(__name__)


class UserService:
    """Профиль, аватар и поиск людей.

    Профиль обычно создаёт событие регистрации из auth. Если человек пришёл
    раньше события, свой профиль создаётся сразу по почте из `auth/me` — тем же
    путём, что событие, поэтому `GET /me` после регистрации не отвечает 404.
    Первое сохранение профиля человеком завершает онбординг (`onboarded_at`).
    """

    def __init__(
        self,
        uow: UnitOfWork,
        usernames: Usernames,
        profiles: Profiles,
        auth: AuthService,
        s3: S3Service,
    ) -> None:
        self.uow = uow
        self._usernames = usernames
        self._profiles = profiles
        self._auth = auth
        self._s3 = s3

    async def get_me(self, current_user: CurrentUser) -> UserDTO:
        profile = await self.uow.users.profile(current_user.user_id)
        if profile is not None:
            return profile
        return UserDTO.from_orm(await self._ensure_profile(current_user))

    async def get_user(self, user_id: UUID) -> UserDTO:
        user = await self.uow.users.profile(user_id)
        if user is None:
            raise UserNotFoundError({"user_id": str(user_id)})
        return user

    async def update_profile(self, current_user: CurrentUser, changes: ProfileChanges) -> UserDTO:
        user = await self._own_profile(current_user)
        renamed = changes.username is not None and changes.username != user.username
        if renamed and await self._usernames.is_taken(changes.username or "", user.id):
            raise UsernameTakenError({"user_id": str(user.id)})
        if changes.username is not None:
            user.username = changes.username
        if changes.timezone is not None:
            user.timezone = changes.timezone
        if "display_name" in changes.provided:
            user.display_name = changes.display_name
        if "working_hours" in changes.provided:
            hours = changes.working_hours
            user.work_starts_at = hours.starts_at if hours else None
            user.work_ends_at = hours.ends_at if hours else None
            user.work_days = list(hours.days) if hours else None
        onboarded = user.onboarded_at is None
        if onboarded:
            user.onboarded_at = datetime.now(UTC)
        try:
            await self.uow.flush()
        except IntegrityViolationError as exc:
            if exc.constraint != "uq_users_username":
                raise
            raise UsernameTakenError({"user_id": str(user.id)}) from exc
        await self.uow.commit()
        if renamed:
            await self._usernames.remember(user.username)
        log.info(
            "Профиль сохранён",
            extra={
                "event": "users.profile_updated",
                "user_id": str(user.id),
                "renamed": renamed,
                "onboarded": onboarded,
            },
        )
        return UserDTO.from_orm(user)

    async def set_avatar(
        self, current_user: CurrentUser, data: bytes, content_type: str | None
    ) -> UserDTO:
        """Кладёт новый аватар под новым ключом, потом переключает профиль и удаляет старый.

        Новый ключ на каждую загрузку: адрес аватара меняется, и кэш браузера не
        показывает старую картинку.
        """
        image_format = AvatarImageParser.parse(data, content_type)
        user = await self._own_profile(current_user)
        await self.uow.rollback()
        avatar_id = uuid7()
        await self._s3.put(self._avatar_key(current_user.user_id, avatar_id), data, image_format)
        user = await self._own_profile(current_user)
        previous = user.avatar_id
        user.avatar_id = avatar_id
        user.avatar_content_type = image_format.value
        await self.uow.commit()
        log.info(
            "Аватар загружен",
            extra={"event": "users.avatar_set", "user_id": str(user.id), "size": len(data)},
        )
        await self._delete_object(user.id, previous)
        return UserDTO.from_orm(user)

    async def delete_avatar(self, current_user: CurrentUser) -> None:
        user = await self._own_profile(current_user)
        previous = user.avatar_id
        if previous is None:
            return
        user.avatar_id = None
        user.avatar_content_type = None
        await self.uow.commit()
        log.info("Аватар удалён", extra={"event": "users.avatar_deleted", "user_id": str(user.id)})
        await self._delete_object(user.id, previous)

    async def get_avatar(self, user_id: UUID) -> StoredObject:
        avatar_id = await self.uow.users.avatar_id(user_id)
        if avatar_id is None:
            raise AvatarNotFoundError({"user_id": str(user_id)})
        key = self._avatar_key(user_id, avatar_id)
        await self.uow.rollback()
        stored = await self._s3.get(key)
        if stored is None:
            raise AvatarNotFoundError({"user_id": str(user_id), "reason": "object_missing"})
        return stored

    async def is_username_available(self, current_user: CurrentUser, username: str) -> bool:
        """Свободен ли юзернейм; своё текущее имя считается свободным."""
        return not await self._usernames.is_taken(username, current_user.user_id)

    async def search(self, text: str, page: int, per_page: int) -> Page[UserDTO]:
        items, total = await self.uow.users.search(text.lower(), page, per_page)
        return Page(items, page, per_page, total, calc_pages(total, per_page))

    async def lookup(self, user_ids: Collection[UUID]) -> tuple[UserDTO, ...]:
        """Профили по списку id; неизвестные id пропускаются."""
        return await self.uow.users.list_by_ids(user_ids)

    async def _own_profile(self, current_user: CurrentUser) -> User:
        """Свой профиль под блокировкой; ещё нет — создаётся по почте из auth."""
        user = await self.uow.users.get_for_update(current_user.user_id)
        if user is not None:
            return user
        return await self._ensure_profile(current_user)

    async def _ensure_profile(self, current_user: CurrentUser) -> User:
        await self.uow.rollback()
        as_of = datetime.now(UTC)
        account = await self._auth.get_account(current_user.access_token)
        if account.user_id != current_user.user_id:
            raise InternalError(
                {"user_id": str(current_user.user_id), "reason": "auth_me_mismatch"}
            )
        user, synced = await self._profiles.ensure(account.user_id, account.email, as_of)
        if synced == ProfileSync.CREATED:
            await self.uow.commit()
            await self._profiles.committed(user, synced)
            log.info(
                "Профиль создан по запросу раньше события регистрации",
                extra={"event": "users.profile_created_on_demand", "user_id": str(user.id)},
            )
            locked = await self.uow.users.get_for_update(current_user.user_id)
            if locked is None:
                raise InternalError(
                    {"user_id": str(current_user.user_id), "reason": "profile_missing"}
                )
            return locked
        return user

    async def _delete_object(self, user_id: UUID, avatar_id: UUID | None) -> None:
        """Удаляет прежний объект аватара; сбой оставляет мусор в бакете, но не ломает запрос."""
        if avatar_id is None:
            return
        try:
            await self._s3.delete(self._avatar_key(user_id, avatar_id))
        except IntegrationError as exc:
            log.warning(
                "Прежний аватар не удалён из хранилища",
                extra={
                    "event": "users.avatar_cleanup_failed",
                    "user_id": str(user_id),
                    "error": ErrorReport.from_exception(exc).to_log(),
                },
            )

    @staticmethod
    def _avatar_key(user_id: UUID, avatar_id: UUID) -> str:
        return f"avatars/{user_id}/{avatar_id}"
