from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session, joinedload

from app.api import deps
from app.core.config import settings
from app.core.limiter import limiter
from app.models.booking_link import BookingLink
from app.models.musician_assistant import (
    AssistantConversation,
    MusicianAssistantConfig,
    MusicianWhatsAppChannel,
)
from app.models.musician_profile import MusicianProfile
from app.models.user import User, UserRole
from app.schemas.assistant import (
    CoverageRingItem,
    EscalationRulesItem,
    NegotiationRulesItem,
    AssistantChatTurnOut,
    AssistantChatTurnRequest,
    AssistantConversationOut,
    AssistantConversationStatusUpdate,
    AssistantManualReplyRequest,
    AssistantMessageItem,
    AssistantUsageOut,
    MusicianAssistantConfigOut,
    MusicianAssistantConfigUpdate,
    WhatsAppChannelConnectRequest,
    WhatsAppChannelOut,
    WhatsAppChannelSettingsUpdate,
    WhatsAppEmbeddedSignupRequest,
)
from app.services import whatsapp_embedded_signup as embedded_signup
from app.services.whatsapp_channel_health import (
    RECONNECT_MESSAGE,
    WINDOW_EXPIRED_MESSAGE,
    clear_channel_error,
    error_kind,
    is_reply_window_open,
    is_unanswered,
    record_send_result,
    reply_window_expires_at,
)
from app.services.whatsapp_cloud import (
    WhatsAppSendError,
    dispatch_assistant_whatsapp_reply,
    last_send_error,
    last_sent_ids,
    reset_send_error,
    send_text_message,
    send_typing_indicator,
)
from app.services import whatsapp_queue
from app.services.assistant_usage import (
    AssistantQuotaExceeded,
    claim_whatsapp_message,
    finish_whatsapp_message,
    is_whatsapp_message_in_progress,
    release_whatsapp_message,
    get_user_usage,
)
from app.services.assistant_training import get_escalation_rules, record_version
from app.services.booking_notifications import notify_user
from app.services.musician_assistant import (
    BLOCKED_REASON,
    SILENT_STATUSES,
    append_message,
    assistant_chat_link,
    decrypt_whatsapp_token,
    encrypt_whatsapp_token,
    get_or_create_assistant_config,
    get_or_create_whatsapp_channel,
    mark_last_message_failed,
    mark_undelivered,
    note_sent_ids,
    pause_for_musician_takeover,
    process_assistant_turn,
    reactivate_conversation,
    record_incoming_message,
    release_unblocked_conversations,
    resume_if_pause_expired,
)
from app.services.musician_profiles import list_user_profiles, resolve_active_profile
from app.services.uniqueness import normalize_phone

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Musician AI Assistant"])

# El asistente solo responde a mensajes entrantes del cliente (nunca escribe primero ni usa plantillas),
# así que cada respuesta cae dentro de la ventana de servicio de WhatsApp.
AUDIO_UNAVAILABLE_REPLY = (
    "Por ahora no puedo escuchar audios. ¿Me escribes los datos de tu evento "
    "(fecha, hora, lugar y tipo de evento)? Con eso te cotizo enseguida."
)
# Cuánto espera un audio si otro turno del mismo chat está en curso.
AUDIO_TURN_WAIT_SECONDS = 45
TEXT_ONLY_REPLY = (
    "Por ahora solo puedo leer mensajes de texto. ¿Me cuentas por escrito en qué te ayudo o los datos de tu evento?"
)
# Lo que el asistente no lee, pero debe quedar a la vista del músico en el chat.
UNSUPPORTED_MESSAGE_LABELS = {
    "video": "🎬 Video",
    "document": "📄 Documento",
    "sticker": "Sticker",
    "contacts": "👤 Contacto compartido",
    "unsupported": "Mensaje que WhatsApp no permite mostrar aquí",
}
MAX_BLOCKED_PHONES = 1000
# Tope de un audio descargado de Meta (las notas de voz de WhatsApp pesan mucho menos).
MAX_AUDIO_BYTES = 5 * 1024 * 1024


def _assert_musician_user(user: User) -> None:
    if user.role != UserRole.musician:
        raise HTTPException(
            status_code=403,
            detail="Solo los músicos pueden configurar su Asistente IA.",
        )


def _resolve_target_profile(
    db: Session,
    user: User,
    profile_id: UUID | None = None,
) -> MusicianProfile:
    if profile_id is not None:
        profiles = list_user_profiles(db, user)
        for p in profiles:
            if p.id == profile_id:
                return p
        raise HTTPException(status_code=404, detail="Perfil de músico no encontrado.")
    profile = resolve_active_profile(db, user)
    if not profile:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de músico creado.")
    return profile


def _serialize_config_out(
    profile: MusicianProfile,
    config: MusicianAssistantConfig,
) -> MusicianAssistantConfigOut:
    return MusicianAssistantConfigOut(
        profile_id=profile.id,
        stage_name=profile.stage_name,
        profile_type=profile.profile_type or "solo",
        base_price_per_hour=float(profile.price_per_hour) if profile.price_per_hour is not None else None,
        base_price_per_event=float(profile.price_per_event) if profile.price_per_event is not None else None,
        location_city=profile.location_city,
        ai_engine_active=True,
        enabled=bool(config.enabled),
        greeting_message=config.greeting_message,
        packages=list(config.packages or []),
        additional_hour_price=(
            float(config.additional_hour_price)
            if config.additional_hour_price is not None
            else None
        ),
        zone_surcharges=list(config.zone_surcharges or []),
        per_km_rate=float(config.per_km_rate) if config.per_km_rate is not None else None,
        night_surcharge_amount=float(config.night_surcharge_amount or 0.0),
        night_surcharge_start_hour=int(
            config.night_surcharge_start_hour if config.night_surcharge_start_hour is not None else 23
        ),
        special_date_surcharge_percent=float(config.special_date_surcharge_percent or 0.0),
        max_discount_amount=float(config.max_discount_amount or 0.0),
        max_discount_percent=float(config.max_discount_percent or 0.0),
        custom_instructions=config.custom_instructions,
        updated_at=config.updated_at,
        tone=config.tone or "cercano",
        voice_examples=[str(e) for e in (config.voice_examples or [])],
        escalation_rules=EscalationRulesItem(**get_escalation_rules(config)),
        negotiation_rules=NegotiationRulesItem(**dict(config.negotiation_rules or {})),
        coverage_center_lat=(
            config.coverage_center_lat
            if config.coverage_center_lat is not None
            else profile.coverage_center_lat
        ),
        coverage_center_lng=(
            config.coverage_center_lng
            if config.coverage_center_lng is not None
            else profile.coverage_center_lng
        ),
        coverage_rings=[
            CoverageRingItem(**r)
            for r in (list(config.coverage_rings or []) or list(profile.coverage_rings or []))
            if isinstance(r, dict) and r.get("radius_km")
        ],
    )


def _serialize_whatsapp_channel(channel: MusicianWhatsAppChannel) -> WhatsAppChannelOut:
    base_api = (getattr(settings, "OAUTH_REDIRECT_BASE_URL", None) or "https://chiv.app/api/v1").rstrip("/")
    webhook_url = f"{base_api}/whatsapp/webhook"
    # Nunca se devuelve el token global de verificación; el de cada canal es interno y no se muestra al músico.
    verify_token = channel.webhook_verify_token or ""
    meta_app_id = embedded_signup.meta_app_id() or None
    return WhatsAppChannelOut(
        connected=bool(channel.phone_number_id),
        phone_number_id=channel.phone_number_id,
        waba_id=channel.waba_id,
        display_phone_number=channel.display_phone_number,
        has_access_token=bool(channel.access_token_encrypted),
        is_active=bool(channel.is_active),
        auto_pause_on_human_reply=bool(channel.auto_pause_on_human_reply),
        ignore_ensemble_members=bool(channel.ignore_ensemble_members),
        ignored_phones=list(channel.ignored_phones or []),
        ignored_contact_labels=dict(channel.ignored_contact_labels or {}),
        webhook_url=webhook_url,
        verify_token=verify_token,
        meta_app_id=meta_app_id,
        embedded_signup_config_id=embedded_signup.embedded_signup_config_id() or None,
        embedded_signup_available=embedded_signup.is_embedded_signup_configured(),
        connected_at=channel.connected_at,
        needs_reconnect=bool(channel.phone_number_id)
        and (channel.last_error_kind == "access" or not decrypt_whatsapp_token(channel.access_token_encrypted)),
        last_error_message=channel.last_error_message,
        last_error_at=channel.last_error_at,
    )


def _serialize_conversation(conv: AssistantConversation, blocked_phones: set[str]) -> AssistantConversationOut:
    is_whatsapp = conv.channel == "whatsapp"
    phone = normalize_phone(conv.client_phone) or conv.client_phone
    window_expires_at = reply_window_expires_at(conv)
    return AssistantConversationOut(
        id=conv.id,
        profile_id=conv.profile_id,
        profile_name=conv.profile.stage_name if conv.profile else None,
        channel=conv.channel,
        client_phone=conv.client_phone,
        client_name=conv.client_name,
        status=conv.status,
        paused_until=conv.paused_until,
        escalation_reason=conv.escalation_reason,
        extracted_data=dict(conv.extracted_data or {}),
        messages=list(conv.messages or []),
        last_booking_link_token=(conv.last_booking_link.token if conv.last_booking_link else None),
        is_blocked=is_whatsapp and bool(phone) and phone in blocked_phones,
        unanswered=is_unanswered(conv),
        reply_window_expires_at=window_expires_at,
        can_reply=not is_whatsapp or is_reply_window_open(conv),
        last_message_at=conv.last_message_at,
        created_at=conv.created_at,
    )


def _blocked_phones(channel: MusicianWhatsAppChannel) -> set[str]:
    return {normalize_phone(p) or p for p in (channel.ignored_phones or []) if p}


def _own_conversation(db: Session, user: User, conversation_id: UUID) -> AssistantConversation:
    conv = (
        db.query(AssistantConversation)
        .options(
            joinedload(AssistantConversation.profile),
            joinedload(AssistantConversation.last_booking_link),
        )
        .filter(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == user.id,
        )
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada.")
    return conv


@router.get("/assistant/config", response_model=MusicianAssistantConfigOut)
def get_assistant_config(
    profile_id: UUID | None = Query(default=None),
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    profile = _resolve_target_profile(db, current_user, profile_id)
    config = get_or_create_assistant_config(db, profile)
    return _serialize_config_out(profile, config)


@router.put("/assistant/config", response_model=MusicianAssistantConfigOut)
def update_assistant_config(
    payload: MusicianAssistantConfigUpdate,
    profile_id: UUID | None = Query(default=None),
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    profile = _resolve_target_profile(db, current_user, profile_id)
    config = get_or_create_assistant_config(db, profile)

    if payload.base_updated_at is not None and config.updated_at is not None:
        base = payload.base_updated_at.replace(tzinfo=None) if payload.base_updated_at.tzinfo is None else (
            payload.base_updated_at.astimezone(timezone.utc).replace(tzinfo=None)
        )
        current = config.updated_at
        current = current.astimezone(timezone.utc).replace(tzinfo=None) if current.tzinfo is not None else current
        if current - base > timedelta(milliseconds=5):
            raise HTTPException(
                status_code=409,
                detail="Tu entrenamiento cambió en otra pestaña o dispositivo. Vuelve a cargarlo antes de guardar.",
            )

    # Solo se escribe lo que la pantalla envió: un formulario incompleto no borra lo que ya estaba guardado.
    sent = payload.model_fields_set
    if "packages" in sent:
        if not payload.packages and config.packages:
            raise HTTPException(status_code=422, detail="Deja al menos un paquete con su precio para poder cotizar.")
        config.packages = [pkg.model_dump() for pkg in payload.packages]
    if "zone_surcharges" in sent:
        config.zone_surcharges = [z.model_dump() for z in payload.zone_surcharges]
    for text_field in ("greeting_message", "custom_instructions"):
        if text_field in sent:
            setattr(config, text_field, (getattr(payload, text_field) or "").strip() or None)
    for plain_field in (
        "enabled",
        "additional_hour_price",
        "per_km_rate",
        "night_surcharge_amount",
        "night_surcharge_start_hour",
        "special_date_surcharge_percent",
        "max_discount_amount",
        "max_discount_percent",
    ):
        if plain_field in sent:
            setattr(config, plain_field, getattr(payload, plain_field))
    # Los campos de entrenamiento nuevos son opcionales: si la pantalla no los envía, quedan como estaban.
    if payload.tone is not None:
        config.tone = payload.tone
    if payload.voice_examples is not None:
        config.voice_examples = [e.strip()[:300] for e in payload.voice_examples if e and e.strip()][:10]
    if payload.escalation_rules is not None:
        config.escalation_rules = payload.escalation_rules.model_dump()
    if payload.negotiation_rules is not None:
        config.negotiation_rules = payload.negotiation_rules.model_dump()
    if payload.coverage_center_lat is not None and payload.coverage_center_lng is not None:
        config.coverage_center_lat = payload.coverage_center_lat
        config.coverage_center_lng = payload.coverage_center_lng
        profile.coverage_center_lat = payload.coverage_center_lat
        profile.coverage_center_lng = payload.coverage_center_lng
    if payload.coverage_rings is not None:
        sorted_rings = sorted(
            [r.model_dump() for r in payload.coverage_rings],
            key=lambda item: float(item["radius_km"]),
        )
        config.coverage_rings = sorted_rings
        profile.coverage_rings = sorted_rings

    record_version(db, profile, config)
    db.commit()
    db.refresh(config)
    return _serialize_config_out(profile, config)


@router.get("/assistant/usage", response_model=AssistantUsageOut)
def get_assistant_usage(
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Cuánto del cupo mensual de IA lleva usado el músico."""
    _assert_musician_user(current_user)
    usage = get_user_usage(db, current_user.id)
    return AssistantUsageOut(
        ai_calls_used=usage.ai_calls_used,
        ai_calls_limit=usage.ai_calls_limit,
        audio_used=usage.audio_used,
        audio_limit=usage.audio_limit,
        sim_calls_used=usage.sim_calls_used,
        sim_calls_limit=usage.sim_calls_limit,
        admin_paused=usage.admin_paused,
        admin_pause_reason=usage.admin_pause_reason,
    )


@router.post("/assistant/simulate", response_model=AssistantChatTurnOut)
@limiter.limit(settings.RATE_LIMIT_ASSISTANT)
def simulate_assistant_turn(
    request: Request,
    payload: AssistantChatTurnRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    try:
        res = process_assistant_turn(
            db,
            user=current_user,
            channel_type="simulator",
            message_text=payload.message,
            audio_base64=payload.audio_base64,
            audio_mime_type=payload.audio_mime_type or "audio/webm",
            conversation_id=payload.conversation_id,
            requested_profile_id=payload.profile_id,
            client_phone=payload.client_phone,
            client_name=payload.client_name,
        )
    except AssistantQuotaExceeded:
        raise HTTPException(
            status_code=429,
            detail="Llegaste al límite mensual de audios del asistente. Escribe el mensaje o inténtalo el próximo mes.",
        )
    conv: AssistantConversation = res["conversation"]
    profile: MusicianProfile = res["profile"]
    link: BookingLink | None = res.get("booking_link")
    if link is None and conv.last_booking_link_id:
        link = db.get(BookingLink, conv.last_booking_link_id)

    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    link_url = f"{frontend_base}/p/{link.token}" if link else None

    return AssistantChatTurnOut(
        conversation_id=conv.id,
        profile_id=profile.id if profile else None,
        profile_name=profile.stage_name if profile else None,
        status=conv.status,
        paused_until=conv.paused_until,
        escalation_reason=conv.escalation_reason,
        reply=res.get("reply"),
        extracted_data=dict(conv.extracted_data or {}),
        quote_breakdown=res.get("quote"),
        booking_link_token=link.token if link else None,
        booking_link_url=link_url,
        messages=[AssistantMessageItem(**m) for m in (conv.messages or [])],
    )


@router.get("/assistant/whatsapp", response_model=WhatsAppChannelOut)
def get_whatsapp_channel(
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    channel = get_or_create_whatsapp_channel(db, current_user)
    return _serialize_whatsapp_channel(channel)


@router.post("/assistant/whatsapp/connect", response_model=WhatsAppChannelOut)
def connect_whatsapp_channel(
    payload: WhatsAppChannelConnectRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    # La conexión de los músicos es la de Embedded Signup. Pegar un ID a mano no prueba que el número sea del músico,
    # así que solo se permite con la bandera de pruebas internas, y siempre se valida contra Meta.
    if not settings.ASSISTANT_MANUAL_WHATSAPP_CONNECT:
        raise HTTPException(
            status_code=403,
            detail="Conecta tu WhatsApp con el botón «Conectar WhatsApp».",
        )
    clean_phone_id = payload.phone_number_id.strip()
    clean_token = (payload.access_token or "").strip()
    if not clean_token:
        raise HTTPException(status_code=422, detail="Falta el token de acceso para comprobar el número.")
    try:
        embedded_signup.get_phone_number_info(clean_phone_id, clean_token)
    except embedded_signup.EmbeddedSignupError as exc:
        raise HTTPException(
            status_code=400,
            detail="Meta no confirmó que ese token tenga acceso a ese número.",
        ) from exc
    existing = (
        db.query(MusicianWhatsAppChannel)
        .filter(
            MusicianWhatsAppChannel.phone_number_id == clean_phone_id,
            MusicianWhatsAppChannel.user_id != current_user.id,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail="Ese Phone Number ID de WhatsApp ya está vinculado a otra cuenta.",
        )

    channel = get_or_create_whatsapp_channel(db, current_user)
    channel.phone_number_id = clean_phone_id
    channel.waba_id = (payload.waba_id or "").strip() or None
    channel.display_phone_number = (payload.display_phone_number or "").strip() or None
    if payload.access_token and payload.access_token.strip():
        channel.access_token_encrypted = encrypt_whatsapp_token(payload.access_token.strip())
    channel.connected_at = datetime.utcnow()
    channel.is_active = True
    clear_channel_error(channel)

    db.commit()
    db.refresh(channel)
    return _serialize_whatsapp_channel(channel)


@router.post("/assistant/whatsapp/embedded-signup", response_model=WhatsAppChannelOut)
@limiter.limit(settings.RATE_LIMIT_ASSISTANT)
def connect_whatsapp_embedded_signup(
    request: Request,
    payload: WhatsAppEmbeddedSignupRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Cierra el flujo "Conectar WhatsApp": cambia el código de Meta por el token y deja el número escuchando."""
    _assert_musician_user(current_user)
    if not embedded_signup.is_embedded_signup_configured():
        raise HTTPException(
            status_code=503,
            detail="La conexión automática con WhatsApp aún no está habilitada en Chivapp.",
        )

    try:
        token = embedded_signup.exchange_code_for_token(payload.code.strip())
        phone_number_id = payload.phone_number_id
        display_phone: str | None = None
        if phone_number_id:
            info = embedded_signup.get_phone_number_info(phone_number_id, token)
            display_phone = (info.get("display_phone_number") or "").strip() or None
        else:
            numbers = embedded_signup.list_waba_phone_numbers(payload.waba_id, token)
            if not numbers:
                raise HTTPException(
                    status_code=422,
                    detail="Meta no devolvió ningún número en esa cuenta de WhatsApp Business.",
                )
            # El flujo conecta un solo número; si la cuenta tuviera varios se toma el primero.
            phone_number_id = str(numbers[0]["id"])
            display_phone = (numbers[0].get("display_phone_number") or "").strip() or None

        existing = (
            db.query(MusicianWhatsAppChannel)
            .filter(
                MusicianWhatsAppChannel.phone_number_id == phone_number_id,
                MusicianWhatsAppChannel.user_id != current_user.id,
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=409,
                detail="Ese número de WhatsApp ya está vinculado a otra cuenta de Chivapp.",
            )

        embedded_signup.subscribe_app_to_waba(payload.waba_id, token)
    except embedded_signup.EmbeddedSignupError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    channel = get_or_create_whatsapp_channel(db, current_user)
    channel.phone_number_id = phone_number_id
    channel.waba_id = payload.waba_id
    channel.display_phone_number = display_phone
    channel.access_token_encrypted = encrypt_whatsapp_token(token)
    channel.connected_at = datetime.utcnow()
    channel.is_active = True
    clear_channel_error(channel)
    db.commit()
    db.refresh(channel)

    # Meta exige pedir la sincronización de contactos e historial en las 24 h siguientes a la conexión.
    # Se hace con el canal ya guardado: si Meta falla, queda en el log y la conexión no se pierde.
    for sync_type in embedded_signup.COEXISTENCE_SYNC_TYPES:
        embedded_signup.request_app_data_sync(phone_number_id, token, sync_type)
    return _serialize_whatsapp_channel(channel)


@router.delete("/assistant/whatsapp", response_model=WhatsAppChannelOut)
def disconnect_whatsapp_channel(
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    channel = get_or_create_whatsapp_channel(db, current_user)
    # Se deja de recibir los webhooks de esa cuenta; si Meta no responde, igual se desvincula en Chivapp.
    old_token = decrypt_whatsapp_token(channel.access_token_encrypted)
    if channel.waba_id and old_token and embedded_signup.is_embedded_signup_configured():
        embedded_signup.unsubscribe_app_from_waba(channel.waba_id, old_token)
    channel.phone_number_id = None
    channel.waba_id = None
    channel.display_phone_number = None
    channel.access_token_encrypted = None
    channel.connected_at = None
    clear_channel_error(channel)
    db.commit()
    db.refresh(channel)
    return _serialize_whatsapp_channel(channel)


@router.patch("/assistant/whatsapp/settings", response_model=WhatsAppChannelOut)
def update_whatsapp_channel_settings(
    payload: WhatsAppChannelSettingsUpdate,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    channel = get_or_create_whatsapp_channel(db, current_user)
    if payload.is_active is not None:
        channel.is_active = payload.is_active
    if payload.auto_pause_on_human_reply is not None:
        channel.auto_pause_on_human_reply = payload.auto_pause_on_human_reply
    if payload.ignore_ensemble_members is not None:
        channel.ignore_ensemble_members = payload.ignore_ensemble_members
    if payload.ignored_phones is not None:
        cleaned = []
        for p in payload.ignored_phones:
            np = normalize_phone(p) or (p or "").strip()
            if np and np not in cleaned:
                cleaned.append(np)
        channel.ignored_phones = cleaned[:MAX_BLOCKED_PHONES]

    if payload.ignored_contact_labels is not None:
        allowed_phones = set(channel.ignored_phones or [])
        cleaned_labels: dict[str, str] = {}
        for raw_phone, raw_name in payload.ignored_contact_labels.items():
            np = normalize_phone(raw_phone) or (raw_phone or "").strip()
            name = (raw_name or "").strip()[:80]
            if np and name and (not allowed_phones or np in allowed_phones):
                cleaned_labels[np] = name
        channel.ignored_contact_labels = cleaned_labels
    elif payload.ignored_phones is not None:
        allowed_phones = set(channel.ignored_phones or [])
        existing_labels = dict(channel.ignored_contact_labels or {})
        channel.ignored_contact_labels = {
            k: v for k, v in existing_labels.items() if k in allowed_phones
        }

    if payload.ignored_phones is not None or payload.ignore_ensemble_members is False:
        release_unblocked_conversations(db, current_user.id, channel)

    db.commit()
    db.refresh(channel)
    return _serialize_whatsapp_channel(channel)


@router.get("/assistant/conversations", response_model=list[AssistantConversationOut])
def list_assistant_conversations(
    channel: str | None = Query(default=None),
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    query = (
        db.query(AssistantConversation)
        .options(
            joinedload(AssistantConversation.profile),
            joinedload(AssistantConversation.last_booking_link),
        )
        .filter(AssistantConversation.user_id == current_user.id)
    )
    if channel:
        query = query.filter(AssistantConversation.channel == channel)
    rows = query.order_by(AssistantConversation.last_message_at.desc()).limit(50).all()
    # Las pausas de 10 minutos vencidas se muestran ya reactivadas.
    if any([resume_if_pause_expired(row) for row in rows]):
        db.commit()
    blocked = _blocked_phones(get_or_create_whatsapp_channel(db, current_user))
    return [_serialize_conversation(row, blocked) for row in rows]


@router.patch("/assistant/conversations/{conversation_id}/status", response_model=AssistantConversationOut)
def update_assistant_conversation_status(
    conversation_id: UUID,
    payload: AssistantConversationStatusUpdate,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Pausa la IA en un chat o se lo devuelve. Pausar a mano no vence."""
    _assert_musician_user(current_user)
    conv = _own_conversation(db, current_user, conversation_id)
    blocked = _blocked_phones(get_or_create_whatsapp_channel(db, current_user))
    if payload.status == "bot_active":
        if _serialize_conversation(conv, blocked).is_blocked:
            raise HTTPException(
                status_code=409,
                detail="Este número está en tu lista de bloqueados. Desbloquéalo para que el asistente le responda.",
            )
        reactivate_conversation(conv)
    else:
        conv.status = "paused_by_musician"
        conv.paused_until = None
        conv.escalation_reason = None
    db.commit()
    db.refresh(conv)
    return _serialize_conversation(conv, blocked)


@router.post("/assistant/conversations/{conversation_id}/block-contact", response_model=AssistantConversationOut)
def block_conversation_contact(
    conversation_id: UUID,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Agrega el teléfono de esta conversación a la lista de bloqueados: el asistente no le responde."""
    _assert_musician_user(current_user)
    conv = _own_conversation(db, current_user, conversation_id)
    phone = (normalize_phone(conv.client_phone) or conv.client_phone) if conv.client_phone else None
    if conv.channel != "whatsapp" or not phone:
        raise HTTPException(status_code=422, detail="Solo puedes bloquear chats de WhatsApp con número de teléfono.")

    wa_channel = get_or_create_whatsapp_channel(db, current_user)
    phones = list(dict.fromkeys(normalize_phone(p) or p for p in (wa_channel.ignored_phones or []) if p))
    if phone not in phones:
        if len(phones) >= MAX_BLOCKED_PHONES:
            raise HTTPException(status_code=422, detail=f"Puedes bloquear hasta {MAX_BLOCKED_PHONES} números.")
        phones.append(phone)
    wa_channel.ignored_phones = phones
    if conv.client_name and conv.client_name.strip():
        labels = dict(wa_channel.ignored_contact_labels or {})
        labels.setdefault(phone, conv.client_name.strip()[:80])
        wa_channel.ignored_contact_labels = labels

    conv.status = "ignored_personal"
    conv.paused_until = None
    conv.escalation_reason = BLOCKED_REASON
    db.commit()
    db.refresh(conv)
    return _serialize_conversation(conv, _blocked_phones(wa_channel))


@router.delete("/assistant/conversations/{conversation_id}/block-contact", response_model=AssistantConversationOut)
def unblock_conversation_contact(
    conversation_id: UUID,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Quita el teléfono de la lista de bloqueados: el asistente vuelve a responderle."""
    _assert_musician_user(current_user)
    conv = _own_conversation(db, current_user, conversation_id)
    phone = normalize_phone(conv.client_phone) or conv.client_phone
    wa_channel = get_or_create_whatsapp_channel(db, current_user)
    wa_channel.ignored_phones = [
        p for p in dict.fromkeys(normalize_phone(p) or p for p in (wa_channel.ignored_phones or []) if p) if p != phone
    ]
    wa_channel.ignored_contact_labels = {
        k: v for k, v in dict(wa_channel.ignored_contact_labels or {}).items() if (normalize_phone(k) or k) != phone
    }
    release_unblocked_conversations(db, current_user.id, wa_channel)
    db.commit()
    db.refresh(conv)
    return _serialize_conversation(conv, _blocked_phones(wa_channel))


def _to_whatsapp_e164(phone: str) -> str:
    """Restaura código de país 51 para móviles peruanos guardados sin prefijo."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 9 and digits.startswith("9"):
        return f"51{digits}"
    return digits


def _can_auto_interact_whatsapp(
    db: Session,
    musician_user: User,
    channel: MusicianWhatsAppChannel,
    from_phone: str,
) -> bool:
    """Valida si el canal puede responder/marcar leído a un remitente dado."""
    if not channel.is_active or channel.admin_paused:
        return False
    config = (
        db.query(MusicianAssistantConfig)
        .join(MusicianProfile, MusicianProfile.id == MusicianAssistantConfig.profile_id)
        .filter(MusicianProfile.user_id == musician_user.id)
        .first()
    )
    if config is not None and not config.enabled:
        return False

    from app.services.musician_assistant import should_ignore_incoming_message
    from app.services.uniqueness import normalize_phone

    norm_phone = normalize_phone(from_phone) or from_phone
    existing_conv = (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.user_id == musician_user.id,
            AssistantConversation.channel == "whatsapp",
            AssistantConversation.client_phone == norm_phone,
        )
        .order_by(AssistantConversation.updated_at.desc())
        .first()
    )
    resume_if_pause_expired(existing_conv)
    if existing_conv and existing_conv.status in SILENT_STATUSES:
        return False

    ignored, _ = should_ignore_incoming_message(
        db,
        user=musician_user,
        channel=channel,
        client_phone=from_phone,
        message_text="",
        is_new_conversation=False,
    )
    return not ignored


def deliver_musician_message(db: Session, user: User, conv: AssistantConversation, text_body: str) -> None:
    """Envía al cliente un mensaje del músico y lo guarda en el chat. Lanza HTTPException si WhatsApp no lo acepta."""
    sent_ids: list[str] = []
    if conv.channel == "whatsapp":
        if not conv.client_phone:
            raise HTTPException(status_code=400, detail="Esta conversación no tiene un número de WhatsApp asociado.")
        wa_channel = get_or_create_whatsapp_channel(db, user)
        access_token = decrypt_whatsapp_token(wa_channel.access_token_encrypted)
        if not wa_channel.phone_number_id or not access_token:
            raise HTTPException(
                status_code=400,
                detail="Conecta tu canal de WhatsApp Business antes de enviar mensajes desde Chivapp.",
            )
        if not is_reply_window_open(conv):
            raise HTTPException(status_code=409, detail=WINDOW_EXPIRED_MESSAGE)
        reset_send_error()
        sent = _send_whatsapp_cloud_message(
            phone_number_id=wa_channel.phone_number_id,
            access_token=access_token,
            to_phone=_to_whatsapp_e164(conv.client_phone),
            text=text_body,
        )
        error = last_send_error()
        sent_ids = last_sent_ids()
        # El músico ve el error aquí mismo: se guarda para mostrar «Reconectar», sin mandarle además una notificación.
        record_send_result(db, user=user, channel=wa_channel, ok=sent, error=error, notify=False)
        if not sent:
            db.commit()
            kind = error_kind(error)
            if kind == "window":
                raise HTTPException(status_code=409, detail=WINDOW_EXPIRED_MESSAGE)
            raise HTTPException(
                status_code=502,
                detail=(
                    RECONNECT_MESSAGE
                    if kind == "access"
                    else "WhatsApp no aceptó el mensaje y el cliente no lo recibió. Inténtalo de nuevo en un momento."
                ),
            )

    append_message(conv, "musician", text_body, **({"wa_ids": sent_ids} if sent_ids else {}))


@router.post("/assistant/conversations/{conversation_id}/reply", response_model=AssistantConversationOut)
def send_manual_musician_reply(
    conversation_id: UUID,
    payload: AssistantManualReplyRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """El músico responde desde Chivapp. La IA se pausa 10 minutos, salvo en un chat derivado, donde sigue callada."""
    _assert_musician_user(current_user)
    conv = _own_conversation(db, current_user, conversation_id)
    text_body = payload.message.strip()
    if not text_body:
        raise HTTPException(status_code=400, detail="Escribe un mensaje antes de enviar.")
    deliver_musician_message(db, current_user, conv, text_body)
    if conv.status != "ignored_personal" and not (conv.status == "paused_by_musician" and conv.paused_until is None):
        pause_for_musician_takeover(conv)
    db.commit()
    db.refresh(conv)
    return _serialize_conversation(conv, _blocked_phones(get_or_create_whatsapp_channel(db, current_user)))


# --- Meta WhatsApp Cloud API Official Webhook ---


@router.get("/whatsapp/webhook")
def verify_meta_whatsapp_webhook(
    request: Request,
    db: Session = Depends(deps.get_db),
):
    """Endpoint de verificación oficial de Meta WhatsApp Cloud API (hub.challenge)."""
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode != "subscribe" or not token or challenge is None:
        raise HTTPException(status_code=403, detail="Parámetros de verificación inválidos.")

    global_token = (getattr(settings, "META_WHATSAPP_VERIFY_TOKEN", None) or "").strip()
    matched = bool(global_token and hmac.compare_digest(token, global_token))
    if not matched:
        channel = (
            db.query(MusicianWhatsAppChannel)
            .filter(MusicianWhatsAppChannel.webhook_verify_token == token)
            .first()
        )
        matched = channel is not None

    if not matched:
        raise HTTPException(status_code=403, detail="Token de verificación de WhatsApp inválido.")

    return Response(content=str(challenge), media_type="text/plain")


def _download_whatsapp_audio_base64(
    media_id: str,
    access_token: str | None,
) -> tuple[str | None, str]:
    if not media_id or not access_token:
        return None, "audio/ogg"
    version = getattr(settings, "META_GRAPH_API_VERSION", "v25.0") or "v25.0"
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        with httpx.Client(timeout=15.0) as client:
            meta_resp = client.get(
                f"https://graph.facebook.com/{version}/{media_id}",
                headers=headers,
            )
            if meta_resp.status_code >= 400:
                return None, "audio/ogg"
            info = meta_resp.json()
            media_url = info.get("url")
            mime_type = info.get("mime_type") or "audio/ogg"
            if not media_url:
                return None, mime_type
            audio_resp = client.get(media_url, headers=headers)
            if audio_resp.status_code >= 400 or len(audio_resp.content) > MAX_AUDIO_BYTES:
                return None, mime_type
            return base64.b64encode(audio_resp.content).decode("ascii"), mime_type
    except Exception as exc:
        logger.warning("No se pudo descargar audio de WhatsApp media_id=%s: %s", media_id, exc)
        return None, "audio/ogg"


def _send_whatsapp_cloud_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    text: str,
) -> bool:
    return send_text_message(
        phone_number_id=phone_number_id,
        access_token=access_token,
        to_phone=to_phone,
        text=text,
    )


def _handle_account_update(db: Session, value: dict[str, Any], processed_results: list[dict[str, Any]]) -> None:
    """Si Meta avisa que Chivapp ya no es partner de la cuenta (el músico se desconectó desde su app de WhatsApp
    Business), se desvincula el canal para que la pantalla no muestre "conectado" y el asistente no intente responder."""
    event = str(value.get("event") or "").strip().upper()
    waba_id = str(((value.get("waba_info") or {}).get("waba_id")) or value.get("waba_id") or "").strip()
    if event != "PARTNER_REMOVED":
        # Otros eventos (inactividad, cambios de revisión...) no se tratan aún: queda constancia para revisarlos.
        logger.info("account_update de WhatsApp sin tratamiento: evento=%s waba_id=%s", event or "?", waba_id or "?")
        return
    if not waba_id:
        logger.warning("account_update PARTNER_REMOVED sin waba_id: no se pudo desvincular ningún canal.")
        return
    channels = db.query(MusicianWhatsAppChannel).filter(MusicianWhatsAppChannel.waba_id == waba_id).all()
    for channel in channels:
        channel.phone_number_id = None
        channel.waba_id = None
        channel.display_phone_number = None
        channel.access_token_encrypted = None
        channel.connected_at = None
        clear_channel_error(channel)
        owner = db.get(User, channel.user_id)
        if owner is not None:
            notify_user(
                db,
                user=owner,
                type="assistant_whatsapp_error",
                title="Tu WhatsApp se desconectó de Chivapp",
                message="Tu asistente dejó de responder a tus clientes. Vuelve a conectar tu número para reactivarlo.",
                meta={"link": "/musician/assistant?tab=whatsapp"},
            )
        processed_results.append({"type": "partner_removed", "user_id": str(channel.user_id)})
    if channels:
        db.commit()
    logger.info("WhatsApp: Chivapp fue desvinculado de la cuenta %s (%d canal(es)).", waba_id, len(channels))


def _finish_whatsapp_turn(
    db: Session,
    *,
    user: User,
    channel: MusicianWhatsAppChannel,
    turn_res: dict[str, Any],
    from_phone: str,
) -> bool | None:
    """Envía la respuesta del turno. Si WhatsApp no la acepta, el chat queda marcado sin responder y se avisa al músico."""
    reply_text = turn_res.get("reply")
    if not reply_text:
        return None
    link_obj = turn_res.get("booking_link")
    booking_link_url = turn_res.get("booking_link_url")
    if not booking_link_url and link_obj is not None:
        frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
        booking_link_url = f"{frontend_base}/p/{link_obj.token}"
    access_token = decrypt_whatsapp_token(channel.access_token_encrypted)
    reset_send_error()
    if access_token:
        ok = dispatch_assistant_whatsapp_reply(
            phone_number_id=channel.phone_number_id,
            access_token=access_token,
            to_phone=from_phone,
            reply_text=reply_text,
            booking_link_url=booking_link_url,
            whatsapp_actions=turn_res.get("whatsapp_actions"),
        )
        error = last_send_error()
    else:
        ok, error = False, WhatsAppSendError(code="token_missing", message="El canal no tiene un acceso válido.")
    conversation = turn_res["conversation"]
    if not ok:
        mark_last_message_failed(conversation)
    else:
        note_sent_ids(conversation, last_sent_ids())
    record_send_result(db, user=user, channel=channel, ok=ok, error=error, link=assistant_chat_link(conversation))
    db.commit()
    return ok


def _store_unattended_message(
    db: Session,
    *,
    user: User,
    channel: MusicianWhatsAppChannel,
    from_phone: str,
    client_name: str,
    text: str,
    media_type: str = "text",
    notice: str | None = None,
) -> None:
    """Guarda en el chat un mensaje que el asistente no pudo atender y, si corresponde, le pide al cliente que escriba."""
    can_reply = bool(notice) and _can_auto_interact_whatsapp(db, user, channel, from_phone)
    conversation = record_incoming_message(
        db, user=user, client_phone=from_phone, client_name=client_name, text=text, media_type=media_type
    )
    if can_reply:
        access_token = decrypt_whatsapp_token(channel.access_token_encrypted)
        reset_send_error()
        ok = bool(access_token) and _send_whatsapp_cloud_message(
            phone_number_id=channel.phone_number_id,
            access_token=access_token,
            to_phone=from_phone,
            text=notice,
        )
        error = last_send_error() if access_token else WhatsAppSendError(code="token_missing")
        append_message(conversation, "assistant", notice, **({"wa_ids": last_sent_ids()} if ok else {"delivery": "failed"}))
        record_send_result(db, user=user, channel=channel, ok=ok, error=error, link=assistant_chat_link(conversation))
    db.commit()


def _keep_failed_message(
    db: Session, user_id: Any, from_phone: str, client_name: str, text: str, since: datetime | None = None
) -> None:
    """Un fallo interno no debe perder el mensaje del cliente: queda en el chat como sin responder y se avisa al músico."""
    try:
        user = db.get(User, user_id)
        if user is None or not from_phone or not (text or "").strip():
            return
        conversation = record_incoming_message(
            db, user=user, client_phone=from_phone, client_name=client_name, text=text, unless_saved_since=since
        )
        notify_user(
            db,
            user=user,
            type="assistant_whatsapp_error",
            title="Un cliente quedó sin respuesta",
            message=f"Tu asistente no pudo responder a {conversation.client_name or 'un cliente'}. Revisa el chat y contéstale.",
            meta={"conversation_id": str(conversation.id), "link": assistant_chat_link(conversation)},
        )
        db.commit()
    except Exception:
        logger.exception("No se pudo guardar el mensaje de WhatsApp que falló.")
        db.rollback()


def _handle_musician_echo(
    db: Session,
    musician_user: User,
    channel: MusicianWhatsAppChannel,
    echo: dict[str, Any],
) -> dict[str, Any] | None:
    """Mensaje que el músico envió desde su celular: se guarda en el chat y, si corresponde, pausa al asistente."""
    recipient_phone = normalize_phone(echo.get("to")) or str(echo.get("to") or "").strip()
    if not recipient_phone:
        # Sin teléfono (solo el ID de usuario de Meta) no se puede ubicar la conversación.
        logger.info("Eco de WhatsApp sin teléfono del destinatario: no se pudo asociar a una conversación.")
        return None
    conv = (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.user_id == musician_user.id,
            AssistantConversation.channel == "whatsapp",
            AssistantConversation.client_phone == recipient_phone,
        )
        .order_by(AssistantConversation.updated_at.desc())
        .first()
    )
    if conv is None:
        # El músico escribió primero: se crea el chat ya pausado para que el asistente no le conteste al cliente.
        conv = AssistantConversation(
            user_id=musician_user.id,
            channel="whatsapp",
            client_phone=recipient_phone,
            client_name="Cliente WhatsApp",
            status="bot_active",
            extracted_data={},
            messages=[],
        )
        db.add(conv)

    if echo.get("type") == "text":
        text_body = str(((echo.get("text") or {}).get("body")) or "").strip()
        if text_body:
            append_message(conv, "musician", text_body[:4000])

    paused = False
    # Una pausa sin vencimiento (manual, anti-spam), un chat derivado o un número bloqueado no se tocan: ya callan.
    if channel.auto_pause_on_human_reply and (
        conv.status in ("bot_active", "link_sent") or (conv.status == "paused_by_musician" and conv.paused_until is not None)
    ):
        pause_for_musician_takeover(conv)
        paused = True
    db.commit()
    return {"type": "human_takeover" if paused else "musician_message", "client_phone": recipient_phone, "status": conv.status}


@router.post("/whatsapp/webhook")
async def receive_meta_whatsapp_webhook(
    request: Request,
    db: Session = Depends(deps.get_db),
):
    """Recibe mensajes entrantes y ecos de coexistencia desde WhatsApp Cloud API (Meta Oficial)."""
    raw_body = await request.body()
    # La firma es obligatoria: sin el secreto de la app de Meta no se puede saber de quién viene el mensaje,
    # y cada mensaje aceptado puede costar una llamada al modelo. Sin secreto configurado se rechaza todo.
    app_secret = (getattr(settings, "META_WHATSAPP_APP_SECRET", None) or "").strip()
    if not app_secret:
        logger.error("META_WHATSAPP_APP_SECRET no está configurado: se rechaza el webhook de WhatsApp.")
        raise HTTPException(status_code=503, detail="Webhook de WhatsApp no configurado.")
    sig_header = request.headers.get("X-Hub-Signature-256") or ""
    expected_sig = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_header.encode("utf-8"), expected_sig.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Firma de webhook de Meta inválida.")

    try:
        payload: dict[str, Any] = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido.")

    processed, jobs, in_progress = await run_in_threadpool(_process_meta_whatsapp_webhook, db, payload)
    if jobs:
        processed += await _attend_jobs(db, jobs)
    if in_progress:
        # Otra petición lo tiene; si se cortó, el siguiente reenvío de Meta lo recupera.
        raise HTTPException(status_code=503, detail="Mensaje en proceso.")
    return {"status": "ok", "processed": processed}


@dataclass(frozen=True)
class ChatJob:
    """Un chat con algo por atender: lo que haya en su cola o un audio."""

    user_id: UUID
    client_phone: str
    client_name: str
    text: str | None = None
    audio_base64: str | None = None
    audio_mime: str = "audio/ogg"
    message_id: str = ""


def _process_meta_whatsapp_webhook(
    db: Session, payload: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[ChatJob], bool]:
    """Registra lo que llegó. Devuelve lo ya resuelto, los chats que el asistente debe atender y si algún mensaje
    reenviado sigue en manos de otra petición."""
    in_progress = False
    processed_results: list[dict[str, Any]] = []
    jobs: list[ChatJob] = []
    # Qué avisa Meta (sin contenido ni teléfonos): p. ej. "messages:mensajes=1" o "smb_message_echoes:ecos=1".
    # Si el músico escribe desde su celular y no aparece ningún "smb_message_echoes", Meta no está enviando ecos
    # (falta suscribir ese campo en el webhook de la app).
    summary = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            summary.append(
                f"{change.get('field') or '?'}:mensajes={len(value.get('messages') or [])}"
                f",ecos={len(value.get('message_echoes') or value.get('smb_message_echoes') or [])}"
            )
    logger.info("Webhook de WhatsApp recibido y firmado correctamente: %s", "; ".join(summary) or "sin cambios")

    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            if change.get("field") == "account_update":
                # Cambios de la cuenta (p. ej. el músico desconecta Chivapp desde su app): no traen mensajes.
                _handle_account_update(db, value, processed_results)
                continue
            metadata = value.get("metadata") or {}
            phone_number_id = str(metadata.get("phone_number_id") or "").strip()
            if not phone_number_id:
                continue

            channel = (
                db.query(MusicianWhatsAppChannel)
                .filter(MusicianWhatsAppChannel.phone_number_id == phone_number_id)
                .first()
            )
            if not channel:
                logger.warning(
                    "Webhook de WhatsApp para un número sin canal vinculado en Chivapp (phone_number_id=%s).",
                    phone_number_id,
                )
                continue

            musician_user = db.get(User, channel.user_id)
            if not musician_user:
                continue

            access_token = decrypt_whatsapp_token(channel.access_token_encrypted)

            # 1. Human takeover: el músico escribió desde su app WhatsApp Business. Meta lo avisa con el campo
            # `smb_message_echoes` y los mensajes vienen en `value.message_echoes` (los envíos del asistente por
            # la API no generan eco). Se pausa el asistente en ese chat por 10 minutos.
            echoes = value.get("message_echoes") or value.get("smb_message_echoes") or []
            for echo in echoes:
                result = _handle_musician_echo(db, musician_user, channel, echo)
                if result:
                    processed_results.append(result)

            processed_results += _handle_failed_deliveries(db, musician_user, channel, value.get("statuses") or [])

            # 2. Mensajes entrantes de clientes
            contacts_map: dict[str, str] = {}
            for c in value.get("contacts") or []:
                wa_id = str(c.get("wa_id") or "").strip()
                prof_name = ((c.get("profile") or {}).get("name") or "").strip()
                if wa_id and prof_name:
                    contacts_map[wa_id] = prof_name

            for msg in value.get("messages") or []:
                from_phone = str(msg.get("from") or "").strip()
                if not from_phone:
                    continue
                # Meta reenvía el mismo mensaje si tarda la respuesta: se procesa una sola vez.
                if not claim_whatsapp_message(db, str(msg.get("id") or "")):
                    # Si la primera entrega se cortó antes de atenderlo, sigue en la cola: se atiende ahora.
                    in_progress = in_progress or is_whatsapp_message_in_progress(db, str(msg.get("id") or ""))
                    jobs.append(ChatJob(musician_user.id, from_phone, contacts_map.get(from_phone) or "Cliente WhatsApp"))
                    continue

                message_id = str(msg.get("id") or "").strip()
                try:
                    _receive_whatsapp_message(
                        db,
                        musician_user=musician_user,
                        channel=channel,
                        access_token=access_token,
                        msg=msg,
                        from_phone=from_phone,
                        client_name=contacts_map.get(from_phone) or "Cliente WhatsApp",
                        processed_results=processed_results,
                        jobs=jobs,
                    )
                    if not any(job.message_id == message_id for job in jobs if job.audio_base64):
                        finish_whatsapp_message(db, message_id)
                        db.commit()
                except Exception:
                    # Meta recibe un error y lo reenvía: el mensaje no se pierde.
                    db.rollback()
                    release_whatsapp_message(db, message_id)
                    raise

    return processed_results, jobs, in_progress


def _receive_whatsapp_message(
    db: Session,
    *,
    musician_user: User,
    channel: MusicianWhatsAppChannel,
    access_token: str | None,
    msg: dict[str, Any],
    from_phone: str,
    client_name: str,
    processed_results: list[dict[str, Any]],
    jobs: list[ChatJob],
) -> None:
    """Guarda en su cola un mensaje del cliente, o deja listo su audio para atenderlo."""
    # Si el mensaje viene marcado como enviado por el mismo número del negocio, pausar bot
    if msg.get("from_me") is True:
        # Mismo trato que un eco: lo escribió el músico desde su celular.
        result = _handle_musician_echo(
            db, musician_user, channel, {**msg, "to": msg.get("to") or from_phone}
        )
        if result:
            processed_results.append(result)
        return

    msg_type = msg.get("type")
    text_body: str | None = None
    audio_b64: str | None = None
    audio_mime = "audio/ogg"

    if msg_type == "text":
        text_body = ((msg.get("text") or {}).get("body") or "").strip()
    elif msg_type == "location":
        loc = msg.get("location") or {}
        loc_parts = [
            str(loc.get("name") or "").strip(),
            str(loc.get("address") or "").strip(),
        ]
        loc_label = ", ".join(p for p in loc_parts if p)
        lat = loc.get("latitude")
        lng = loc.get("longitude")
        coords = f" (https://maps.google.com/?q={lat},{lng})" if lat is not None and lng is not None else ""
        text_body = f"La ubicación del evento es: {loc_label or 'ubicación compartida por GPS'}{coords}"
    elif msg_type == "image":
        caption = ((msg.get("image") or {}).get("caption") or "").strip()
        if caption:
            text_body = caption
        else:
            _store_unattended_message(
                db,
                user=musician_user,
                channel=channel,
                from_phone=from_phone,
                client_name=client_name,
                text="📷 Foto",
                notice=TEXT_ONLY_REPLY,
            )
            processed_results.append({"type": "image_without_caption", "client_phone": from_phone})
            return
    elif msg_type == "interactive":
        interactive = msg.get("interactive") or {}
        btn_reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        text_body = (btn_reply.get("title") or "").strip() or None
        if not text_body:
            return
    elif msg_type == "button":
        text_body = ((msg.get("button") or {}).get("text") or "").strip() or None
        if not text_body:
            return
    elif msg_type in ("audio", "voice"):
        audio_obj = msg.get(msg_type) or {}
        text_body = (audio_obj.get("transcript") or "").strip() or None
        audio_b64 = audio_obj.get("data_base64")
        if not audio_b64 and audio_obj.get("id"):
            audio_b64, audio_mime = _download_whatsapp_audio_base64(
                str(audio_obj["id"]),
                access_token,
            )
        if not text_body and not audio_b64:
            _store_unattended_message(
                db,
                user=musician_user,
                channel=channel,
                from_phone=from_phone,
                client_name=client_name,
                text="🎤 Audio que no se pudo escuchar",
                media_type="audio",
                notice=AUDIO_UNAVAILABLE_REPLY,
            )
            processed_results.append({"type": "audio_unavailable", "client_phone": from_phone})
            return
    elif msg_type in UNSUPPORTED_MESSAGE_LABELS:
        _store_unattended_message(
            db,
            user=musician_user,
            channel=channel,
            from_phone=from_phone,
            client_name=client_name,
            text=((msg.get(msg_type) or {}).get("caption") or "").strip()
            if isinstance(msg.get(msg_type), dict) and (msg.get(msg_type) or {}).get("caption")
            else UNSUPPORTED_MESSAGE_LABELS[msg_type],
            notice=TEXT_ONLY_REPLY if msg_type != "sticker" else None,
        )
        processed_results.append({"type": "unsupported_message", "client_phone": from_phone})
        return
    else:
        # Reacciones y avisos del sistema: no son un mensaje que responder.
        return

    wa_message_id = str(msg.get("id") or "").strip()
    if audio_b64:
        jobs.append(ChatJob(musician_user.id, from_phone, client_name, text_body, audio_b64, audio_mime, wa_message_id))
    else:
        # El mensaje queda guardado y se atiende al terminar la espera, junto con los que envíe enseguida.
        finish_whatsapp_message(db, wa_message_id)
        whatsapp_queue.enqueue(
            db, user_id=musician_user.id, client_phone=from_phone, client_name=client_name, body=text_body
        )
        jobs.append(ChatJob(musician_user.id, from_phone, client_name))

    # Marcar como leído (✓✓) y mostrar indicador "escribiendo..." solo si corresponde responder.
    if (
        access_token
        and wa_message_id
        and _can_auto_interact_whatsapp(db, musician_user, channel, from_phone)
    ):
        send_typing_indicator(
            phone_number_id=channel.phone_number_id,
            access_token=access_token,
            message_id=wa_message_id,
        )


def _attend_audio(db: Session, job: ChatJob) -> dict[str, Any]:
    user = db.get(User, job.user_id)
    channel = get_or_create_whatsapp_channel(db, user)
    try:
        turn_res = process_assistant_turn(
            db,
            user=user,
            channel_type="whatsapp",
            message_text=job.text,
            audio_base64=job.audio_base64,
            audio_mime_type=job.audio_mime,
            client_phone=job.client_phone,
            client_name=job.client_name,
        )
    except AssistantQuotaExceeded:
        # Sin cupo para transcribir: se pide al cliente que escriba (no cuesta modelo).
        _store_unattended_message(
            db,
            user=user,
            channel=channel,
            from_phone=job.client_phone,
            client_name=job.client_name,
            text="🎤 Audio que no se pudo escuchar",
            media_type="audio",
            notice=AUDIO_UNAVAILABLE_REPLY,
        )
        return {"type": "audio_quota_exceeded", "client_phone": job.client_phone}
    return _deliver_turn(db, user, channel, turn_res, job.client_phone)


def _attend_text(db: Session, job: ChatJob, queued: whatsapp_queue.QueuedTurn) -> dict[str, Any]:
    user = db.get(User, job.user_id)
    channel = get_or_create_whatsapp_channel(db, user)
    turn_res = process_assistant_turn(
        db,
        user=user,
        channel_type="whatsapp",
        message_text=queued.text,
        client_phone=job.client_phone,
        client_name=queued.client_name,
    )
    return _deliver_turn(db, user, channel, turn_res, job.client_phone)


def _deliver_turn(
    db: Session, user: User, channel: MusicianWhatsAppChannel, turn_res: dict[str, Any], client_phone: str
) -> dict[str, Any]:
    sent_ok = _finish_whatsapp_turn(db, user=user, channel=channel, turn_res=turn_res, from_phone=client_phone)
    conversation = turn_res["conversation"]
    reply_text = turn_res.get("reply")
    link_obj = turn_res.get("booking_link")
    # Sin contenido del mensaje ni teléfono del cliente: solo lo necesario para saber qué pasó.
    logger.info(
        "WhatsApp entrante procesado: phone_number_id=%s estado_conversacion=%s motivo=%s respuesta=%s enviada=%s",
        channel.phone_number_id,
        conversation.status,
        conversation.escalation_reason,
        "sí" if reply_text else "no",
        sent_ok,
    )
    return {
        "type": "message_processed",
        "conversation_id": str(conversation.id),
        "status": conversation.status,
        "reply": reply_text,
        "booking_link_token": link_obj.token if link_obj else None,
    }


def _attend_safely(db: Session, job: ChatJob, attend: Any, text: str) -> list[dict[str, Any]]:
    """Un mensaje con error no debe tumbar el webhook (Meta lo reintentaría sin parar) ni perderse."""
    started = datetime.utcnow()
    try:
        return [attend()]
    except Exception:
        logger.exception("Falló el procesamiento de un mensaje de WhatsApp.")
        db.rollback()
        _keep_failed_message(db, job.user_id, job.client_phone, job.client_name, text, since=started)
        return []


def _attend_chat(db: Session, job: ChatJob) -> list[dict[str, Any]] | None:
    """Atiende un chat, un turno a la vez. None si otra petición lo está atendiendo."""
    chat = {"user_id": job.user_id, "client_phone": job.client_phone}
    quiet = settings.WHATSAPP_DEBOUNCE_SECONDS
    max_wait = max(quiet, settings.WHATSAPP_DEBOUNCE_MAX_WAIT_SECONDS)
    results: list[dict[str, Any]] = []
    audio_pending = bool(job.audio_base64)

    def has_work() -> bool:
        return audio_pending or whatsapp_queue.has_ready_messages(db, quiet=quiet, max_wait=max_wait, **chat)

    while has_work():
        if not whatsapp_queue.try_lock_chat(db, **chat):
            return results or None
        try:
            db.expire_all()  # otro turno pudo cambiar el chat mientras se esperaba
            if audio_pending:
                audio_pending = False
                results += _attend_safely(
                    db, job, lambda: _attend_audio(db, job), job.text or "🎤 Audio que no se pudo escuchar"
                )
            while whatsapp_queue.has_ready_messages(db, quiet=quiet, max_wait=max_wait, **chat):
                queued = whatsapp_queue.take_messages(db, **chat)
                if queued is None:
                    break
                whatsapp_queue.renew_chat(db, **chat)
                db.expire_all()
                results += _attend_safely(db, job, lambda q=queued: _attend_text(db, job, q), queued.text)
        finally:
            db.rollback()
            whatsapp_queue.unlock_chat(db, **chat)
        # Se vuelve a mirar: algo pudo quedar listo justo antes de soltar el chat.
    return results


async def _attend_jobs(db: Session, jobs: list[ChatJob]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    # Varios mensajes del mismo chat en una sola entrega se atienden una vez.
    unique = list({(j.user_id, j.client_phone, j.message_id): j for j in jobs}.values())
    if any(not j.audio_base64 for j in unique) and settings.WHATSAPP_DEBOUNCE_SECONDS > 0:
        await asyncio.sleep(settings.WHATSAPP_DEBOUNCE_SECONDS + 0.05)
    for job in unique:
        attended = await run_in_threadpool(_attend_chat, db, job)
        # Un audio no está en la cola: si el chat está ocupado, espera su turno.
        for _ in range(AUDIO_TURN_WAIT_SECONDS if job.audio_base64 else 0):
            if attended is not None:
                break
            await asyncio.sleep(1)
            attended = await run_in_threadpool(_attend_chat, db, job)
        if attended is None and job.audio_base64:
            await run_in_threadpool(
                _keep_failed_message, db, job.user_id, job.client_phone, job.client_name, "🎤 Audio que no se pudo escuchar"
            )
        if job.message_id:
            await run_in_threadpool(_finish_message, db, job.message_id)
        results += attended or []
    return results


def _finish_message(db: Session, message_id: str) -> None:
    finish_whatsapp_message(db, message_id)
    db.commit()


def _handle_failed_deliveries(
    db: Session, user: User, channel: MusicianWhatsAppChannel, statuses: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Meta aceptó el mensaje y después avisó que no pudo entregarlo: el chat se marca y se avisa al músico."""
    results: list[dict[str, Any]] = []
    for item in statuses:
        if item.get("status") != "failed":
            continue
        phone = str(item.get("recipient_id") or "").strip()
        wa_id = str(item.get("id") or "").strip()
        conversation = mark_undelivered(db, user_id=user.id, client_phone=phone, wa_id=wa_id)
        if conversation is None:
            db.commit()
            continue
        detail = next((e for e in item.get("errors") or [] if isinstance(e, dict)), {})
        info = detail.get("error_data") if isinstance(detail.get("error_data"), dict) else {}
        error = WhatsAppSendError(
            code=str(detail.get("code") or "") or None,
            message=str(info.get("details") or detail.get("message") or detail.get("title") or "")[:300],
        )
        record_send_result(db, user=user, channel=channel, ok=False, error=error, link=assistant_chat_link(conversation))
        db.commit()
        results.append({"type": "delivery_failed", "conversation_id": str(conversation.id)})
    return results
