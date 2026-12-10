"""Caché TTL ligero para endpoints públicos de lectura (catálogo, stats, búsqueda).

- Usa Redis cuando `RATE_LIMIT_STORAGE_URI` apunta a `redis://` o `rediss://`, con
  fail-open silencioso ante errores de red.
- Usa caché en memoria thread-safe con límite de entradas como L1 / fallback local.
- Protege contra estampida (thundering herd) con lock por clave al recomputar.
- Se desactiva automáticamente bajo pytest (a menos que se fuerce con `_FORCE_ENABLE`)
  para no introducir estado compartido entre tests de integración.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from typing import Any, Callable, TypeVar

from app.core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

_MAX_MEMORY_ENTRIES = 512
_VERSION_KEY = "chivapp:pubcache:v"

_mem_lock = threading.Lock()
_mem_store: dict[str, tuple[float, Any]] = {}
_mem_version: int = 1

_key_locks_guard = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}

_redis_client: Any = None
_redis_init_done = False
_FORCE_ENABLE: bool | None = None


def _is_enabled() -> bool:
    if _FORCE_ENABLE is not None:
        return _FORCE_ENABLE
    if not settings.PUBLIC_CACHE_ENABLED:
        return False
    if "pytest" in sys.modules:
        return False
    return True


def _get_redis():
    global _redis_client, _redis_init_done
    if _redis_init_done:
        return _redis_client
    _redis_init_done = True
    uri = (settings.RATE_LIMIT_STORAGE_URI or "").strip()
    if not uri.lower().startswith(("redis://", "rediss://")):
        return None
    try:
        import redis

        _redis_client = redis.from_url(
            uri,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("public_cache: Redis unavailable, falling back to memory (%s)", exc)
        _redis_client = None
    return _redis_client


def _get_version() -> int:
    r = _get_redis()
    if r is not None:
        try:
            val = r.get(_VERSION_KEY)
            if val is not None:
                return int(val)
        except Exception:  # noqa: BLE001
            pass
    return _mem_version


def _get_key_lock(full_key: str) -> threading.Lock:
    with _key_locks_guard:
        lock = _key_locks.get(full_key)
        if lock is None:
            if len(_key_locks) > _MAX_MEMORY_ENTRIES:
                _key_locks.clear()
            lock = threading.Lock()
            _key_locks[full_key] = lock
        return lock


def make_cache_key(namespace: str, payload: Any = None) -> str:
    if payload is None:
        return namespace
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{namespace}:{digest}"


def _mem_get(full_key: str) -> tuple[bool, Any]:
    now = time.monotonic()
    with _mem_lock:
        entry = _mem_store.get(full_key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if expires_at <= now:
            _mem_store.pop(full_key, None)
            return False, None
        return True, value


def _mem_set(full_key: str, value: Any, ttl_seconds: int) -> None:
    now = time.monotonic()
    with _mem_lock:
        if len(_mem_store) >= _MAX_MEMORY_ENTRIES:
            expired = [k for k, (exp, _) in _mem_store.items() if exp <= now]
            for k in expired:
                _mem_store.pop(k, None)
            if len(_mem_store) >= _MAX_MEMORY_ENTRIES:
                # Evict oldest inserted key
                _mem_store.pop(next(iter(_mem_store)), None)
        _mem_store[full_key] = (now + ttl_seconds, value)


def get_or_set_json(
    key: str,
    ttl_seconds: int,
    compute: Callable[[], T],
) -> T:
    """Devuelve el valor JSON-serializable desde caché o lo calcula una sola vez."""
    if not _is_enabled() or ttl_seconds <= 0:
        return compute()

    version = _get_version()
    full_key = f"chivapp:pub:v{version}:{key}"

    # 1. Fast path L1 (memoria)
    hit, cached = _mem_get(full_key)
    if hit:
        return cached

    # 2. Fast path L2 (Redis)
    r = _get_redis()
    if r is not None:
        try:
            raw = r.get(full_key)
            if raw is not None:
                parsed = json.loads(raw)
                _mem_set(full_key, parsed, min(ttl_seconds, 15))
                return parsed
        except Exception:  # noqa: BLE001
            pass

    # 3. Single-flight lock por clave para evitar estampida a PostgreSQL
    key_lock = _get_key_lock(full_key)
    with key_lock:
        hit, cached = _mem_get(full_key)
        if hit:
            return cached

        result = compute()
        _mem_set(full_key, result, ttl_seconds)

        if r is not None:
            try:
                r.setex(full_key, ttl_seconds, json.dumps(result, default=str))
            except Exception:  # noqa: BLE001
                pass
        return result


def invalidate_public_catalog_cache() -> None:
    """Invalida en O(1) todo el caché público cuando cambia un perfil de músico."""
    global _mem_version
    with _mem_lock:
        _mem_version += 1
        _mem_store.clear()

    r = _get_redis()
    if r is not None:
        try:
            if r.get(_VERSION_KEY) is None:
                r.set(_VERSION_KEY, 2)
            else:
                r.incr(_VERSION_KEY)
        except Exception:  # noqa: BLE001
            pass
