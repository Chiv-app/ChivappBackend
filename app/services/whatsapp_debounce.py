"""Agrupador de mensajes en ráfaga (debounce) para webhooks de WhatsApp Cloud API.

Cuando un cliente escribe 2, 3 o más mensajes seguidos en pocos segundos ("Hola" / "Quiero un mariachi" /
"Para el sábado 8pm"), este buffer los une en un solo turno tras `debounce_seconds` de silencio (con un tope
máximo de `max_wait_seconds`), reduciendo llamadas duplicadas a Gemini y evitando respuestas fragmentadas.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


@dataclass
class _BurstEntry:
    texts: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    first_at: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None


_BUFFERS: dict[tuple[str, str], _BurstEntry] = {}


def enqueue_whatsapp_burst(
    *,
    key: tuple[str, str],
    text: str,
    meta: dict[str, Any],
    on_flush: Callable[[str, dict[str, Any]], None],
    debounce_seconds: float = 3.5,
    max_wait_seconds: float = 10.0,
) -> int:
    """Encola un mensaje para `key=(phone_number_id, client_phone)` y programa el flush tras silencio."""
    now = time.monotonic()
    entry = _BUFFERS.get(key)
    if entry is None:
        entry = _BurstEntry(texts=[text], meta=dict(meta), first_at=now)
        _BUFFERS[key] = entry
    else:
        entry.texts.append(text)
        entry.meta.update(meta)
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()

    elapsed = now - entry.first_at
    remaining_cap = max(0.0, max_wait_seconds - elapsed)
    delay = min(debounce_seconds, remaining_cap)

    async def _delayed_flush() -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        current = _BUFFERS.pop(key, None)
        if current is None or not current.texts:
            return
        combined_text = "\n".join(t for t in current.texts if t).strip()
        if not combined_text:
            return
        try:
            await asyncio.to_thread(on_flush, combined_text, current.meta)
        except Exception:
            logger.exception("Fallo al procesar ráfaga agrupada de WhatsApp para key=%s", key)

    entry.task = asyncio.create_task(_delayed_flush())
    return len(entry.texts)


def clear_all_buffers() -> None:
    """Cancela tareas pendientes (uso en tests o shutdown)."""
    for entry in list(_BUFFERS.values()):
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()
    _BUFFERS.clear()
