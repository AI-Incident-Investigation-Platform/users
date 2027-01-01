import logging
from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID, uuid7

from src.api.exc.users import AvatarNotFoundError, UsernameTakenError, UserNotFoundError
from src.api.users.dto import ProfileChanges
from src.api.users.parser import AvatarImageParser
from src.core.auth.service import AuthService
from src.core.db.avatar_guard import AvatarGuard
from src.core.db.dto.user import UserDTO
from src.core.db.exc import IntegrityViolationError
from src.core.db.models.user import User
from src.core.db.pagination import Page, calc_pages
from src.core.db.uow import UnitOfWork
from src.core.errors import ErrorReport, IntegrationError, InternalError, PersistenceError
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
        guard: AvatarGuard,
    ) -> None:
        self.uow = uow
        self._usernames = usernames
        self._profiles = profiles
        self._auth = auth
        self._s3 = s3
        self._guard = guard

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
        if changes.username is not None and renamed:
            contains = await self._usernames.may_contain(changes.username)
            if contains is None:
                # Изменений ещё нет. Отпускаем строку на время сканирования и
                # заново читаем профиль: параллельный PATCH мог уже сменить имя.
                await self.uow.rollback()
                await self._usernames.rebuild()
                user = await self._own_profile(current_user)
                renamed = changes.username != user.username
            if (
                renamed
                and contains is not False
                and not await self._usernames.is_available(changes.username, user.id)
            ):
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
            raise UsernameTakenError({"user_id": str(current_user.user_id)}) from exc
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
        if not await self.uow.users.exists(current_user.user_id):
            await self._ensure_profile(current_user)
        await self.uow.rollback()
        avatar_id = uuid7()
        async with self._guard.hold(avatar_id):
            self.uow.avatars.reserve(current_user.user_id, avatar_id)
            await self.uow.commit()
            await self._s3.put(
                self._avatar_key(current_user.user_id, avatar_id), data, image_format
            )
            try:
                user = await self._own_profile(current_user)
                previous = user.avatar_id
                user.avatar_id = avatar_id
                user.avatar_content_type = image_format.value
                await self.uow.avatars.publish(avatar_id)
                await self.uow.avatars.retire(current_user.user_id, previous)
                await self.uow.flush()
            except PersistenceError:
                await self.uow.rollback()
                await self._delete_object(current_user.user_id, avatar_id)
                raise
            # После отправки COMMIT потеря ответа не исключает публикацию нового ключа.
            await self.uow.commit()
        log.info(
            "Аватар загружен",
            extra={"event": "users.avatar_set", "user_id": str(user.id), "size": len(data)},
        )
        result = UserDTO.from_orm(user)
        await self._delete_object(user.id, previous)
        return result

    async def delete_avatar(self, current_user: CurrentUser) -> None:
        user = await self._own_profile(current_user)
        previous = user.avatar_id
        if previous is None:
            return
        user.avatar_id = None
        user.avatar_content_type = None
        await self.uow.avatars.retire(current_user.user_id, previous)
        await self.uow.commit()
        log.info("Аватар удалён", extra={"event": "users.avatar_deleted", "user_id": str(user.id)})
        await self._delete_object(user.id, previous)

    async def get_avatar(self, user_id: UUID, version: UUID | None) -> StoredObject:
        avatar_id = await self.uow.users.avatar_id(user_id)
        if avatar_id is None or (version is not None and version != avatar_id):
            raise AvatarNotFoundError({"user_id": str(user_id)})
        key = self._avatar_key(user_id, avatar_id)
        await self.uow.rollback()
        stored = await self._s3.get(key)
        if stored is None:
            raise AvatarNotFoundError({"user_id": str(user_id), "reason": "object_missing"})
        return stored

    async def is_username_available(self, current_user: CurrentUser, username: str) -> bool:
        """Свободен ли юзернейм; своё текущее имя считается свободным."""
        return await self._usernames.is_available(username, current_user.user_id)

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
        """Удаляет объект без ссылки из профиля; при сбое удаление повторит воркер."""
        if avatar_id is None:
            return
        try:
            await self._s3.delete(self._avatar_key(user_id, avatar_id))
            await self.uow.avatars.finish([avatar_id])
            await self.uow.commit()
        except (IntegrationError, PersistenceError) as exc:
            log.warning(
                "Уборка аватара не подтверждена",
                extra={
                    "event": "users.avatar_cleanup_failed",
                    "user_id": str(user_id),
                    "error": ErrorReport.from_exception(exc).to_log(),
                },
            )

    @staticmethod
    def _avatar_key(user_id: UUID, avatar_id: UUID) -> str:
        return f"avatars/{user_id}/{avatar_id}"
