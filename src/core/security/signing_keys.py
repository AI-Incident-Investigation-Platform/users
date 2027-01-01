import asyncio
import time

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from src.core.auth.exc import AuthBadResponseError, AuthUnavailableError
from src.core.auth.service import AuthService
from src.core.config import cfg


class SigningKeys:
    """Ключи подписи из JWKS auth в памяти процесса.

    Неизвестный `kid` (auth сменил ключ) перечитывает JWKS, но не чаще
    `jwks_refresh_interval_seconds`: поток токенов с выдуманным `kid` не
    превращается в поток запросов к auth.
    """

    def __init__(self, auth: AuthService) -> None:
        self._auth = auth
        self._keys: dict[str, RSAPublicKey] = {}
        self._refreshed_at: float | None = None
        self._refresh_error: type[AuthUnavailableError | AuthBadResponseError] | None = None
        self._refreshing = asyncio.Lock()

    async def get(self, kid: str) -> RSAPublicKey | None:
        if (key := self._keys.get(kid)) is not None:
            return key
        async with self._refreshing:
            if (key := self._keys.get(kid)) is not None:
                return key
            if self._refresh_allowed():
                self._refreshed_at = time.monotonic()
                # Отмена запроса тоже оставляет нас без подтверждённого ответа JWKS.
                self._refresh_error = AuthUnavailableError
                try:
                    self._keys = await self._auth.fetch_signing_keys()
                except AuthBadResponseError:
                    self._refresh_error = AuthBadResponseError
                    raise
                self._refresh_error = None
            elif self._refresh_error is not None:
                raise self._refresh_error({"reason": "jwks_refresh_failed"})
            return self._keys.get(kid)

    def _refresh_allowed(self) -> bool:
        return (
            self._refreshed_at is None
            or time.monotonic() - self._refreshed_at >= cfg.auth.jwks_refresh_interval_seconds
        )
