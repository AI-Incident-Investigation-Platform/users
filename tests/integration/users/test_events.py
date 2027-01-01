import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid7

import aio_pika
import pytest
from aiip_kit.messaging.message import MessageV1
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import cfg
from src.core.db.models import User, inbox
from src.core.rabbitmq.connection import RabbitmqConnection
from src.main import container
from src.worker.auth_events.consumer import AuthEventsConsumer
from src.worker.auth_events.metrics import AUTH_EVENTS
from tests.integration.conftest import AuthEvents, Register, profile_email, wait_for


async def username_of(db: AsyncSession, user_id: object) -> str | None:
    db.expire_all()
    return await db.scalar(select(User.username).where(User.id == user_id))


@pytest.mark.case(id="USERS-EVENT-001")
async def test_registration_creates_profile_once_and_newer_email_wins(
    auth_events: AuthEvents, db: AsyncSession
) -> None:
    user_id = uuid7()
    registered_at = datetime.now(UTC)
    await auth_events.publish(
        "user.registered", user_id, "Yuri.Dev+aiip@example.com", registered_at
    )

    async def created() -> bool:
        return await profile_email(user_id) is not None

    await wait_for(created)
    await auth_events.publish(
        "user.registered", user_id, "yuri.dev+aiip@example.com", registered_at
    )
    await auth_events.publish(
        "user.email_changed", user_id, "new@example.com", registered_at + timedelta(minutes=2)
    )

    async def changed() -> bool:
        return await profile_email(user_id) == "new@example.com"

    await wait_for(changed)
    await auth_events.publish(
        "user.email_changed", user_id, "old@example.com", registered_at + timedelta(minutes=1)
    )
    marker = uuid7()
    await auth_events.publish("user.registered", marker, "marker@example.com")

    async def marker_created() -> bool:
        return await profile_email(marker) is not None

    await wait_for(marker_created)

    assert await username_of(db, user_id) == "yuri-dev"
    assert await profile_email(user_id) == "new@example.com"
    assert len((await db.scalars(select(User.id))).all()) == 2


@pytest.mark.case(id="USERS-EVENT-002")
async def test_taken_username_gets_digits(register: Register, db: AsyncSession) -> None:
    first = await register("yuri@example.com")
    second = await register("yuri@other.example")

    first_name = await username_of(db, first.user_id)
    second_name = await username_of(db, second.user_id)
    assert first_name == "yuri"
    assert second_name is not None and second_name != "yuri"
    assert second_name.startswith("yuri") and second_name[4:].isdigit()


@pytest.mark.case(id="USERS-EVENT-003")
async def test_malformed_event_goes_to_dead_letter(auth_events: AuthEvents) -> None:
    await auth_events.publish("user.registered", uuid7(), "x", body=b"{not json")

    connection = await aio_pika.connect(cfg.rabbitmq.url)
    channel = await connection.channel()
    dead = await channel.declare_queue(f"{cfg.auth_events.queue}.dead", passive=True)

    async def dead_lettered() -> bool:
        message = await dead.get(no_ack=True, fail=False)
        return message is not None and message.body == b"{not json"

    await wait_for(dead_lettered)
    await connection.close()
    assert await (await container.get(Redis)).exists("users:usernames:bloom") in (0, 1)


@pytest.mark.case(id="USERS-EVENT-004")
async def test_version_and_inbox_protect_profile(auth_events: AuthEvents, db: AsyncSession) -> None:
    user_id = uuid7()
    now = datetime.now(UTC)
    newer = MessageV1.event(
        "user.email_changed",
        "auth",
        {"user_id": str(user_id), "email": "new@example.com", "source_version": 2},
        occurred_at=now,
    )
    older = MessageV1.event(
        "user.registered",
        "auth",
        {"user_id": str(user_id), "email": "old@example.com", "source_version": 1},
        occurred_at=now + timedelta(minutes=1),
    )
    conflicting = newer.model_copy(update={"data": {**newer.data, "email": "conflict@example.com"}})
    await auth_events.publish(newer.type, user_id, "unused", body=newer.model_dump_json().encode())

    async def newer_applied() -> bool:
        return await profile_email(user_id) == "new@example.com"

    await wait_for(newer_applied)
    for event in (older, newer, conflicting):
        await auth_events.publish(
            event.type, user_id, "unused", body=event.model_dump_json().encode()
        )

    async with await aio_pika.connect(cfg.rabbitmq.url) as connection:
        channel = await connection.channel()
        dead = await channel.declare_queue(f"{cfg.auth_events.queue}.dead", passive=True)

        async def conflict_rejected() -> bool:
            message = await dead.get(no_ack=True, fail=False)
            return message is not None and message.body == conflicting.model_dump_json().encode()

        await wait_for(conflict_rejected)

    async def both_recorded() -> bool:
        return await db.scalar(select(func.count()).select_from(inbox)) == 2

    await wait_for(both_recorded)
    assert await profile_email(user_id) == "new@example.com"


@pytest.mark.case(id="USERS-EVENT-005")
async def test_bad_attempt_releases_prefetch(db: AsyncSession) -> None:
    consumer = AuthEventsConsumer(container, await container.get(RabbitmqConnection))
    limit = cfg.auth_events.max_attempts
    invalid: list[aio_pika.abc.FieldValue] = [0, -1, limit + 1, "bad", True, None, [], {}, "1.5"]
    attempts = invalid + ["bad"] * cfg.auth_events.prefetch + [1, str(limit)]
    processed: list[bool] = []
    done = asyncio.Event()
    dead_counter = AUTH_EVENTS.labels("unknown", "dead")
    before = list(dead_counter.collect())[0].samples[0].value

    async def consume(message: aio_pika.abc.AbstractIncomingMessage) -> None:
        try:
            await consumer.handle(message)
        except ValueError:
            processed.append(False)
        else:
            processed.append(message.processed)
        if len(processed) == len(attempts) or processed.count(False) == cfg.auth_events.prefetch:
            done.set()

    async with await aio_pika.connect(cfg.rabbitmq.url) as connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=cfg.auth_events.prefetch)
        name = f"test.attempts.{uuid7()}"
        dead = await channel.declare_queue(f"{name}.dead", durable=True)
        queue = await channel.declare_queue(
            name,
            durable=True,
            arguments={"x-dead-letter-exchange": "", "x-dead-letter-routing-key": dead.name},
        )
        for index, attempt in enumerate(attempts):
            event = MessageV1.event(
                "user.registered",
                "auth",
                {"user_id": str(uuid7()), "email": f"case{index}@example.com", "source_version": 1},
            )
            await channel.default_exchange.publish(
                aio_pika.Message(event.model_dump_json().encode(), headers={"x-attempt": attempt}),
                routing_key=queue.name,
            )
        await queue.consume(consume)
        await asyncio.wait_for(done.wait(), timeout=10)
        await channel.close()
    async with await aio_pika.connect(cfg.rabbitmq.url) as reconnected:
        reopened = await reconnected.channel()
        pending = await reopened.declare_queue(queue.name, passive=True)
        rejected = await reopened.declare_queue(dead.name, passive=True)
        assert (
            processed.count(False),
            pending.declaration_result.message_count,
            rejected.declaration_result.message_count,
            await db.scalar(select(func.count()).select_from(inbox)),
            await db.scalar(select(func.count()).select_from(User)),
        ) == (0, 0, len(attempts) - 2, 2, 2)
        assert list(dead_counter.collect())[0].samples[0].value - before == len(attempts) - 2
