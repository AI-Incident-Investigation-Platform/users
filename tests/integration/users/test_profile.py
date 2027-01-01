import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from aiip_kit.messaging.message import MessageV1
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.auth.client import AuthClient
from src.core.db.models import User
from src.core.db.repositories.user import UserRepository
from src.main import container
from src.worker.auth_events.enums import EventOutcome
from src.worker.auth_events.schemas import parse_user_event
from src.worker.auth_events.service import AuthEventsService
from tests.integration.conftest import (
    AuthEvents,
    Register,
    SignIn,
    profile_email,
    wait_for,
)
from tests.support.tokens import ACCOUNTS

PROFILE = {
    "username": "Yuri",
    "display_name": "Юрий",
    "timezone": "Europe/Moscow",
    "working_hours": {"starts_at": "10:00", "ends_at": "19:00", "days": [5, 1, 2, 3, 4]},
}


@pytest.mark.case(id="USERS-PROFILE-006")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", 17),
        ("email", None),
        ("email", "bad"),
        ("email", "a" * 250 + "@x.org"),
        ("email", "p\ud800@example.com"),
    ],
)
async def test_invalid_account_does_not_create_profile(
    client: AsyncClient,
    sign_in: SignIn,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    user = await sign_in()
    uid = str(user.user_id)
    ACCOUNTS[uid] = "person@example.com"
    payload: dict[str, object] = {"id": uid, "email": ACCOUNTS[uid]}
    payload[field] = value

    async def malformed(access_token: str) -> bytes:
        return json.dumps(payload).encode()

    with monkeypatch.context() as patch:
        patch.setattr(await container.get(AuthClient), "get_me", malformed)
        failed = await client.get("/api/v1/users/me", headers=user.headers)
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "auth.bad_response"
    assert await db.scalar(select(User.id)) is None

    recovered = await client.get("/api/v1/users/me", headers=user.headers)
    assert recovered.status_code == 200
    assert recovered.json()["email"] == ACCOUNTS[uid]
    assert (await db.scalars(select(User.email))).one() == ACCOUNTS[uid]


@pytest.mark.case(id="USERS-PROFILE-001")
async def test_first_save_completes_onboarding_and_patch_is_partial(
    client: AsyncClient, register: Register
) -> None:
    user = await register("someone@example.com")

    before = await client.get("/api/v1/users/me", headers=user.headers)
    saved = await client.patch("/api/v1/users/me", json=PROFILE, headers=user.headers)
    renamed = await client.patch(
        "/api/v1/users/me", json={"username": "yuri-dev"}, headers=user.headers
    )
    cleared = await client.patch(
        "/api/v1/users/me",
        json={"display_name": None, "working_hours": None},
        headers=user.headers,
    )
    null_username = await client.patch(
        "/api/v1/users/me", json={"username": None}, headers=user.headers
    )

    assert before.json()["username"] == "someone"
    assert before.json()["onboarded_at"] is None
    assert before.json()["timezone"] == "UTC"
    body = saved.json()
    assert saved.status_code == 200
    assert body["username"] == "yuri"
    assert body["display_name"] == "Юрий"
    assert body["email"] == "someone@example.com"
    assert body["working_hours"] == {
        "starts_at": "10:00:00",
        "ends_at": "19:00:00",
        "days": [1, 2, 3, 4, 5],
    }
    assert body["onboarded_at"] is not None
    assert body["avatar_url"] is None
    assert renamed.json()["username"] == "yuri-dev"
    assert renamed.json()["display_name"] == "Юрий"
    assert renamed.json()["timezone"] == "Europe/Moscow"
    assert renamed.json()["working_hours"] == body["working_hours"]
    assert cleared.json()["working_hours"] is None
    assert cleared.json()["display_name"] is None
    assert cleared.json()["username"] == "yuri-dev"
    assert cleared.json()["onboarded_at"] == body["onboarded_at"]
    assert null_username.status_code == 422


@pytest.mark.case(id="USERS-PROFILE-004")
async def test_me_reads_committed_profile_during_edit(
    client: AsyncClient, register: Register, db: AsyncSession
) -> None:
    user = await register("editor@example.com")
    saved = await client.patch("/api/v1/users/me", json=PROFILE, headers=user.headers)
    assert saved.status_code == 200
    async with db.begin():
        profile = await db.get_one(User, user.user_id, with_for_update=True)
        profile.display_name = "Изменено"
        await db.flush()
        during = await client.get("/api/v1/users/me", headers=user.headers)
        assert during.status_code == 200
        assert during.json() == saved.json()
    after = await client.get("/api/v1/users/me", headers=user.headers)
    assert after.json()["display_name"] == "Изменено"


@pytest.mark.case(id="USERS-PROFILE-003")
async def test_own_profile_exists_before_registration_event(
    client: AsyncClient, sign_in: SignIn, auth_events: AuthEvents, db: AsyncSession
) -> None:
    early = await sign_in()
    ACCOUNTS[str(early.user_id)] = "early@example.com"

    me = await client.get("/api/v1/users/me", headers=early.headers)
    await auth_events.publish("user.registered", early.user_id, "early@example.com")
    marker = await sign_in()
    await auth_events.publish("user.registered", marker.user_id, "marker@example.com")

    async def marker_created() -> bool:
        return await profile_email(marker.user_id) is not None

    await wait_for(marker_created)
    again = await client.get("/api/v1/users/me", headers=early.headers)

    assert me.status_code == 200
    assert me.json()["username"] == "early"
    assert me.json()["email"] == "early@example.com"
    assert again.json() == me.json()
    assert await db.scalar(select(func.count()).select_from(User)) == 2


@pytest.mark.case(id="USERS-PROFILE-002")
async def test_profile_is_validated(client: AsyncClient, register: Register) -> None:
    user = await register("someone@example.com")
    url = "/api/v1/users/me"

    bad = [
        {**PROFILE, "username": "-yuri"},
        {**PROFILE, "username": "yu"},
        {**PROFILE, "timezone": "Mars/Olympus"},
        {**PROFILE, "working_hours": {"starts_at": "10:00", "ends_at": "10:00", "days": [1]}},
        {**PROFILE, "working_hours": {"starts_at": "10:00", "ends_at": "19:00", "days": [8]}},
        {**PROFILE, "working_hours": {"starts_at": "10:00", "ends_at": "19:00", "days": [1, 1]}},
    ]
    responses = [await client.patch(url, json=body, headers=user.headers) for body in bad]
    night = await client.patch(
        url,
        json={**PROFILE, "working_hours": {"starts_at": "22:00", "ends_at": "06:00", "days": [6]}},
        headers=user.headers,
    )

    assert [response.status_code for response in responses] == [422] * len(bad)
    assert {response.json()["error"]["code"] for response in responses} == {"request.invalid"}
    assert night.status_code == 200


@pytest.mark.case(id="USERS-NAME-001")
async def test_username_is_unique_and_availability_is_exact(
    client: AsyncClient, register: Register
) -> None:
    yuri = await register("yuri@example.com")
    oleg = await register("oleg@example.com")
    cache = await container.get(Redis)
    url = "/api/v1/users/username-availability"

    taken = await client.get(url, params={"username": "Yuri"}, headers=oleg.headers)
    own = await client.get(url, params={"username": "yuri"}, headers=yuri.headers)
    free = await client.get(url, params={"username": "daniil"}, headers=oleg.headers)
    conflict = await client.patch(
        "/api/v1/users/me", json={**PROFILE, "username": "yuri"}, headers=oleg.headers
    )
    renamed = await client.patch(
        "/api/v1/users/me", json={**PROFILE, "username": "rasul"}, headers=oleg.headers
    )
    await cache.delete("users:usernames:bloom")
    after_loss = await client.get(url, params={"username": "rasul"}, headers=yuri.headers)

    assert taken.json() == {"username": "yuri", "available": False}
    assert own.json()["available"] is True
    assert free.json()["available"] is True
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "user.username_taken"
    assert renamed.status_code == 200
    assert after_loss.json()["available"] is False
    assert not await cache.exists("users:usernames:bloom")


@pytest.mark.case(id="USERS-PROFILE-005")
@pytest.mark.parametrize("event_first", [False, True])
async def test_profile_creation_race(
    client: AsyncClient,
    sign_in: SignIn,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    event_first: bool,
) -> None:
    user = await sign_in()
    ACCOUNTS[str(user.user_id)] = "old@example.com"
    message = MessageV1.event(
        "user.email_changed",
        "auth",
        {"user_id": str(user.user_id), "email": "new@example.com", "source_version": 2},
        occurred_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    event = parse_user_event(message.model_dump_json().encode())
    get = UserRepository.get_for_update
    missed = [asyncio.Event(), asyncio.Event()]
    resume = [asyncio.Event(), asyncio.Event()]

    async def pause(repo: UserRepository, user_id: UUID) -> User | None:
        row = await get(repo, user_id)
        if row is None and not missed[1].is_set():
            index = int(missed[0].is_set())
            missed[index].set()
            await resume[index].wait()
        return row

    monkeypatch.setattr(UserRepository, "get_for_update", pause)
    async with container() as request, asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        service = await request.get(AuthEventsService)
        read = tasks.create_task(client.get("/api/v1/users/me", headers=user.headers))
        await missed[0].wait()
        apply = tasks.create_task(service.apply(event))
        await missed[1].wait()
        resume[int(event_first)].set()
        if event_first:
            await apply
        else:
            await read
        resume[int(not event_first)].set()
    assert read.result().status_code == 200
    assert apply.result() == EventOutcome.APPLIED
    assert (await db.scalars(select(User.email))).all() == ["new@example.com"]
    async with container() as retry:
        assert await (await retry.get(AuthEventsService)).apply(event) == EventOutcome.DUPLICATE
