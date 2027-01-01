import asyncio
import time
from functools import cached_property

from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from prometheus_client import Counter, Gauge, Histogram
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UNMATCHED_PATH = "unmatched"
UNOBSERVED_PATHS = frozenset({"/health", "/ready", "/metrics"})

HTTP_REQUESTS = Counter(
    "http_requests_total", "Завершённые HTTP-запросы", ["method", "path", "status"]
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Длительность HTTP-запроса",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
HTTP_REQUESTS_ACTIVE = Gauge("http_requests_active", "HTTP-запросы в обработке", ["method"])
APP_ERRORS = Counter(
    "app_errors_total", "Ошибки, отданные клиенту", ["layer", "code", "status", "untranslated"]
)


class MeasuredFastAPI(FastAPI):
    """Измеряем и отправку 500 внешним ServerErrorMiddleware."""

    @cached_property
    def _measured(self) -> ASGIApp:
        return MetricsMiddleware(super().__call__)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._measured(scope, receive, send)


class MetricsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in UNOBSERVED_PATHS:
            await self.app(scope, receive, send)
            return

        method = scope["method"]
        state = scope.setdefault("state", {})
        status: int | str | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                if count_error := state.pop("count_error", None):
                    count_error()

        start = time.perf_counter()
        HTTP_REQUESTS_ACTIVE.labels(method).inc()
        try:
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            if status is None:
                status = "cancelled"
            raise
        finally:
            state.pop("count_error", None)
            HTTP_REQUESTS_ACTIVE.labels(method).dec()
            path = self._route_path(scope)
            HTTP_REQUEST_DURATION.labels(method, path).observe(time.perf_counter() - start)
            HTTP_REQUESTS.labels(method, path, str(status if status is not None else 500)).inc()

    @staticmethod
    def _route_path(scope: Scope) -> str:
        for route in iter_route_contexts(scope["app"].routes):
            match, _ = route.matches(scope)
            if match != Match.NONE:
                return route.path or UNMATCHED_PATH
        return UNMATCHED_PATH
