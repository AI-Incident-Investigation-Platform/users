from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, func, update
from sqlalchemy.pool import QueuePool

from src.core.config import cfg
from src.core.db.db import engine, session_maker
from src.core.db.exc import DatabaseUnavailableError
from src.core.db.models.avatar import Avatar
from src.core.db.repositories.user import UserRepository
from src.core.db.uow import UnitOfWork
from src.core.s3.dto import StoredObject
from src.core.s3.exc import S3TimeoutError
from src.core.s3.service import S3Service
from src.main import container
from src.worker.avatars import AvatarCleanup
from tests.integration.conftest import Register, SignIn
from tests.support.tokens import ACCOUNTS

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def legacy(url: str) -> str:
    user_id, version = url.rsplit("/", 2)[1:]
    return f"/api/v1/users/{user_id}/avatar?v={version}"


async def upload(
    client: AsyncClient, headers: dict[str, str], data: bytes, content_type: str
) -> Response:
    return await client.put(
        "/api/v1/users/me/avatar",
        content=data,
        headers={**headers, "Content-Type": content_type},
    )


@pytest.mark.case(id="USERS-AVATAR-001")
async def test_avatar_is_uploaded_served_replaced_and_deleted(
    client: AsyncClient, register: Register
) -> None:
    yuri = await register("yuri@example.com")
    oleg = await register("oleg@example.com")
    s3 = await container.get(S3Service)

    first = await upload(client, yuri.headers, PNG, "image/png")
    first_url = first.json()["avatar_url"]
    served = await client.get(legacy(first_url), headers=oleg.headers)
    second = await upload(client, yuri.headers, JPEG, "image/jpeg")
    second_url = second.json()["avatar_url"]
    old_key = f"avatars/{yuri.user_id}/{first_url.rsplit('/', 1)[1]}"
    old_object = await s3.get(old_key)
    assert (await client.get(legacy(first_url), headers=oleg.headers)).status_code == 404
    in_list = await client.get(
        "/api/v1/users/lookup", params={"ids": str(yuri.user_id)}, headers=oleg.headers
    )
    deleted = await client.delete("/api/v1/users/me/avatar", headers=yuri.headers)
    after = await client.get("/api/v1/users/me", headers=yuri.headers)
    gone = await client.get(f"/api/v1/users/{yuri.user_id}/avatar", headers=oleg.headers)

    assert first.status_code == 200
    assert first_url == f"http://s3.localhost/users/{old_key}"
    assert served.status_code == 200
    assert served.content == PNG
    assert served.headers["content-type"] == "image/png"
    assert "immutable" in served.headers["cache-control"]
    assert served.headers["x-content-type-options"] == "nosniff"
    assert second_url != first_url
    assert old_object is None
    assert in_list.json()["items"][0]["avatar_url"] == second_url
    assert deleted.status_code == 204
    assert after.json()["avatar_url"] is None
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "user.avatar_not_found"


@pytest.mark.case(id="USERS-AVATAR-002")
async def test_avatar_must_be_a_small_image_of_declared_type(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await register("yuri@example.com")
    monkeypatch.setattr(cfg.avatars, "max_bytes", 100)

    mismatch = await upload(client, user.headers, PNG, "image/jpeg")
    not_image = await upload(client, user.headers, b"<svg onload=alert(1)>", "image/png")
    too_large = await upload(client, user.headers, PNG + b"\x00" * 100, "image/png")
    me = await client.get("/api/v1/users/me", headers=user.headers)

    assert mismatch.status_code == not_image.status_code == 422
    assert (
        mismatch.json()["error"]["code"]
        == not_image.json()["error"]["code"]
        == ("user.avatar_invalid")
    )
    assert too_large.status_code == 422
    assert too_large.json()["error"]["code"] == "user.avatar_too_large"
    assert too_large.json()["error"]["details"] == {"max_bytes": 100}
    assert me.json()["avatar_url"] is None


@pytest.mark.case(id="USERS-AVATAR-003")
@pytest.mark.parametrize(
    "failure", ["rollback", "put", "commit", "cleanup", "response", "refused", "no_commit"]
)
async def test_upload_failure_and_retry(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    user = await register("avatar@example.com")
    s3 = await container.get(S3Service)
    first = await upload(client, user.headers, PNG, "image/png")
    prefix = f"avatars/{user.user_id}/"
    old = prefix + first.json()["avatar_url"].rsplit("/", 1)[1]
    written: list[str] = []
    put = s3.put
    commit = UnitOfWork.commit

    async def write(key: str, data: bytes, content_type: str) -> None:
        written.append(key)
        if failure == "refused":
            raise S3TimeoutError()
        await put(key, data, content_type)
        if failure == "put":
            raise S3TimeoutError()

    async def uncertain_commit(uow: UnitOfWork) -> None:
        if not written:
            return await commit(uow)
        visible = await client.get(legacy(first.json()["avatar_url"]), headers=user.headers)
        assert visible.content == PNG
        if failure == "commit":
            await commit(uow)
        raise DatabaseUnavailableError()

    async def refuse_delete(key: str) -> None:
        assert key == old
        raise S3TimeoutError()

    def reject_update(_conn: Any, _cursor: Any, statement: str, *args: Any) -> None:
        if statement.startswith("UPDATE users"):
            raise DatabaseUnavailableError()

    with monkeypatch.context() as patch:
        patch.setattr(s3, "put", write)
        if failure == "cleanup":
            patch.setattr(s3, "delete", refuse_delete)
        if failure in {"commit", "no_commit"}:
            patch.setattr(UnitOfWork, "commit", uncertain_commit)
        if failure == "rollback":
            event.listen(engine.sync_engine, "before_cursor_execute", reject_update)
        try:
            result = await upload(client, user.headers, JPEG, "image/jpeg")
        finally:
            if failure == "rollback":
                event.remove(engine.sync_engine, "before_cursor_execute", reject_update)

    (new,) = written
    published = failure in {"commit", "cleanup", "response"}
    expected = {"rollback": 503, "put": 504, "refused": 504, "commit": 503, "no_commit": 503}
    assert result.status_code == expected.get(failure, 200)
    async with session_maker() as session:
        current = await UserRepository(session).avatar_id(user.user_id)
        assert prefix + str(current) == (new if published else old)
    visible = await client.get(f"/api/v1/users/{user.user_id}/avatar", headers=user.headers)
    assert visible.content == (JPEG if published else PNG)
    removed = await s3.get(new) is None
    assert (await s3.get(old) is None) == (failure == "response")
    retry = await upload(client, user.headers, JPEG, "image/jpeg")
    url = retry.json()["avatar_url"]
    assert prefix + url.rsplit("/", 1)[1] not in {old, new}
    assert (await client.get(legacy(url), headers=user.headers)).content == JPEG
    assert (await s3.get(old) is not None) == (failure in {"cleanup", "commit"})
    assert removed == (failure in {"rollback", "refused"})
    assert (await s3.get(new) is not None) == (failure in {"put", "no_commit"})
    async with session_maker() as session:
        await session.execute(
            update(Avatar)
            .where(Avatar.owner_id == user.user_id, Avatar.due.is_not(None))
            .values(due=func.now())
        )
        await AvatarCleanup(UnitOfWork(session), s3).maintain()
    assert await s3.get(old) is None
    assert await s3.get(new) is None
    assert (await client.get(legacy(url), headers=user.headers)).content == JPEG


@pytest.mark.case(id="USERS-AVATAR-004")
async def test_delete_relocks_fresh_profile(
    client: AsyncClient, sign_in: SignIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await sign_in()
    ACCOUNTS[str(user.user_id)] = "early@example.com"
    commit = UnitOfWork.commit
    urls: list[str] = []

    async def after_creation(uow: UnitOfWork) -> None:
        await commit(uow)
        monkeypatch.setattr(UnitOfWork, "commit", commit)
        uploaded = await upload(client, user.headers, PNG, "image/png")
        urls.append(uploaded.json()["avatar_url"])

    monkeypatch.setattr(UnitOfWork, "commit", after_creation)
    deleted = await client.delete("/api/v1/users/me/avatar", headers=user.headers)
    assert deleted.status_code == 204
    (url,) = urls
    assert (await client.get(legacy(url), headers=user.headers)).status_code == 404
    s3 = await container.get(S3Service)
    assert await s3.get(f"avatars/{user.user_id}/{url.rsplit('/', 1)[1]}") is None


@pytest.mark.case(id="USERS-AVATAR-005")
@pytest.mark.parametrize("remove", [False, True])
async def test_upload_during_cleanup(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch, remove: bool
) -> None:
    user = await register("race@example.com")
    s3 = await container.get(S3Service)
    first = await upload(client, user.headers, PNG, "image/png")
    old = f"avatars/{user.user_id}/{first.json()['avatar_url'].rsplit('/', 1)[1]}"
    delete = s3.delete
    path = f"/api/v1/users/{user.user_id}/avatar"
    urls: list[str] = []

    async def before_delete(key: str) -> None:
        assert key == old
        monkeypatch.setattr(s3, "delete", delete)
        visible = await client.get(path, headers=user.headers)
        assert visible.status_code == (404 if remove else 200)
        if not remove:
            assert visible.content == JPEG
        last = await upload(client, user.headers, PNG, "image/png")
        urls.append(last.json()["avatar_url"])
        await delete(key)

    monkeypatch.setattr(s3, "delete", before_delete)
    if remove:
        deleted = await client.delete("/api/v1/users/me/avatar", headers=user.headers)
        assert deleted.status_code == 204
    else:
        middle = await upload(client, user.headers, JPEG, "image/jpeg")
        version = middle.json()["avatar_url"].rsplit("/", 1)[1]
        assert await s3.get(f"avatars/{user.user_id}/{version}") is None
    assert await s3.get(old) is None
    assert (await client.get(path, headers=user.headers)).content == PNG
    me = await client.get("/api/v1/users/me", headers=user.headers)
    assert [me.json()["avatar_url"]] == urls


@pytest.mark.case(id="USERS-AVATAR-006")
@pytest.mark.parametrize("size", [len(PNG), 65536, 1048576])
async def test_avatar_io(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    user = await register("cost@example.com")
    s3 = await container.get(S3Service)
    calls: list[str] = []
    sql: list[str] = []
    locks: list[int] = []

    def count(_conn: Any, _cursor: Any, statement: str, *args: Any) -> None:
        sql.append(statement.split()[0])
        if "FOR UPDATE" in statement:
            locks.append(len(statement.split("FROM")[0].split(",")))

    def observe(method: str) -> None:
        original = getattr(s3, method)

        async def measured(*args: Any) -> Any:
            pool = engine.sync_engine.pool
            assert isinstance(pool, QueuePool) and pool.checkedout() == 0
            calls.append(method)
            return await original(*args)

        monkeypatch.setattr(s3, method, measured)

    for method in ("get", "put", "delete"):
        observe(method)
    data = PNG.ljust(size, b"\x00")
    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        for _ in range(2):
            response = await upload(client, user.headers, data, "image/png")
            assert response.status_code == 200
        visible = await client.get(legacy(response.json()["avatar_url"]), headers=user.headers)
        assert visible.content == data
        assert "private" in visible.headers["cache-control"]
        for _ in range(2):
            deleted = await client.delete("/api/v1/users/me/avatar", headers=user.headers)
            assert deleted.status_code == 204
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert calls == ["put", "put", "delete", "get", "delete"]
    put = ["SELECT", "INSERT", "SELECT", "UPDATE"]
    assert sql == put + ["UPDATE"] + put + ["INSERT", "UPDATE"] + [
        "DELETE",
        "SELECT",
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "SELECT",
    ]
    assert len(locks) == 4, locks


@pytest.mark.case(id="USERS-AVATAR-007")
@pytest.mark.parametrize("remove", [False, True])
async def test_read_during_replacement(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch, remove: bool
) -> None:
    user = await register("read@example.com")
    first = await upload(client, user.headers, PNG, "image/png")
    url = first.json()["avatar_url"]
    s3 = await container.get(S3Service)
    get, put = s3.get, s3.put

    async def after_put(key: str, data: bytes, content_type: str) -> None:
        await put(key, data, content_type)
        if remove:
            deleted = await client.delete("/api/v1/users/me/avatar", headers=user.headers)
            assert deleted.status_code == 204
            assert (await client.get(legacy(url), headers=user.headers)).status_code == 404

    async def before_get(key: str) -> StoredObject | None:
        monkeypatch.setattr(s3, "get", get)
        replaced = await upload(client, user.headers, JPEG, "image/jpeg")
        assert replaced.status_code == 200
        return await get(key)

    monkeypatch.setattr(s3, "get", before_get)
    monkeypatch.setattr(s3, "put", after_put)
    stale = await client.get(legacy(url), headers=user.headers)
    assert stale.status_code == 404
    me = await client.get("/api/v1/users/me", headers=user.headers)
    current = me.json()["avatar_url"]
    assert current != url
    assert (await client.get(legacy(current), headers=user.headers)).content == JPEG
