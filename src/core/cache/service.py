from collections.abc import AsyncIterable, Collection, Sequence
from uuid import uuid4

from redis.exceptions import RedisError

from src.core.cache.client import CacheClient
from src.core.cache.exc import CacheUnavailableError


class CacheService:
    def __init__(self, client: CacheClient) -> None:
        self._client = client

    async def set_flags(self, keys: Collection[str], ttl_seconds: int) -> None:
        if not keys:
            return
        try:
            async with self._client.connection().pipeline(transaction=False) as pipeline:
                for key in keys:
                    pipeline.set(key, 1, ex=ttl_seconds)
                await pipeline.execute()
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def delete(self, keys: Collection[str]) -> None:
        if not keys:
            return
        try:
            await self._client.connection().delete(*keys)
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def exists(self, key: str) -> bool:
        try:
            return bool(await self._client.connection().exists(key))
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def set_value(self, key: str, value: str, ttl_seconds: int) -> None:
        try:
            await self._client.connection().set(key, value, ex=ttl_seconds)
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def replace_value(self, key: str, value: str) -> bool:
        """Перезаписывает значение существующего ключа, не трогая срок жизни; нет ключа — False."""
        try:
            return bool(await self._client.connection().set(key, value, xx=True, keepttl=True))
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def get_value(self, key: str) -> str | None:
        try:
            value = await self._client.connection().get(key)
        except RedisError as exc:
            raise CacheUnavailableError from exc
        return value.decode() if isinstance(value, bytes) else value

    async def delete_one(self, key: str) -> bool:
        """Удаляет ключ; True только у того из параллельных вызовов, который его удалил."""
        try:
            return bool(await self._client.connection().delete(key))
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def increment(self, key: str, ttl_seconds: int) -> tuple[int, int]:
        """Атомарно увеличивает счётчик; срок жизни ставится при создании.

        Returns:
            Новое значение и сколько секунд осталось жить счётчику.
        """
        try:
            async with self._client.connection().pipeline(transaction=True) as pipeline:
                pipeline.incr(key)
                pipeline.expire(key, ttl_seconds, nx=True)
                pipeline.ttl(key)
                count, _, ttl = await pipeline.execute()
        except RedisError as exc:
            raise CacheUnavailableError from exc
        return int(count), int(ttl)

    async def bloom_check(self, key: str, item: str) -> bool | None:
        """Может ли элемент быть в фильтре Блума; None — фильтра нет.

        Отрицание относится только к опубликованному снимку.
        """
        try:
            async with self._client.connection().pipeline(transaction=False) as pipeline:
                pipeline.exists(key)
                pipeline.execute_command("BF.EXISTS", key, item)
                exists, contains = await pipeline.execute()
        except RedisError as exc:
            raise CacheUnavailableError from exc
        return bool(contains) if exists else None

    async def bloom_add_if_exists(self, key: str, item: str) -> None:
        """Добавляет элемент в существующий фильтр.

        BF.ADD на отсутствующий ключ создал бы пустой фильтр, и тот отвечал бы «нет»
        про всё, что в нём должно быть; отсутствующий фильтр пересобирается целиком.
        """
        try:
            await self._client.connection().eval(
                "if redis.call('EXISTS', KEYS[1]) == 1 then"
                " return redis.call('BF.ADD', KEYS[1], ARGV[1]) end return -1",
                1,
                key,
                item,
            )
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def bloom_replace(
        self,
        key: str,
        batches: AsyncIterable[Sequence[str]],
        capacity: int,
        error_rate: float,
        lock_seconds: int,
    ) -> bool:
        """Публикует снимок, только пока сборщик владеет замком."""
        lock = f"{key}:lock"
        building = f"{key}:building:{uuid4().hex}"
        connection = self._client.connection()
        try:
            if not await connection.set(lock, building, nx=True, ex=lock_seconds):
                return False
            try:
                # Отмена между созданием и EXPIRE оставила бы бесхозный фильтр.
                await connection.eval(
                    "redis.call('BF.RESERVE', KEYS[1], ARGV[1], ARGV[2]) "
                    "return redis.call('EXPIRE', KEYS[1], 600)",
                    1,
                    building,
                    error_rate,
                    capacity,
                )
                async for batch in batches:
                    # BF.MADD воссоздаёт вытесненный ключ без TTL и без прежних имён.
                    # Ограничиваем число аргументов unpack независимо от размера пакета БД.
                    for start in range(0, len(batch), 1000):
                        if not await connection.eval(
                            "if redis.call('GET', KEYS[1]) ~= KEYS[2] "
                            "or redis.call('EXISTS', KEYS[2]) == 0 then return 0 end "
                            "redis.call('BF.MADD', KEYS[2], unpack(ARGV)) return 1",
                            2,
                            lock,
                            building,
                            *batch[start : start + 1000],
                        ):
                            return False
                return bool(
                    await connection.eval(
                        "if redis.call('GET', KEYS[1]) ~= KEYS[2] then return 0 end "
                        "redis.call('RENAME', KEYS[2], KEYS[3]) "
                        "redis.call('PERSIST', KEYS[3]) return 1",
                        3,
                        lock,
                        building,
                        key,
                    )
                )
            finally:
                await connection.eval(
                    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
                    "return redis.call('DEL', KEYS[1]) end return 0",
                    1,
                    lock,
                    building,
                )
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def ping(self) -> None:
        try:
            if not await self._client.connection().ping():
                raise CacheUnavailableError
        except RedisError as exc:
            raise CacheUnavailableError from exc
