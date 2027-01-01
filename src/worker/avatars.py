import asyncio
import logging
from uuid import UUID

from dishka import AsyncContainer

from src.core.db.uow import UnitOfWork
from src.core.errors import IntegrationError, PersistenceError
from src.core.s3.service import S3Service

log = logging.getLogger(__name__)


class AvatarCleanup:
    def __init__(self, uow: UnitOfWork, s3: S3Service) -> None:
        self.uow = uow
        self.s3 = s3

    @staticmethod
    def versions(keys: list[str]) -> list[tuple[UUID, UUID]]:
        result = []
        for key in keys:
            try:
                _, owner, version = key.split("/")
                pair = UUID(owner), UUID(version)
            except ValueError:
                continue
            if key == f"avatars/{pair[0]}/{pair[1]}":
                result.append(pair)
        return result

    async def maintain(self) -> bool:
        batch = await self.uow.avatars.claim()
        after = await self.uow.avatars.scan_cursor()
        await self.uow.commit()
        done = []
        for owner, version in batch:
            try:
                await self.s3.delete(f"avatars/{owner}/{version}")
            except IntegrationError:
                log.warning("Повторим удаление аватара", extra={"event": "avatar.delete_failed"})
            else:
                done.append(version)
        if done:
            await self.uow.avatars.finish(done)
            await self.uow.commit()
        if after is not None:
            keys = await self.s3.list_page("avatars/", after)
            await self.uow.avatars.discover(self.versions(keys))
            await self.uow.avatars.advance(after, keys[-1] if keys else "")
            await self.uow.commit()
        return bool(done)


async def run_avatar_cleanup(container: AsyncContainer) -> None:
    while True:
        try:
            async with container() as scope:
                cleanup = AvatarCleanup(await scope.get(UnitOfWork), await scope.get(S3Service))
                if await cleanup.maintain():
                    continue
        except PersistenceError, IntegrationError:
            log.warning("Уборка аватаров отложена", extra={"event": "avatar.maintenance_failed"})
        await asyncio.sleep(30)
