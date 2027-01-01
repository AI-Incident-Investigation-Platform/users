from datetime import UTC, datetime
from uuid import uuid7

import pytest
from sqlalchemy import update

from src.core.db.avatar_guard import AvatarGuard
from src.core.db.db import session_maker
from src.core.db.exc import DatabaseUnavailableError
from src.core.db.models import User
from src.core.db.models.avatar import Avatar
from src.core.db.uow import UnitOfWork


@pytest.mark.case(id="API-AVATAR-011")
async def test_pending_cleanup() -> None:
    owner, active, lost = uuid7(), uuid7(), uuid7()
    guard = AvatarGuard()
    past = datetime(2000, 1, 1, tzinfo=UTC)
    try:
        async with session_maker() as writer, session_maker() as worker:
            upload, gc = UnitOfWork(writer), UnitOfWork(worker)
            profile = User(
                id=owner, username="avatar", email="test@example.com", email_synced_at=past
            )
            writer.add(profile)
            async with guard.hold(active):
                upload.avatars.reserve(owner, active)
                upload.avatars.reserve(owner, lost)
                await upload.commit()
                await gc.avatars.discover([(owner, active), (owner, lost)])
                await worker.execute(
                    update(Avatar).where(Avatar.id.in_([active, lost])).values(due=past)
                )
                assert await gc.avatars.claim() == [(owner, lost)]
                await gc.commit()
                with pytest.raises(DatabaseUnavailableError):
                    await upload.avatars.publish(lost)
                await upload.rollback()
                await writer.refresh(profile)
                profile.avatar_id = active
                profile.avatar_content_type = "image/png"
                await upload.avatars.publish(active)
                await upload.commit()
            await gc.avatars.finish([lost])
            await gc.commit()
            # Запись после успешного DELETE снова видна на следующем обходе.
            await gc.avatars.discover([(owner, active), (owner, lost)])
            assert await gc.avatars.claim() == [(owner, lost)]
            await gc.commit()
            await gc.avatars.finish([lost])
            await gc.commit()
            # Старая реплика при выкатке сняла ссылку, не обновив журнал.
            profile.avatar_id = profile.avatar_content_type = None
            await upload.commit()
            await gc.avatars.discover([(owner, active)])
            assert await gc.avatars.claim() == [(owner, active)]
            await gc.commit()
    finally:
        guard.close()
