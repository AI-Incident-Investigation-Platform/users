from uuid import UUID

from aiip_kit import errors as kit
from aiip_kit.service_auth.verifier import ServiceTokenVerifier

from src.api.exc.users import UserNotFoundError
from src.core.db.uow import UnitOfWork
from src.core.security.exc import NotAuthenticatedError, ServiceScopeDeniedError


class UserEmailService:
    def __init__(self, verifier: ServiceTokenVerifier, uow: UnitOfWork) -> None:
        self._verifier = verifier
        self._uow = uow

    async def get(self, authorization: str | None, user_id: UUID) -> str:
        scope = "users.email.read"
        try:
            identity = await self._verifier.verify(authorization, scope)
        except kit.NotAuthenticatedError as exc:
            raise NotAuthenticatedError({"reason": "service_token"}) from exc
        except kit.PermissionDeniedError as exc:
            raise ServiceScopeDeniedError({"scope": scope}) from exc
        if identity.service != "email":
            raise ServiceScopeDeniedError({"scope": scope})

        user = await self._uow.users.get_by_id(user_id)
        if user is None:
            raise UserNotFoundError
        return user.email
