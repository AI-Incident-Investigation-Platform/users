import asyncio
import json
from types import SimpleNamespace
from uuid import uuid7

import httpx
import pytest
from fastapi import FastAPI

from src.api.exc.handler import ApiErrorHandler
from src.core.auth.client import AuthClient
from src.core.auth.exc import AuthBadResponseError
from src.core.auth.service import AuthService
from src.core.config import cfg
from src.core.security import signing_keys
from src.core.security.authenticator import SessionAuthenticator
from src.core.security.live_sessions import LiveSessions
from src.core.security.signing_keys import SigningKeys
from tests.support.tokens import issue_access_token, jwks_document
from tests.unit.security.test_authenticator import FakeCache


@pytest.mark.case(id="SEC-JWKS-003")
@pytest.mark.parametrize(
    ("mode", "status"),
    [("down", 503), ("bad", 502), ("shape", 502), ("cancel", 503), ("empty", 401)],
)
async def test_jwks_recovery(monkeypatch: pytest.MonkeyPatch, mode: str, status: int) -> None:
    now = 0
    monkeypatch.setattr(signing_keys, "time", SimpleNamespace(monotonic=lambda: now))
    started, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            if mode == "down":
                raise httpx.ConnectError("offline")
            if mode == "bad":
                return httpx.Response(200, json={})
            if mode == "shape":
                return httpx.Response(200, json={"keys": {}})
            return httpx.Response(200, json={"keys": []})
        if calls == 3:
            raise httpx.ReadTimeout("offline")
        if calls == 4:
            return httpx.Response(200, json={"keys": []})
        return httpx.Response(200, content=jwks_document())

    uid, sid = uuid7(), uuid7()
    token = issue_access_token(uid, sid)
    other = issue_access_token(uid, sid, kid="other")
    cache = FakeCache({f"{cfg.auth.session_key_prefix}{sid}"})
    app = FastAPI()
    ApiErrorHandler.register(app)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as http:
        keys = SigningKeys(AuthService(AuthClient(http)))
        auth = SessionAuthenticator(keys, LiveSessions(cache))

        @app.get("/{name}")
        async def protected(name: str) -> None:
            if name == "waiter":
                waiting.set()
            await auth.authenticate(None, other if name == "other" else token)

        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://test") as api,
            asyncio.timeout(5),
        ):
            first = asyncio.create_task(api.get("/first"))
            await started.wait()
            waiter = asyncio.create_task(api.get("/waiter"))
            await waiting.wait()
            if mode == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            release.set()
            if mode != "cancel":
                assert (await first).status_code == status
            repeat = await api.get("/other")
            assert calls == 1
            assert ((await waiter).status_code, repeat.status_code) == (status, status)

            now += cfg.auth.jwks_refresh_interval_seconds
            recovered = await asyncio.gather(api.get("/first"), api.get("/waiter"))
            assert [r.status_code for r in recovered] == [200, 200]
            assert calls == 2
            assert (await api.get("/other")).status_code == 401
            now += cfg.auth.jwks_refresh_interval_seconds
            assert (await api.get("/other")).status_code == 503
            assert (await api.get("/first")).status_code == 200
            assert (await api.get("/other")).status_code == 503
            assert calls == 3
            now += cfg.auth.jwks_refresh_interval_seconds
            assert (await api.get("/other")).status_code == 401
            assert (await api.get("/first")).status_code == 401
            assert calls == 4


@pytest.mark.case(id="SEC-JWKS-004")
@pytest.mark.parametrize(
    "fields",
    [{"kid": 7}, {"kid": None}, {"kid": ""}, {}],
    ids=["number", "null", "empty", "missing"],
)
async def test_jwks_invalid_kid_preserves_keys(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, object]
) -> None:
    now = 0
    monkeypatch.setattr(signing_keys, "time", SimpleNamespace(monotonic=lambda: now))
    public = json.loads(jwks_document())["keys"][0]
    old = public.pop("kid")
    rotated = {**public, "kid": "new"}
    calls = 0

    async def fetch(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, content=jwks_document())
        if calls == 2:
            return httpx.Response(200, json={"keys": [rotated, {**public, **fields}]})
        return httpx.Response(200, json={"keys": [rotated]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as http:
        keys = SigningKeys(AuthService(AuthClient(http)))
        previous = await keys.get(old)
        assert previous is not None
        now += cfg.auth.jwks_refresh_interval_seconds
        for _ in range(2):
            with pytest.raises(AuthBadResponseError):
                await keys.get("new")
            assert await keys.get(old) is previous
        assert calls == 2
        now += cfg.auth.jwks_refresh_interval_seconds
        assert await keys.get("new") is not None
        assert await keys.get(old) is None
        assert calls == 3
