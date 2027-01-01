from unittest.mock import AsyncMock, Mock
from uuid import uuid7

import pytest

from src.core.db.uow import UnitOfWork
from src.core.s3.exc import S3TimeoutError
from src.core.s3.service import S3Service
from src.worker.avatars import AvatarCleanup


@pytest.mark.case(id="API-AVATAR-010")
@pytest.mark.parametrize("count", [1, 16, 32])
async def test_cleanup(count: int) -> None:
    owner = uuid7()
    batch = [(owner, uuid7()) for _ in range(count)]
    keys = [f"avatars/{o}/{v}" for o, v in batch]
    uow = Mock(spec=UnitOfWork)
    uow.avatars = AsyncMock()
    uow.avatars.claim.return_value = batch
    uow.avatars.scan_cursor.return_value = ""
    s3 = AsyncMock(spec=S3Service)
    s3.list_page.return_value = ["other", "wrong/" + keys[0], *keys]
    events = Mock()
    events.attach_mock(uow, "db")
    events.attach_mock(s3, "s3")
    s3.delete.side_effect = [S3TimeoutError(), *([None] * (count - 1))]
    cleanup = AvatarCleanup(uow, s3)
    await cleanup.maintain()
    assert s3.delete.await_count == count
    assert [call[0] for call in events.mock_calls[:4]] == [
        "db.avatars.claim",
        "db.avatars.scan_cursor",
        "db.commit",
        "s3.delete",
    ]
    if count == 1:
        uow.avatars.finish.assert_not_awaited()
    else:
        uow.avatars.finish.assert_awaited_once_with([v for _, v in batch[1:]])
    uow.avatars.discover.assert_awaited_once_with(batch)
    uow.avatars.advance.assert_awaited_once_with("", keys[-1])
    uow.avatars.claim.return_value = batch[:1]
    uow.avatars.scan_cursor.return_value = None
    s3.delete.side_effect = None
    await cleanup.maintain()
    uow.avatars.finish.assert_awaited_with([batch[0][1]])
    s3.list_page.assert_awaited_once()
