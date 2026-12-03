from src.core.errors import ForbiddenError, UnauthenticatedError


class NotAuthenticatedError(UnauthenticatedError):
    code = "security.not_authenticated"
    message = "Требуется вход в систему"


class ServiceScopeDeniedError(ForbiddenError):
    code = "security.service_scope_denied"
    message = "Служебный токен не разрешает эту операцию"


class OriginForbiddenError(ForbiddenError):
    code = "security.origin_forbidden"
    message = "Запрос с этого адреса не принимается"
