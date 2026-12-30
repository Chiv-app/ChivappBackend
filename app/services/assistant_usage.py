"""Topes de uso del modelo de IA del asistente y protección anti-spam.

Chivapp paga las llamadas al modelo, así que cada una se descuenta de cupos atómicos antes de hacerla:

- `monthly_audio_per_musician`: audios transcritos por músico y mes (solo si la llamada lleva audio).
- `monthly_ai_calls_per_musician`: llamadas al modelo por músico y mes en WhatsApp real.
- `monthly_sim_calls_per_musician`: pruebas en el Simulador en vivo por músico y mes (cupo separado).
- `daily_ai_calls_global`: freno de emergencia para toda la plataforma por día.
- `max_messages_per_contact_per_hour`: límite anti-spam por teléfono entrante y hora.

Los valores globales los ajusta el admin (`assistant_platform_settings`) y pueden tener overrides individuales
o pausa de emergencia en `musician_whatsapp_channel`. El contador se incrementa con un único
`INSERT ... ON CONFLICT DO UPDATE ... WHERE count < límite`, así que dos peticiones simultáneas no pasan el tope
juntas. Un límite en 0 apaga esa vía por completo.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.musician_assistant import AssistantPlatformSettings, MusicianWhatsAppChannel

logger = logging.getLogger(__name__)

LIMA_TZ = ZoneInfo("America/Lima")

DEFAULT_MONTHLY_AI_CALLS = 300
DEFAULT_MONTHLY_AUDIO = 60
DEFAULT_MONTHLY_SIM_CALLS = 60
DEFAULT_MAX_MSGS_PER_CONTACT_HOUR = 20
DEFAULT_DAILY_GLOBAL_AI_CALLS = 3000
DEFAULT_MONTHLY_EXTRACT_CALLS = 15
MAX_LIMIT = 1_000_000

_CONSUME_SQL = text(
    """
    INSERT INTO assistant_usage_counter (key, count, updated_at)
    VALUES (:key, 1, NOW())
    ON CONFLICT (key) DO UPDATE
        SET count = assistant_usage_counter.count + 1, updated_at = NOW()
        WHERE assistant_usage_counter.count < :limit
    RETURNING count
    """
)


# Más que lo que tarda la petición más larga (espera de turno y respuesta a un audio).
MESSAGE_LEASE_SECONDS = 180

# count = 1: una petición lo está atendiendo; count = 2: ya está guardado o atendido.
_CLAIM_SQL = text(
    """
    INSERT INTO assistant_usage_counter (key, count, updated_at)
    VALUES (:key, 1, clock_timestamp())
    ON CONFLICT (key) DO UPDATE SET updated_at = clock_timestamp()
        WHERE assistant_usage_counter.count = 1
          AND assistant_usage_counter.updated_at < clock_timestamp() - make_interval(secs => :lease)
    RETURNING key
    """
)


class AssistantQuotaExceeded(Exception):
    """No queda cupo para llamar al modelo. `kind` es "audio", "sim" o "ai"."""

    def __init__(self, kind: str = "ai") -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class AssistantLimits:
    monthly_ai_calls_per_musician: int
    monthly_audio_per_musician: int
    monthly_sim_calls_per_musician: int
    max_messages_per_contact_per_hour: int
    daily_ai_calls_global: int


@dataclass(frozen=True)
class EffectiveUserLimits:
    ai_calls_limit: int
    audio_limit: int
    sim_calls_limit: int
    daily_ai_calls_global: int
    max_messages_per_contact_per_hour: int
    admin_paused: bool
    admin_pause_reason: str | None


@dataclass(frozen=True)
class AssistantUsage:
    ai_calls_used: int
    ai_calls_limit: int
    audio_used: int
    audio_limit: int
    sim_calls_used: int = 0
    sim_calls_limit: int = DEFAULT_MONTHLY_SIM_CALLS
    admin_paused: bool = False
    admin_pause_reason: str | None = None


def _now() -> datetime:
    return datetime.now(LIMA_TZ)


def _month(now: datetime) -> str:
    return now.strftime("%Y-%m")


def _day(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def _hour(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H")


def get_settings_row(db: Session) -> AssistantPlatformSettings | None:
    return db.query(AssistantPlatformSettings).order_by(AssistantPlatformSettings.created_at).first()


def get_or_create_settings_row(db: Session) -> AssistantPlatformSettings:
    row = get_settings_row(db)
    if row is None:
        row = AssistantPlatformSettings(
            monthly_ai_calls_per_musician=DEFAULT_MONTHLY_AI_CALLS,
            monthly_audio_per_musician=DEFAULT_MONTHLY_AUDIO,
            monthly_sim_calls_per_musician=DEFAULT_MONTHLY_SIM_CALLS,
            max_messages_per_contact_per_hour=DEFAULT_MAX_MSGS_PER_CONTACT_HOUR,
            daily_ai_calls_global=DEFAULT_DAILY_GLOBAL_AI_CALLS,
        )
        db.add(row)
        db.flush()
    return row


def get_limits(db: Session) -> AssistantLimits:
    """Topes globales vigentes. Sin fila guardada rigen los valores por defecto."""
    row = get_settings_row(db)
    if row is None:
        return AssistantLimits(
            DEFAULT_MONTHLY_AI_CALLS,
            DEFAULT_MONTHLY_AUDIO,
            DEFAULT_MONTHLY_SIM_CALLS,
            DEFAULT_MAX_MSGS_PER_CONTACT_HOUR,
            DEFAULT_DAILY_GLOBAL_AI_CALLS,
        )
    return AssistantLimits(
        monthly_ai_calls_per_musician=int(row.monthly_ai_calls_per_musician),
        monthly_audio_per_musician=int(row.monthly_audio_per_musician),
        monthly_sim_calls_per_musician=int(
            getattr(row, "monthly_sim_calls_per_musician", DEFAULT_MONTHLY_SIM_CALLS)
            if getattr(row, "monthly_sim_calls_per_musician", None) is not None
            else DEFAULT_MONTHLY_SIM_CALLS
        ),
        max_messages_per_contact_per_hour=int(
            getattr(row, "max_messages_per_contact_per_hour", DEFAULT_MAX_MSGS_PER_CONTACT_HOUR)
            if getattr(row, "max_messages_per_contact_per_hour", None) is not None
            else DEFAULT_MAX_MSGS_PER_CONTACT_HOUR
        ),
        daily_ai_calls_global=int(row.daily_ai_calls_global),
    )


def get_effective_limits_for_user(db: Session, user_id: UUID | str) -> EffectiveUserLimits:
    """Combina los topes globales con los overrides individuales y pausa de emergencia del músico."""
    limits = get_limits(db)
    uid = UUID(str(user_id)) if not isinstance(user_id, UUID) else user_id
    channel = db.query(MusicianWhatsAppChannel).filter(MusicianWhatsAppChannel.user_id == uid).first()
    if channel is None:
        return EffectiveUserLimits(
            ai_calls_limit=limits.monthly_ai_calls_per_musician,
            audio_limit=limits.monthly_audio_per_musician,
            sim_calls_limit=limits.monthly_sim_calls_per_musician,
            daily_ai_calls_global=limits.daily_ai_calls_global,
            max_messages_per_contact_per_hour=limits.max_messages_per_contact_per_hour,
            admin_paused=False,
            admin_pause_reason=None,
        )
    return EffectiveUserLimits(
        ai_calls_limit=(
            int(channel.ai_calls_limit_override)
            if channel.ai_calls_limit_override is not None
            else limits.monthly_ai_calls_per_musician
        ),
        audio_limit=(
            int(channel.audio_limit_override)
            if channel.audio_limit_override is not None
            else limits.monthly_audio_per_musician
        ),
        sim_calls_limit=(
            int(channel.sim_calls_limit_override)
            if channel.sim_calls_limit_override is not None
            else limits.monthly_sim_calls_per_musician
        ),
        daily_ai_calls_global=limits.daily_ai_calls_global,
        max_messages_per_contact_per_hour=limits.max_messages_per_contact_per_hour,
        admin_paused=bool(channel.admin_paused),
        admin_pause_reason=channel.admin_pause_reason,
    )


def _consume(db: Session, key: str, limit: int) -> bool:
    """Descuenta 1 del contador `key` si aún no llegó a `limit`. Devuelve False si el cupo ya está agotado."""
    if limit <= 0:
        return False
    with Session(bind=db.get_bind()) as counter_session:
        row = counter_session.execute(_CONSUME_SQL, {"key": key, "limit": limit}).first()
        counter_session.commit()
    return row is not None


def _consume_all(db: Session, counters: list[tuple[str, int]]) -> str | None:
    """Descuenta 1 de todos los contadores o de ninguno. Devuelve el que ya estaba agotado, o None si se descontó."""
    with Session(bind=db.get_bind()) as counter_session:
        for key, limit in counters:
            if limit <= 0 or counter_session.execute(_CONSUME_SQL, {"key": key, "limit": limit}).first() is None:
                counter_session.rollback()
                return key
        counter_session.commit()
    return None


def consume_ai_call(
    db: Session,
    user_id: UUID | str,
    *,
    audio: bool = False,
    channel: str = "whatsapp",
) -> bool:
    """Reserva una llamada al modelo para este músico. False = sin cupo o pausado por admin."""
    eff = get_effective_limits_for_user(db, user_id)
    if eff.admin_paused:
        return False
    now = _now()
    month = _month(now)
    global_key = f"ai:global:{_day(now)}"
    if channel == "simulator":
        # Las pruebas (también las de voz) nunca gastan el cupo de los clientes reales.
        counters = [(f"sim:user:{user_id}:{month}", eff.sim_calls_limit)]
    else:
        counters = [(f"ai:user:{user_id}:{month}", eff.ai_calls_limit)]
        if audio:
            counters.insert(0, (f"audio:user:{user_id}:{month}", eff.audio_limit))
    exhausted = _consume_all(db, [*counters, (global_key, eff.daily_ai_calls_global)])
    if exhausted == global_key:
        logger.warning("Tope global diario de llamadas al modelo del asistente alcanzado (%s).", _day(now))
    return exhausted is None


def consume_extract_call(db: Session, user_id: UUID | str) -> bool:
    """Reserva una extracción IA de entrenamiento (máx. 15/mes por músico + tope global diario)."""
    eff = get_effective_limits_for_user(db, user_id)
    if eff.admin_paused:
        return False
    now = _now()
    return (
        _consume_all(
            db,
            [
                (f"extract:user:{user_id}:{_month(now)}", DEFAULT_MONTHLY_EXTRACT_CALLS),
                (f"ai:global:{_day(now)}", eff.daily_ai_calls_global),
            ],
        )
        is None
    )


def consume_contact_message_slot(db: Session, user_id: UUID | str, norm_phone: str | None) -> bool:
    """Control anti-spam por contacto (número o identificador de Meta) y hora. False = superó el máximo permitido."""
    clean_phone = (norm_phone or "").strip()
    if not clean_phone:
        return True
    limits = get_limits(db)
    if limits.max_messages_per_contact_per_hour <= 0:
        return True
    key = f"spam:{str(user_id)[:8]}:{clean_phone[:60]}:{_hour(_now())}"
    return _consume(db, key, limits.max_messages_per_contact_per_hour)


def consume_extra_call(db: Session) -> bool:
    """Una vuelta adicional del mismo turno: el músico ya pagó el turno, solo cuenta en el tope global diario."""
    limits = get_limits(db)
    if not _consume(db, f"ai:global:{_day(_now())}", limits.daily_ai_calls_global):
        logger.warning("Tope global diario de llamadas al modelo del asistente alcanzado (%s).", _day(_now()))
        return False
    return True


_CONSUME_N_SQL = text(
    """
    INSERT INTO assistant_usage_counter (key, count, updated_at)
    VALUES (:key, :n, NOW())
    ON CONFLICT (key) DO UPDATE
        SET count = assistant_usage_counter.count + :n, updated_at = NOW()
        WHERE assistant_usage_counter.count + :n <= :limit
    RETURNING count
    """
)


def consume_embeddings(db: Session, n: int = 1) -> bool:
    """Reserva `n` embeddings del tope diario de toda la plataforma. False = sin cupo: no se debe llamar al modelo."""
    if n <= 0:
        return True
    limit = int(settings.ASSISTANT_EMBED_DAILY_LIMIT)
    if limit <= 0 or n > limit:
        return False
    with Session(bind=db.get_bind()) as counter_session:
        row = counter_session.execute(
            _CONSUME_N_SQL, {"key": f"emb:global:{_day(_now())}", "n": n, "limit": limit}
        ).first()
        counter_session.commit()
    if row is None:
        logger.warning("Tope diario de embeddings del asistente alcanzado (%s).", _day(_now()))
    return row is not None


def first_time_today(db: Session, key: str) -> bool:
    """True solo la primera vez que se pide `key` en el día (para no repetir el mismo aviso con cada mensaje)."""
    return _consume(db, f"once:{key[:90]}:{_day(_now())}", 1)


def clean_old_counters(db: Session) -> None:
    """Borra, como mucho una vez al día, los contadores de paso que ya no sirven. Los de consumo se conservan."""
    if not first_time_today(db, "cleanup"):
        return
    with Session(bind=db.get_bind()) as counter_session:
        counter_session.execute(
            text(
                "DELETE FROM assistant_usage_counter WHERE updated_at < clock_timestamp() - interval '30 days' "
                "AND split_part(key, ':', 1) IN ('wa_msg', 'spam', 'once', 'chat_turn')"
            )
        )
        counter_session.commit()


def claim_whatsapp_message(db: Session, message_id: str) -> bool:
    """True si este mensaje de WhatsApp le toca a esta petición; False si otra ya lo tomó.

    Queda «en curso» hasta `finish_whatsapp_message`. Si la petición muere antes, un reenvío de Meta puede
    tomarlo pasado `MESSAGE_LEASE_SECONDS`.
    """
    key = _message_key(message_id)
    if key is None:
        return True
    with Session(bind=db.get_bind()) as claim_session:
        row = claim_session.execute(_CLAIM_SQL, {"key": key, "lease": MESSAGE_LEASE_SECONDS}).first()
        claim_session.commit()
    return row is not None


def _message_key(message_id: str) -> str | None:
    clean = (message_id or "").strip()
    return f"wa_msg:{clean[:100]}" if clean else None


def finish_whatsapp_message(db: Session, message_id: str) -> None:
    """El mensaje ya está a salvo (guardado o atendido). No confirma: va en la misma transacción que lo guarda."""
    db.execute(
        text("UPDATE assistant_usage_counter SET count = 2, updated_at = clock_timestamp() WHERE key = :key"),
        {"key": _message_key(message_id)},
    )


def release_whatsapp_message(db: Session, message_id: str) -> None:
    """No se pudo guardar: el próximo reenvío de Meta lo toma de inmediato."""
    db.execute(
        text("DELETE FROM assistant_usage_counter WHERE key = :key AND count = 1"), {"key": _message_key(message_id)}
    )
    db.commit()


def is_whatsapp_message_in_progress(db: Session, message_id: str) -> bool:
    key = _message_key(message_id)
    return key is not None and _read_count(db, key) == 1


def _read_count(db: Session, key: str) -> int:
    value = db.execute(text("SELECT count FROM assistant_usage_counter WHERE key = :key"), {"key": key}).scalar()
    return int(value or 0)


def get_user_usage(db: Session, user_id: UUID | str) -> AssistantUsage:
    eff = get_effective_limits_for_user(db, user_id)
    month = _month(_now())
    return AssistantUsage(
        ai_calls_used=_read_count(db, f"ai:user:{user_id}:{month}"),
        ai_calls_limit=eff.ai_calls_limit,
        audio_used=_read_count(db, f"audio:user:{user_id}:{month}"),
        audio_limit=eff.audio_limit,
        sim_calls_used=_read_count(db, f"sim:user:{user_id}:{month}"),
        sim_calls_limit=eff.sim_calls_limit,
        admin_paused=eff.admin_paused,
        admin_pause_reason=eff.admin_pause_reason,
    )


def get_global_calls_today(db: Session) -> int:
    return _read_count(db, f"ai:global:{_day(_now())}")


def current_month_key() -> str:
    return _month(_now())
