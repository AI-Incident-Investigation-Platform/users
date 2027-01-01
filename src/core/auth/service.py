import json
import re
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm
from jwt.exceptions import InvalidKeyError

from src.core.auth.client import AuthClient
from src.core.auth.dto import Account
from src.core.auth.exc import AuthBadResponseError


class AuthService:
    def __init__(self, client: AuthClient) -> None:
        self._client = client

    async def fetch_signing_keys(self) -> dict[str, RSAPublicKey]:
        """Публичные ключи подписи access-токенов из JWKS сервиса auth по `kid`."""
        try:
            entries = json.loads(await self._client.get_jwks())["keys"]
            if not isinstance(entries, list):
                raise ValueError("keys must be an array")
            keys: dict[str, RSAPublicKey] = {}
            for jwk in entries:
                if not isinstance(jwk, dict):
                    raise ValueError("JWK must be an object")
                if jwk.get("alg") != "RS256" or jwk.get("use", "sig") != "sig":
                    continue
                key = RSAAlgorithm.from_jwk(jwk)
                if isinstance(key, RSAPublicKey):
                    kid = jwk["kid"]
                    if not isinstance(kid, str) or not kid:
                        raise ValueError("kid must be a non-empty string")
                    keys[kid] = key
        except (ValueError, KeyError, TypeError, InvalidKeyError) as exc:
            raise AuthBadResponseError({"reason": "malformed_jwks"}) from exc
        return keys

    async def get_account(self, access_token: str) -> Account:
        """Id и почта пользователя из auth."""
        try:
            data = json.loads(await self._client.get_me(access_token))
            user_id, email = data["id"], data["email"]
            if not isinstance(user_id, str) or not isinstance(email, str):
                raise ValueError("Invalid account fields")
            email = email.lower()
            if (
                len(email) > 254
                or not email.isprintable()
                or not re.fullmatch(r"[^@\s]+@[^@\s]+", email)
            ):
                raise ValueError("Invalid account email")
            return Account(user_id=UUID(user_id), email=email)
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthBadResponseError({"reason": "malformed_me"}) from exc
