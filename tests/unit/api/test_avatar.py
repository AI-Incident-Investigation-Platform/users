from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid7

import pytest

from src.api.users.v1.schemas import UserResponse
from src.core.config import cfg


@pytest.mark.case(id="API-AVATAR-001")
def test_avatar_url() -> None:
    owner, version = uuid7(), uuid7()
    response = UserResponse(
        id=owner,
        avatar_id=version,
        created_at=datetime.now(UTC),
        username="user",
        display_name=None,
        email="user@example.com",
        timezone="UTC",
        working_hours=None,
        onboarded_at=None,
    )
    url = urlsplit(response.model_dump()["avatar_url"])
    assert url.netloc == "s3.localhost"
    assert url.path == f"/{cfg.s3.bucket}/avatars/{owner}/{version}"
    assert not url.query
    response.avatar_id = None
    assert response.model_dump()["avatar_url"] is None
