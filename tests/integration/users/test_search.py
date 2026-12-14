import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db.repositories.user import UserRepository
from tests.integration.conftest import Register


@pytest.mark.case(id="USERS-SEARCH-004")
async def test_search_plan_is_local_to_transaction(db: AsyncSession, register: Register) -> None:
    person = await register("rare-prefix@example.com")
    await db.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    async with db.begin_nested() as savepoint:
        repo = UserRepository(db)
        for term in ("z", "zz", "rare-prefix@"):
            items, total = await repo.search(term, 1, 20)
        assert total == 1
        assert items[0].id == person.user_id
        assert await db.scalar(text("SHOW plan_cache_mode")) == "force_custom_plan"
        await savepoint.rollback()
    assert await db.scalar(text("SHOW plan_cache_mode")) == "force_generic_plan"


@pytest.mark.case(id="USERS-SEARCH-001")
async def test_people_are_found_by_username_email_and_name(
    client: AsyncClient, register: Register
) -> None:
    yuri = await register("yuri@example.com")
    oleg = await register("oleg@ai.example")
    await client.patch(
        "/api/v1/users/me",
        json={"username": "oleg-ai", "display_name": "Олег Агентов", "timezone": "UTC"},
        headers=oleg.headers,
    )

    def found(response: object) -> list[str]:
        return [item["username"] for item in response.json()["items"]]  # type: ignore[attr-defined]

    by_username = await client.get("/api/v1/users", params={"q": "Yur"}, headers=oleg.headers)
    by_email = await client.get("/api/v1/users", params={"q": "oleg@ai"}, headers=yuri.headers)
    by_name = await client.get("/api/v1/users", params={"q": "агент"}, headers=yuri.headers)
    wildcard = await client.get("/api/v1/users", params={"q": "%"}, headers=yuri.headers)
    first_page = await client.get(
        "/api/v1/users", params={"q": "o", "per_page": 1}, headers=yuri.headers
    )

    assert found(by_username) == ["yuri"]
    assert by_username.json()["items"][0]["email"] == "yuri@example.com"
    assert found(by_email) == ["oleg-ai"]
    assert found(by_name) == ["oleg-ai"]
    assert found(wildcard) == []
    assert len(first_page.json()["items"]) == 1
    assert [first_page.json()[key] for key in ("page", "per_page")] == [1, 1]
    assert first_page.json()["total"] >= 1
    assert first_page.json()["pages"] >= 1


@pytest.mark.case(id="USERS-SEARCH-003")
async def test_search_pages_and_literal_special_characters(
    client: AsyncClient, register: Register
) -> None:
    people = [await register(f"team-{i}@example.com") for i in range(3)]
    headers = people[0].headers
    await client.patch(
        "/api/v1/users/me", json={"display_name": r"На 100%_готово\тест"}, headers=headers
    )
    ids = sorted(str(user.user_id) for user in people)
    for page in (1, 2, 3):
        response = await client.get(
            "/api/v1/users", params={"q": "TEAM", "page": page, "per_page": 2}, headers=headers
        )
        body = response.json()
        assert body["total"] == 3 and body["pages"] == 2
        assert [item["id"] for item in body["items"]] == ids[(page - 1) * 2 : page * 2]

    for term in ("%", "_", "\\"):
        response = await client.get("/api/v1/users", params={"q": term}, headers=headers)
        assert [item["id"] for item in response.json()["items"]] == [str(people[0].user_id)]


@pytest.mark.case(id="USERS-SEARCH-002")
async def test_profiles_by_id_and_in_batch(client: AsyncClient, register: Register) -> None:
    yuri = await register("yuri@example.com")
    oleg = await register("oleg@example.com")

    one = await client.get(f"/api/v1/users/{oleg.user_id}", headers=yuri.headers)
    batch = await client.get(
        "/api/v1/users/lookup",
        params=[
            ("ids", str(yuri.user_id)),
            ("ids", str(oleg.user_id)),
            ("ids", str(oleg.user_id)),
            ("ids", str(yuri.session_id)),
        ],
        headers=yuri.headers,
    )
    missing = await client.get(f"/api/v1/users/{yuri.session_id}", headers=yuri.headers)
    anonymous = await client.get(f"/api/v1/users/{oleg.user_id}")

    assert one.json()["username"] == "oleg"
    assert sorted(item["username"] for item in batch.json()["items"]) == ["oleg", "yuri"]
    assert one.json() in batch.json()["items"]
    assert missing.status_code == 404
    assert anonymous.status_code == 401
