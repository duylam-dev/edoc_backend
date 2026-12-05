import json
import threading
import time
from typing import Any

import redis

from app.core.config import get_settings


class RedisService:
    """Wrapper around redis-py for JWT session/blacklist, rate limiting, and caching."""

    def __init__(self, redis_url: str | None = None) -> None:
        settings = get_settings()
        self._client = redis.Redis.from_url(
            redis_url or settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
        self._bl_lock = threading.Lock()
        # In-process short TTL cache (jti -> (is_blacklisted, expires_monotonic))
        self._bl_cache: dict[str, tuple[bool, float]] = {}

    @property
    def client(self) -> redis.Redis:
        return self._client

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except redis.RedisError:
            return False

    # --- Refresh token & JWT Blacklist ---
    def store_refresh_token(self, user_id: int, jti: str, token_hash: str, ttl_seconds: int) -> None:
        key = f"auth:refresh:{user_id}:{jti}"
        self._client.setex(key, ttl_seconds, token_hash)

    def get_refresh_token_hash(self, user_id: int, jti: str) -> str | None:
        return self._client.get(f"auth:refresh:{user_id}:{jti}")

    def revoke_refresh_token(self, user_id: int, jti: str) -> None:
        self._client.delete(f"auth:refresh:{user_id}:{jti}")

    def revoke_all_user_refresh_tokens(self, user_id: int) -> None:
        keys = list(self._client.scan_iter(match=f"auth:refresh:{user_id}:*"))
        if keys:
            self._client.delete(*keys)

    def blacklist_access_token(self, jti: str, ttl_seconds: int) -> None:
        if ttl_seconds > 0:
            self._client.setex(f"auth:blacklist:{jti}", ttl_seconds, "1")
            with self._bl_lock:
                self._bl_cache[jti] = (True, time.monotonic() + ttl_seconds)

    def is_access_token_blacklisted(self, jti: str) -> bool:
        now = time.monotonic()
        with self._bl_lock:
            cached = self._bl_cache.get(jti)
            if cached and cached[1] > now:
                return cached[0]
        blocked = bool(self._client.exists(f"auth:blacklist:{jti}"))
        with self._bl_lock:
            if len(self._bl_cache) > 2000:
                self._bl_cache.clear()
            self._bl_cache[jti] = (blocked, now + (60.0 if blocked else 20.0))
        return blocked

    # --- Login rate limiting ---
    def check_and_increment_login_attempt(
        self, identifier: str, max_attempts: int = 10, window_seconds: int = 300
    ) -> tuple[bool, int]:
        """Return (allowed, remaining_attempts)."""
        key = f"rl:login:{identifier}"
        try:
            current = self._client.incr(key)
            if current == 1:
                self._client.expire(key, window_seconds)
            if current > max_attempts:
                return False, 0
            return True, max_attempts - current
        except redis.RedisError:
            # Fail open if Redis is temporarily unavailable for rate-limiting
            return True, max_attempts

    def reset_login_attempts(self, identifier: str) -> None:
        try:
            self._client.delete(f"rl:login:{identifier}")
        except redis.RedisError:
            pass

    # --- JSON Cache helpers ---
    def get_json(self, key: str) -> Any | None:
        try:
            raw = self._client.get(key)
            return json.loads(raw) if raw else None
        except (redis.RedisError, json.JSONDecodeError):
            return None

    def set_json(self, key: str, value: Any, ttl_seconds: int = 300) -> None:
        try:
            self._client.setex(key, ttl_seconds, json.dumps(value, ensure_ascii=False))
        except redis.RedisError:
            pass

    def delete_keys(self, *keys: str) -> None:
        if not keys:
            return
        try:
            self._client.delete(*keys)
        except redis.RedisError:
            pass

    def delete_pattern(self, pattern: str) -> None:
        try:
            keys = list(self._client.scan_iter(match=pattern))
            if keys:
                self._client.delete(*keys)
        except redis.RedisError:
            pass


_redis_service: RedisService | None = None


def get_redis() -> RedisService:
    global _redis_service
    if _redis_service is None:
        _redis_service = RedisService()
    return _redis_service
