import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from unittest.mock import Mock, patch
from uuid import UUID, uuid7

import pytest
from aiip_kit.messaging.message import MessageV1
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.cache.exc import CacheUnavailableError
from src.core.cache.service import CacheService
from src.core.config import cfg
from src.core.db.db import engine
from src.core.db.models import User
from src.core.db.repositories.user import UserRepository
from src.core.db.uow import UnitOfWork
from src.core.usernames import service as username_service
from src.main import container
from src.worker.auth_events.enums import EventOutcome
from src.worker.auth_events.schemas import parse_user_event
from src.worker.auth_events.service import AuthEventsService
from tests.integration.conftest import Register, SignIn
from tests.support.tokens import ACCOUNTS

BLOOM = "users:usernames:bloom"
URL = "/api/v1/users/username-availability"


@pytest.mark.case(id="USERS-NAME-002")
@pytest.mark.parametrize("order", ["commit_first", "publish_first", "add_failed", "new_owner"])
async def test_rename_during_rebuild(
    client: AsyncClient,
    register: Register,
    sign_in: SignIn,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
) -> None:
    owner = await register("owner@example.com")
    other = await register("other@example.com")
    cache = await container.get(Redis)
    await cache.delete(BLOOM)
    scanned, resume = asyncio.Event(), asyncio.Event()
    stream = UserRepository.stream_usernames

    async def pause(repo: UserRepository, batch_size: int) -> AsyncIterator[Sequence[str]]:
        async for batch in stream(repo, batch_size):
            yield batch
        scanned.set()
        await resume.wait()

    async def fail_add(self: CacheService, key: str, item: str) -> None:
        raise CacheUnavailableError

    monkeypatch.setattr(UserRepository, "stream_usernames", pause)
    params = {"username": "claimed"}
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        probe = tasks.create_task(
            client.patch("/api/v1/users/me", json={"username": "builder"}, headers=other.headers)
        )
        await scanned.wait()
        if order in {"publish_first", "add_failed"}:
            resume.set()
            assert (await probe).status_code == 200
        if order == "add_failed":
            monkeypatch.setattr(CacheService, "bloom_add_if_exists", fail_add)
        if order == "new_owner":
            assert await cache.pexpireat(f"{BLOOM}:lock", 1)
            assert await cache.set(f"{BLOOM}:lock", "successor", nx=True, ex=30)
        saved = await client.patch("/api/v1/users/me", json=params, headers=owner.headers)
        assert saved.status_code == 200
        resume.set()
    assert probe.result().status_code == 200
    if order == "new_owner":
        assert await cache.get(f"{BLOOM}:lock") == b"successor"
        assert not await cache.exists(BLOOM)
    taken = await client.get(URL, params=params, headers=other.headers)
    newcomer = await sign_in()
    ACCOUNTS[str(newcomer.user_id)] = "claimed@example.com"
    profile = await client.get("/api/v1/users/me", headers=newcomer.headers)
    conflict = await client.patch("/api/v1/users/me", json=params, headers=other.headers)
    assert (taken.json()["available"], conflict.status_code, profile.status_code) == (
        False,
        409,
        200,
    )
    assert profile.json()["username"].startswith("claimed")
    assert profile.json()["username"] != "claimed"
    again = await client.get(URL, params=params, headers=other.headers)
    assert again.json()["available"] is False


@pytest.mark.case(id="USERS-NAME-010")
@pytest.mark.parametrize("loss", ["snapshot", "lease"])
async def test_rebuild_stops_after_loss(loss: str) -> None:
    redis = await container.get(Redis)
    cache = await container.get(CacheService)
    lock = f"{BLOOM}:lock"
    building: bytes | str | None = None

    async def batches() -> AsyncIterator[Sequence[str]]:
        nonlocal building
        yield ["first"]
        building = await redis.get(lock)
        assert building is not None
        assert 0 < await redis.ttl(building) <= 600
        assert await redis.pexpireat(building if loss == "snapshot" else lock, 1)
        yield ["second"]
        pytest.fail("После потери снимка или замка сканирование должно остановиться")

    assert not await cache.bloom_replace(BLOOM, batches(), 100_000, 0.001, 30)
    assert not await redis.exists(BLOOM, lock)
    assert building is not None
    ttl = await redis.ttl(building)
    if loss == "snapshot":
        assert ttl == -2
    else:
        assert 0 < ttl <= 600


@pytest.mark.case(id="USERS-NAME-011")
async def test_cancelled_reserve_leaves_only_expiring_filter() -> None:
    redis = await container.get(Redis)
    cache = await container.get(CacheService)
    execute = redis.execute_command
    lock = f"{BLOOM}:lock"
    temporary: list[bytes] = []

    async def cancel_after_reserve(*args: object, **kwargs: object) -> object:
        result = await execute(*args, **kwargs)
        if "BF.RESERVE" in str(args[:2]):
            temporary.append(await execute("GET", lock))
            raise asyncio.CancelledError
        return result

    async def batches() -> AsyncIterator[Sequence[str]]:
        yield ["first"]

    with (
        patch.object(redis, "execute_command", side_effect=cancel_after_reserve),
        pytest.raises(asyncio.CancelledError),
    ):
        await cache.bloom_replace(BLOOM, batches(), 100_000, 0.001, 30)
    assert not await redis.exists(BLOOM, lock)
    assert 0 < await redis.ttl(temporary[0]) <= 600


@pytest.mark.case(id="USERS-NAME-004")
async def test_two_renames(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await register("first@example.com")
    second = await register("second@example.com")
    barrier = asyncio.Barrier(2)
    flush = UnitOfWork.flush

    async def together(uow: UnitOfWork) -> None:
        await barrier.wait()
        await flush(uow)

    monkeypatch.setattr(UnitOfWork, "flush", together)
    async with asyncio.timeout(10):
        responses = await asyncio.gather(
            *(
                client.patch("/api/v1/users/me", json={"username": "shared"}, headers=user.headers)
                for user in (first, second)
            )
        )
    saved, conflict = sorted(responses, key=lambda response: response.status_code)
    assert saved.status_code == 200
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "user.username_taken"


@pytest.mark.case(id="USERS-NAME-003")
@pytest.mark.parametrize("size", [1, 1000, 2001])
async def test_rebuild_batches(
    client: AsyncClient,
    sign_in: SignIn,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    size: int,
) -> None:
    viewer = await sign_in()
    owner = await sign_in()
    await db.execute(
        insert(User),
        [
            {
                "id": owner.user_id if i == 0 else uuid7(),
                "email": "test@example.com",
                "username": f"name{i}",
                "email_synced_at": datetime.now(UTC),
            }
            for i in range(size)
        ],
    )
    await db.commit()
    batches = []
    stream = UserRepository.stream_usernames

    async def count(repo: UserRepository, batch_size: int) -> AsyncIterator[Sequence[str]]:
        async for batch in stream(repo, batch_size):
            batches.append(len(batch))
            yield batch

    monkeypatch.setattr(UserRepository, "stream_usernames", count)
    cache = await container.get(Redis)
    with (
        patch.object(cache, "execute_command", wraps=cache.execute_command) as commands,
        patch.object(cache, "pipeline", wraps=cache.pipeline) as pipelines,
    ):
        for name in ("name0", "free", "name0"):
            response = await client.get(URL, params={"username": name}, headers=viewer.headers)
            assert response.json()["available"] == (name == "free")
        session_key = f"{cfg.auth.session_key_prefix}{viewer.session_id}"
        assert commands.call_count == 3
        assert all(call.args == ("EXISTS", session_key) for call in commands.call_args_list)
        pipelines.assert_not_called()
    assert not batches
    assert not await cache.exists(BLOOM)
    for name in ("renamed", "renamed-again"):
        saved = await client.patch(
            "/api/v1/users/me", json={"username": name}, headers=owner.headers
        )
        assert saved.status_code == 200
    limit = cfg.usernames.rebuild_batch_size
    assert batches == [min(limit, size - start) for start in range(0, size, limit)]
    assert await cache.execute_command("BF.EXISTS", BLOOM, "renamed-again") == 1


@pytest.mark.case(id="USERS-NAME-005")
@pytest.mark.parametrize("source", ["early", "event"])
@pytest.mark.parametrize("occupied", [1, 3, 10, 11])
async def test_stale_filter_candidates(
    client: AsyncClient,
    sign_in: SignIn,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    occupied: int,
) -> None:
    user = await sign_in()
    email = "shared@example.com"
    names = [
        "shared",
        "shared01",
        "shared02",
        "shared03",
        "shared04",
        "shared0005",
        "shared0006",
        "shared0007",
        "shared000008",
        "shared000009",
        "shared000010",
    ]
    await db.execute(
        insert(User),
        [
            {"id": uuid7(), "email": email, "username": name, "email_synced_at": datetime.now(UTC)}
            for name in names[:occupied]
        ],
    )
    await db.commit()
    cache = await container.get(Redis)
    await cache.execute_command("BF.RESERVE", BLOOM, 0.001, 100000)
    monkeypatch.setattr(username_service, "secrets", Mock(randbelow=Mock(side_effect=range(1, 11))))
    selects = []

    def count(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().startswith("SELECT"):
            selects.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        if source == "early":
            ACCOUNTS[str(user.user_id)] = email
            response = await client.get("/api/v1/users/me", headers=user.headers)
            assert response.status_code == 200
            if occupied < len(names):
                assert response.json()["username"] == names[occupied]
        else:
            message = MessageV1.event(
                "user.registered",
                "auth",
                {"user_id": str(user.user_id), "email": email, "source_version": 1},
            )
            async with container() as request:
                service = await request.get(AuthEventsService)
                assert (
                    await service.apply(parse_user_event(message.model_dump_json().encode()))
                    == EventOutcome.APPLIED
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert len(selects) <= (5 if source == "early" else 3) + int(occupied == len(names))
    chosen = await db.scalar(select(User.username).where(User.id == user.user_id))
    if occupied < len(names):
        assert chosen == names[occupied]
    else:
        assert chosen is not None and chosen.startswith("shared") and chosen not in names
        suffix = chosen.removeprefix("shared")
        assert suffix.isdigit() and len(suffix) in (2, 4, 6)


@pytest.mark.case(id="USERS-NAME-006")
async def test_candidate_claimed_before_insert(
    client: AsyncClient, sign_in: SignIn, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await sign_in()
    for user_id, name in ((uuid7(), "shared"), (owner.user_id, "owner")):
        db.add(
            User(
                id=user_id,
                username=name,
                email=f"{name}@example.com",
                email_synced_at=datetime.now(UTC),
            )
        )
    await db.commit()
    user = await sign_in()
    ACCOUNTS[str(user.user_id)] = "shared@other.example"
    cache = await container.get(Redis)
    await cache.execute_command("BF.RESERVE", BLOOM, 0.001, 100000)
    numbers = list(range(1, 11)) * 2
    monkeypatch.setattr(username_service, "secrets", Mock(randbelow=Mock(side_effect=numbers)))
    selected, resume = asyncio.Event(), asyncio.Event()
    save = UserRepository.insert_with_savepoint

    async def pause(repo: UserRepository, profile: User) -> None:
        if profile.username == "shared01":
            selected.set()
            await resume.wait()
        await save(repo, profile)

    monkeypatch.setattr(UserRepository, "insert_with_savepoint", pause)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        read = tasks.create_task(client.get("/api/v1/users/me", headers=user.headers))
        await selected.wait()
        saved = await client.patch(
            "/api/v1/users/me", json={"username": "shared01"}, headers=owner.headers
        )
        assert saved.status_code == 200
        resume.set()
    assert read.result().json()["username"] == "shared02"


@pytest.mark.case(id="USERS-NAME-007")
@pytest.mark.parametrize(
    "source",
    [
        "early",
        "event",
        "already_created",
        "rival_first",
        "late_id",
        "fallback",
        "fallback_get",
        "fallback_event",
        "fallback_id",
    ],
)
async def test_last_insert_competes_with_another_writer(
    client: AsyncClient,
    sign_in: SignIn,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    user = await sign_in()
    ACCOUNTS[str(user.user_id)] = "shared@example.com"
    owners = [await sign_in() for _ in range(4)]
    for i, owner in enumerate(owners):
        db.add(
            User(
                id=owner.user_id,
                username=f"owner{i}",
                email=f"other{i}@example.com",
                email_synced_at=datetime.now(UTC),
            )
        )
    await db.commit()
    cache = await container.get(Redis)
    await cache.execute_command("BF.RESERVE", BLOOM, 0.001, 100000)
    numbers = list(range(1, 11)) * 2
    claims = {f"shared{i:02}": uuid7() for i in range(11) if i != 1}
    if source == "fallback_id":
        claims["existing"] = user.user_id
    if source.startswith("fallback"):
        numbers[10:] = [1] * 10
        for name in ("shared0001", "shared000001"):
            db.add(
                User(
                    id=uuid7(),
                    username=name,
                    email="busy@example.com",
                    email_synced_at=datetime.now(UTC),
                )
            )
        await db.commit()
    monkeypatch.setattr(username_service, "secrets", Mock(randbelow=Mock(side_effect=numbers)))
    save = UserRepository.insert_with_savepoint
    commit = UnitOfWork.commit
    target: UserRepository | None = None
    first_two: list[str] = []
    reserved = asyncio.Event()
    release = asyncio.Event()
    base_url = "/api/v1/users/me"
    waiting: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    rival: asyncio.Task[int] | None = None
    flush = UnitOfWork.flush
    lock = UserRepository.get_for_update
    inserts = 0

    def count_inserts(conn: object, cursor: object, statement: str, *args: object) -> None:
        nonlocal inserts
        if "INSERT INTO users" in statement:
            inserts += 1

    async def create_existing() -> None:
        message = MessageV1.event(
            "user.registered",
            "auth",
            {"user_id": str(user.user_id), "email": "existing@example.com", "source_version": 1},
        )
        async with container() as other:
            handler = await other.get(AuthEventsService)
            assert (
                await handler.apply(parse_user_event(message.model_dump_json().encode()))
                == EventOutcome.APPLIED
            )

    async def after_read(repo: UserRepository, user_id: UUID) -> User | None:
        current = await lock(repo, user_id)
        if repo is target and len(first_two) == 2 and current is None:
            if source == "late_id":
                await create_existing()
            elif source.startswith("fallback_") and not reserved.is_set():
                reserved.set()
                for name, owner_id in claims.items():
                    db.add(
                        User(
                            id=owner_id,
                            username=name,
                            email="busy@example.com",
                            email_synced_at=datetime.now(UTC),
                        )
                    )
                await db.flush()
                pid = await repo._session.scalar(text("SELECT pg_backend_pid()"))
                connection = await repo._session.connection()
                event.listen(connection.sync_connection, "before_cursor_execute", count_inserts)
                tasks.create_task(commit_claims(pid))
        return current

    async def identify(uow: UnitOfWork) -> None:
        if rival is not None and not waiting.done():
            waiting.set_result(await uow.users._session.scalar(text("SELECT pg_backend_pid()")))
        await flush(uow)

    async def blocked(pid: int) -> None:
        while not await db.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
            pass

    async def contender() -> int:
        response = await client.patch(
            base_url, json={"username": "shared02"}, headers=owners[2].headers
        )
        if response.status_code == 409:
            assert response.json()["error"]["code"] == "user.username_taken"
        return response.status_code

    async def hold(uow: UnitOfWork) -> None:
        nonlocal rival
        if uow.users is target and source in {"early", "event"}:
            # Последняя вставка выполнена, но ещё не закоммичена.
            unrelated = await client.patch(
                base_url, json={"username": "independent"}, headers=owners[3].headers
            )
            assert unrelated.status_code == 200
            assert (
                await db.scalar(select(User.username).where(User.id == owners[3].user_id))
                == "independent"
            )
            rival = tasks.create_task(contender())
            await blocked(await waiting)
        elif rival is not None and uow.users is not target and source == "rival_first":
            reserved.set()
            await release.wait()
        await commit(uow)

    async def release_competitor(pid: int) -> None:
        await blocked(pid)
        release.set()

    async def commit_claims(pid: int) -> None:
        while not await db.scalar(
            text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}
        ):
            pass
        await db.commit()

    async def pause(repo: UserRepository, profile: User) -> None:
        nonlocal target, rival
        if profile.id == user.user_id and len(first_two) < 2:
            target = repo
            index = len(first_two)
            first_two.append(profile.username)
            if source == "already_created" and index == 1:
                await create_existing()
            else:
                saved = await client.patch(
                    base_url, json={"username": profile.username}, headers=owners[index].headers
                )
                assert saved.status_code == 200
            if source == "rival_first" and index == 1:
                rival = tasks.create_task(contender())
                await reserved.wait()
                tasks.create_task(
                    release_competitor(await repo._session.scalar(text("SELECT pg_backend_pid()")))
                )
        await save(repo, profile)

    monkeypatch.setattr(UnitOfWork, "flush", identify)
    monkeypatch.setattr(UserRepository, "get_for_update", after_read)
    monkeypatch.setattr(UnitOfWork, "commit", hold)
    monkeypatch.setattr(UserRepository, "insert_with_savepoint", pause)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        if source in {"event", "fallback_event"}:
            message = MessageV1.event(
                "user.registered",
                "auth",
                {"user_id": str(user.user_id), "email": "shared@example.com", "source_version": 1},
            )
            async with container() as request:
                service = await request.get(AuthEventsService)
                result = await service.apply(parse_user_event(message.model_dump_json().encode()))
        else:
            read = await client.get("/api/v1/users/me", headers=user.headers)
    if source in {"event", "fallback_event"}:
        assert result == EventOutcome.APPLIED
    else:
        assert read.status_code == 200
    chosen = await db.scalar(select(User.username).where(User.id == user.user_id))
    assert first_two == ["shared", "shared01"]
    if source.startswith("fallback_"):
        assert chosen == ("existing" if source == "fallback_id" else "shared11")
        assert 1 <= inserts <= 2
        rows = await db.execute(select(User.username, User.id).where(User.username.in_(claims)))
        assert dict(rows.tuples().all()) == claims
        return
    if source == "fallback":
        assert chosen == "shared00"
        return
    if source in {"already_created", "late_id"}:
        assert chosen == "existing"
        return
    assert rival is not None
    if source == "rival_first":
        assert rival.result() == 200
        assert chosen == "shared03"
    else:
        assert rival.result() == 409
        assert chosen == "shared02"


@pytest.mark.case(id="USERS-NAME-008")
async def test_cold_rename_releases_profile_during_rebuild(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await register("original@example.com")
    cache = await container.get(Redis)
    await cache.delete(BLOOM)
    url = "/api/v1/users/me"
    same = await client.patch(url, json={"username": "original"}, headers=user.headers)
    assert same.status_code == 200
    assert not await cache.exists(BLOOM)
    stream = UserRepository.stream_usernames
    scanning, resume = asyncio.Event(), asyncio.Event()

    async def pause(repo: UserRepository, batch_size: int) -> AsyncIterator[Sequence[str]]:
        async for batch in stream(repo, batch_size):
            scanning.set()
            await resume.wait()
            yield batch

    monkeypatch.setattr(UserRepository, "stream_usernames", pause)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        rename = tasks.create_task(
            client.patch(url, json={"username": "renamed"}, headers=user.headers)
        )
        await scanning.wait()
        edit = await client.patch(url, json={"display_name": "Updated"}, headers=user.headers)
        resume.set()
    assert edit.status_code == 200
    assert rename.result().status_code == 200
    assert rename.result().json()["display_name"] == "Updated"
    assert rename.result().json()["username"] == "renamed"
    assert rename.result().json()["onboarded_at"] == same.json()["onboarded_at"]


@pytest.mark.case(id="USERS-NAME-009")
async def test_missing_profile_created_even_if_rename_conflicts(
    client: AsyncClient, register: Register, sign_in: SignIn, db: AsyncSession
) -> None:
    await register("occupied@example.com")
    user = await sign_in()
    ACCOUNTS[str(user.user_id)] = "initial@example.com"
    await (await container.get(Redis)).delete(BLOOM)
    response = await client.patch(
        "/api/v1/users/me", json={"username": "occupied"}, headers=user.headers
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "user.username_taken"
    profile = await db.get_one(User, user.user_id)
    assert profile.username == "initial"
    assert profile.onboarded_at is None
