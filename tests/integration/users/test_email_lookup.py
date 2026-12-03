from datetime import UTC, datetime, timedelta
from uuid import uuid7

import jwt
import pytest
from httpx import AsyncClient

from tests.integration.conftest import Register
from tests.support.tokens import KEY_ID, SIGNING_KEY


@pytest.mark.case(id="USERS-EMAIL-001")
async def test_only_email_service_can_read_address(client: AsyncClient, register: Register) -> None:
    user = await register("recipient@example.com")
    path = f"/internal/v1/users/{user.user_id}/email"

    def token(subject: str = "email", scope: str = "users.email.read") -> dict[str, str]:
        now = datetime.now(UTC)
        encoded = jwt.encode(
            {
                "iss": "auth",
                "aud": "users",
                "sub": subject,
                "iat": now,
                "exp": now + timedelta(minutes=5),
                "jti": str(uuid7()),
                "token_use": "service",
                "scope": scope,
            },
            SIGNING_KEY,
            algorithm="RS256",
            headers={"kid": KEY_ID},
        )
        return {"Authorization": f"Bearer {encoded}"}

    assert (await client.get(path, headers=user.headers)).status_code == 401
    assert (await client.get(path, headers=token("notifications"))).status_code == 403
    assert (await client.get(path, headers=token(scope="users.lookup"))).status_code == 403
    response = await client.get(path, headers=token())
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"email": "recipient@example.com"}
    missing = await client.get(f"/internal/v1/users/{uuid7()}/email", headers=token())
    assert missing.status_code == 404
