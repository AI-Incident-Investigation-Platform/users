import logging
import re
import secrets
from uuid import UUID

from src.core.cache.exc import CacheUnavailableError
from src.core.cache.service import CacheService
from src.core.config import cfg
from src.core.db.uow import UnitOfWork
from src.core.errors import ErrorReport, InternalError

log = logging.getLogger(__name__)


class Usernames:
    """Занятость юзернеймов: фильтр Блума в кэше перед уникальным индексом БД.

    После commit добавление в фильтр может опоздать или потеряться при перестроении.
    Пропускать проверку в БД можно только перед записью под уникальным индексом.
    """

    def __init__(self, uow: UnitOfWork, cache: CacheService) -> None:
        self.uow = uow
        self._cache = cache

    async def is_available(self, username: str, user_id: UUID) -> bool:
        return not await self.uow.users.username_exists(username, user_id)

    async def may_contain(self, username: str) -> bool | None:
        """None — фильтра нет. При сбое кэша нужна обычная проверка в БД."""
        try:
            return await self._cache.bloom_check(self._key(), username)
        except CacheUnavailableError as exc:
            self._log_unavailable(exc)
            return True

    def candidates(self, base: str, conflicts: set[str]) -> list[str]:
        candidates = [base]
        for digits in self._digit_counts():
            candidates.append(f"{base}{secrets.randbelow(10**digits):0{digits}d}")
        return [name for name in dict.fromkeys(candidates) if name not in conflicts]

    async def generate(self, base: str, conflicts: set[str]) -> str:
        """Свободный юзернейм из начала почты, при занятом — с цифрами в конце."""
        if not conflicts:
            contains = await self.may_contain(base)
            if contains is False:
                return base
            if contains is None:
                await self.rebuild()
        # После конфликта в фильтре могут отсутствовать и другие занятые имена.
        remaining = self.candidates(base, conflicts)
        taken = await self.uow.users.taken_usernames(remaining)
        for candidate in remaining:
            if candidate not in taken:
                return candidate
        available = await self.uow.users.free_username(base)
        if available is not None:
            return available
        raise InternalError({"reason": "username_space_exhausted"})

    async def remember(self, username: str) -> None:
        """Добавляет занятое имя в фильтр после commit; сбой кэша имя не теряет — правда в БД."""
        try:
            await self._cache.bloom_add_if_exists(self._key(), username)
        except CacheUnavailableError as exc:
            log.warning(
                "Юзернейм не добавлен в фильтр Блума",
                extra={
                    "event": "usernames.filter_add_failed",
                    "error": ErrorReport.from_exception(exc).to_log(),
                },
            )

    async def rebuild(self) -> None:
        try:
            published = await self._cache.bloom_replace(
                self._key(),
                self.uow.users.stream_usernames(batch_size=cfg.usernames.rebuild_batch_size),
                capacity=cfg.usernames.bloom_capacity,
                error_rate=cfg.usernames.bloom_error_rate,
                lock_seconds=cfg.usernames.rebuild_lock_seconds,
            )
        except CacheUnavailableError as exc:
            self._log_unavailable(exc)
            return
        if published:
            log.info(
                "Фильтр Блума юзернеймов пересобран", extra={"event": "usernames.filter_rebuilt"}
            )

    @staticmethod
    def _log_unavailable(exc: CacheUnavailableError) -> None:
        log.warning(
            "Фильтр Блума недоступен, занятость имени проверяет БД",
            extra={
                "event": "usernames.filter_unavailable",
                "error": ErrorReport.from_exception(exc).to_log(),
            },
        )

    @staticmethod
    def _digit_counts() -> list[int]:
        # треть попыток с двумя цифрами, треть с четырьмя, остальные с шестью:
        # «yuri42» приятнее «yuri482139», а длинный хвост почти всегда свободен
        attempts = cfg.usernames.generate_attempts
        return [2 + 2 * (index * 3 // attempts) for index in range(attempts)]

    @staticmethod
    def base_from_email(email: str) -> str:
        local = email.partition("@")[0].partition("+")[0].lower()
        base = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", local)).strip("-")[:24].strip("-")
        return base if len(base) >= 3 else f"user{base}"[:24]

    @staticmethod
    def _key() -> str:
        return f"{cfg.cache.key_prefix}usernames:bloom"
