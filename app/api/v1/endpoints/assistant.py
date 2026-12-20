from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import uuid
from datetime import datetime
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
from app.services.whatsapp_cloud import (
    dispatch_assistant_whatsapp_reply,
    send_text_message,
    send_typing_indicator,
)
from app.services.whatsapp_debounce import enqueue_whatsapp_burst
from app.services.assistant_usage import (
    AssistantQuotaExceeded,
    claim_whatsapp_message,
    get_user_usage,
)
from app.services.assistant_training import get_escalation_rules, record_version
from app.services.musician_assistant import (
    decrypt_whatsapp_token,
    encrypt_whatsapp_token,
    get_or_create_assistant_config,
    get_or_create_whatsapp_channel,
    pause_for_musician_takeover,
    process_assistant_turn,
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
        ignore_personal_chats=bool(channel.ignore_personal_chats),
        ignored_phones=list(channel.ignored_phones or []),
        ignored_contact_labels=dict(channel.ignored_contact_labels or {}),
        webhook_url=webhook_url,
        verify_token=verify_token,
        meta_app_id=meta_app_id,
        embedded_signup_config_id=embedded_signup.embedded_signup_config_id() or None,
        embedded_signup_available=embedded_signup.is_embedded_signup_configured(),
        connected_at=channel.connected_at,
    )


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

    config.enabled = payload.enabled
    config.greeting_message = (payload.greeting_message or "").strip() or None
    config.packages = [pkg.model_dump() for pkg in payload.packages]
    config.additional_hour_price = payload.additional_hour_price
    config.zone_surcharges = [z.model_dump() for z in payload.zone_surcharges]
    config.per_km_rate = payload.per_km_rate
    config.night_surcharge_amount = payload.night_surcharge_amount
    config.night_surcharge_start_hour = payload.night_surcharge_start_hour
    config.special_date_surcharge_percent = payload.special_date_surcharge_percent
    config.max_discount_amount = payload.max_discount_amount
    config.max_discount_percent = payload.max_discount_percent
    config.custom_instructions = (payload.custom_instructions or "").strip() or None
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
    if payload.ignore_personal_chats is not None:
        channel.ignore_personal_chats = payload.ignore_personal_chats
    if payload.ignored_phones is not None:
        cleaned = []
        for p in payload.ignored_phones:
            np = normalize_phone(p) or (p or "").strip()
            if np and np not in cleaned:
                cleaned.append(np)
        channel.ignored_phones = cleaned[:1000]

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
    return [
        AssistantConversationOut(
            id=row.id,
            profile_id=row.profile_id,
            profile_name=row.profile.stage_name if row.profile else None,
            channel=row.channel,
            client_phone=row.client_phone,
            client_name=row.client_name,
            status=row.status,
            paused_until=row.paused_until,
            escalation_reason=row.escalation_reason,
            extracted_data=dict(row.extracted_data or {}),
            messages=list(row.messages or []),
            last_booking_link_token=(
                row.last_booking_link.token if row.last_booking_link else None
            ),
            last_message_at=row.last_message_at,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.patch("/assistant/conversations/{conversation_id}/status", response_model=AssistantConversationOut)
def update_assistant_conversation_status(
    conversation_id: UUID,
    payload: AssistantConversationStatusUpdate,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    _assert_musician_user(current_user)
    conv = (
        db.query(AssistantConversation)
        .options(
            joinedload(AssistantConversation.profile),
            joinedload(AssistantConversation.last_booking_link),
        )
        .filter(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == current_user.id,
        )
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada.")

    conv.status = payload.status
    # Pausar o reactivar a mano desde Chivapp no vence: anula la reactivación automática de 10 minutos.
    conv.paused_until = None
    db.commit()
    db.refresh(conv)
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
        last_booking_link_token=(
            conv.last_booking_link.token if conv.last_booking_link else None
        ),
        last_message_at=conv.last_message_at,
        created_at=conv.created_at,
    )


@router.post("/assistant/conversations/{conversation_id}/block-contact", response_model=AssistantConversationOut)
def block_conversation_contact(
    conversation_id: UUID,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Agrega el teléfono de esta conversación a la lista de exclusión y pausa la IA en el chat."""
    _assert_musician_user(current_user)
    conv = (
        db.query(AssistantConversation)
        .options(
            joinedload(AssistantConversation.profile),
            joinedload(AssistantConversation.last_booking_link),
        )
        .filter(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == current_user.id,
        )
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada.")

    norm_phone = normalize_phone(conv.client_phone) if conv.client_phone else None
    if norm_phone:
        wa_channel = get_or_create_whatsapp_channel(db, current_user)
        existing = list(wa_channel.ignored_phones or [])
        norm_existing = [normalize_phone(p) or p for p in existing if p]
        if norm_phone not in norm_existing:
            norm_existing.append(norm_phone)
        wa_channel.ignored_phones = norm_existing[:1000]
        if conv.client_name and conv.client_name.strip():
            labels = dict(wa_channel.ignored_contact_labels or {})
            labels[norm_phone] = conv.client_name.strip()[:80]
            wa_channel.ignored_contact_labels = labels

    conv.status = "paused_by_musician"
    conv.paused_until = None
    conv.escalation_reason = "Contacto agregado a tu lista de números excluidos"
    db.commit()
    db.refresh(conv)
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
        last_booking_link_token=(
            conv.last_booking_link.token if conv.last_booking_link else None
        ),
        last_message_at=conv.last_message_at,
        created_at=conv.created_at,
    )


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
    if existing_conv and existing_conv.status in ("paused_by_musician", "ignored_personal"):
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


@router.post("/assistant/conversations/{conversation_id}/reply", response_model=AssistantConversationOut)
def send_manual_musician_reply(
    conversation_id: UUID,
    payload: AssistantManualReplyRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Permite al músico responder directamente desde Chivapp; si es WhatsApp, lo envía por Cloud API y pausa la IA."""
    _assert_musician_user(current_user)
    conv = (
        db.query(AssistantConversation)
        .options(
            joinedload(AssistantConversation.profile),
            joinedload(AssistantConversation.last_booking_link),
        )
        .filter(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == current_user.id,
        )
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada.")

    text_body = payload.message.strip()
    if not text_body:
        raise HTTPException(status_code=400, detail="Escribe un mensaje antes de enviar.")

    if conv.channel == "whatsapp":
        if not conv.client_phone:
            raise HTTPException(status_code=400, detail="Esta conversación no tiene un número de WhatsApp asociado.")
        wa_channel = get_or_create_whatsapp_channel(db, current_user)
        access_token = decrypt_whatsapp_token(wa_channel.access_token_encrypted)
        if not wa_channel.phone_number_id or not access_token:
            raise HTTPException(
                status_code=400,
                detail="Conecta tu canal de WhatsApp Business antes de enviar mensajes desde Chivapp.",
            )
        sent = _send_whatsapp_cloud_message(
            phone_number_id=wa_channel.phone_number_id,
            access_token=access_token,
            to_phone=_to_whatsapp_e164(conv.client_phone),
            text=text_body,
        )
        if not sent:
            raise HTTPException(
                status_code=502,
                detail="Meta WhatsApp no aceptó el envío (puede haber vencido la ventana de 24 h o el token).",
            )

    msgs = list(conv.messages or [])
    msgs.append(
        {
            "id": uuid.uuid4().hex[:12],
            "sender": "musician",
            "text": text_body,
            "media_type": "text",
            "created_at": datetime.utcnow().isoformat(),
            "booking_link_token": None,
        }
    )
    conv.messages = msgs
    pause_for_musician_takeover(conv)
    conv.last_message_at = datetime.utcnow()
    db.commit()
    db.refresh(conv)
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
        last_booking_link_token=(
            conv.last_booking_link.token if conv.last_booking_link else None
        ),
        last_message_at=conv.last_message_at,
        created_at=conv.created_at,
    )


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
        processed_results.append({"type": "partner_removed", "user_id": str(channel.user_id)})
    if channels:
        db.commit()
    logger.info("WhatsApp: Chivapp fue desvinculado de la cuenta %s (%d canal(es)).", waba_id, len(channels))


def _has_running_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _process_debounced_whatsapp_burst(combined_text: str, meta: dict[str, Any]) -> None:
    """Procesa una ráfaga agrupada de mensajes de WhatsApp en una sesión de BD independiente."""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        user_id = meta.get("user_id")
        phone_number_id = str(meta.get("phone_number_id") or "")
        from_phone = str(meta.get("from_phone") or "")
        client_name = str(meta.get("client_name") or "Cliente WhatsApp")
        access_token = meta.get("access_token")
        musician_user = db.get(User, user_id)
        if not musician_user:
            return
        turn_res = process_assistant_turn(
            db,
            user=musician_user,
            channel_type="whatsapp",
            message_text=combined_text,
            client_phone=from_phone,
            client_name=client_name,
        )
        reply_text = turn_res.get("reply")
        conversation_obj = turn_res["conversation"]
        link_obj = turn_res.get("booking_link")
        booking_link_url = turn_res.get("booking_link_url")
        if not booking_link_url and link_obj is not None:
            frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
            booking_link_url = f"{frontend_base}/p/{link_obj.token}"
        sent_ok: bool | None = None
        if reply_text and access_token:
            sent_ok = dispatch_assistant_whatsapp_reply(
                phone_number_id=phone_number_id,
                access_token=access_token,
                to_phone=from_phone,
                reply_text=reply_text,
                booking_link_url=booking_link_url,
                whatsapp_actions=turn_res.get("whatsapp_actions"),
            )
        logger.info(
            "WhatsApp ráfaga procesada: phone_number_id=%s estado=%s respuesta=%s enviada=%s",
            phone_number_id,
            conversation_obj.status,
            "sí" if reply_text else "no",
            sent_ok,
        )
    except Exception:
        logger.exception("Falló el procesamiento agrupado de mensajes de WhatsApp.")
        db.rollback()
    finally:
        db.close()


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
            msgs = list(conv.messages or [])
            msgs.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "sender": "musician",
                    "text": text_body[:4000],
                    "media_type": "text",
                    "created_at": datetime.utcnow().isoformat(),
                    "booking_link_token": None,
                }
            )
            conv.messages = msgs
            conv.last_message_at = datetime.utcnow()

    paused = False
    # Una pausa sin vencimiento (manual, anti-spam, contacto excluido) o un chat personal no se tocan.
    if channel.auto_pause_on_human_reply and (
        conv.status == "bot_active" or (conv.status == "paused_by_musician" and conv.paused_until is not None)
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

    return await run_in_threadpool(_process_meta_whatsapp_webhook, db, payload)


def _process_meta_whatsapp_webhook(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    processed_results: list[dict[str, Any]] = []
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
                    continue

                # Si el mensaje viene marcado como enviado por el mismo número del negocio, pausar bot
                if msg.get("from_me") is True:
                    # Mismo trato que un eco: lo escribió el músico desde su celular.
                    result = _handle_musician_echo(
                        db, musician_user, channel, {**msg, "to": msg.get("to") or from_phone}
                    )
                    if result:
                        processed_results.append(result)
                    continue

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
                        if access_token and _can_auto_interact_whatsapp(
                            db, musician_user, channel, from_phone
                        ):
                            _send_whatsapp_cloud_message(
                                phone_number_id=phone_number_id,
                                access_token=access_token,
                                to_phone=from_phone,
                                text="Por ahora solo puedo leer mensajes de texto. ¿Me cuentas por escrito en qué te ayudo o los datos de tu evento?",
                            )
                        processed_results.append({"type": "image_without_caption", "client_phone": from_phone})
                        continue
                elif msg_type == "interactive":
                    interactive = msg.get("interactive") or {}
                    btn_reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
                    text_body = (btn_reply.get("title") or "").strip() or None
                    if not text_body:
                        continue
                elif msg_type == "button":
                    text_body = ((msg.get("button") or {}).get("text") or "").strip() or None
                    if not text_body:
                        continue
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
                        if access_token and _can_auto_interact_whatsapp(
                            db, musician_user, channel, from_phone
                        ):
                            _send_whatsapp_cloud_message(
                                phone_number_id=phone_number_id,
                                access_token=access_token,
                                to_phone=from_phone,
                                text=AUDIO_UNAVAILABLE_REPLY,
                            )
                        processed_results.append({"type": "audio_unavailable", "client_phone": from_phone})
                        continue
                else:
                    continue

                # Marcar como leído (✓✓) y mostrar indicador "escribiendo..." solo si corresponde responder.
                wa_message_id = str(msg.get("id") or "").strip()
                if (
                    access_token
                    and wa_message_id
                    and _can_auto_interact_whatsapp(db, musician_user, channel, from_phone)
                ):
                    send_typing_indicator(
                        phone_number_id=phone_number_id,
                        access_token=access_token,
                        message_id=wa_message_id,
                    )

                # El agrupado de ráfagas programa una tarea asyncio para después de responder a Meta. Este código
                # corre en un hilo del threadpool, sin event loop: `create_task` fallaba, el cliente veía
                # "escribiendo..." y nunca recibía respuesta. Además, Cloud Run limita la CPU tras responder.
                # Solo se agrupa si de verdad hay un loop corriendo; si no, se contesta en esta misma petición.
                debounce_secs = float(getattr(settings, "WHATSAPP_DEBOUNCE_SECONDS", 0.0) or 0.0)
                if debounce_secs > 0 and not audio_b64 and text_body and _has_running_event_loop():
                    buffered_count = enqueue_whatsapp_burst(
                        key=(phone_number_id, from_phone),
                        text=text_body,
                        meta={
                            "user_id": musician_user.id,
                            "phone_number_id": phone_number_id,
                            "from_phone": from_phone,
                            "client_name": contacts_map.get(from_phone) or "Cliente WhatsApp",
                            "access_token": access_token,
                        },
                        on_flush=_process_debounced_whatsapp_burst,
                        debounce_seconds=debounce_secs,
                        max_wait_seconds=float(
                            getattr(settings, "WHATSAPP_DEBOUNCE_MAX_WAIT_SECONDS", 10.0) or 10.0
                        ),
                    )
                    processed_results.append(
                        {
                            "type": "message_buffered",
                            "client_phone": from_phone,
                            "buffered_count": buffered_count,
                        }
                    )
                    continue

                try:
                    turn_res = process_assistant_turn(
                        db,
                        user=musician_user,
                        channel_type="whatsapp",
                        message_text=text_body,
                        audio_base64=audio_b64,
                        audio_mime_type=audio_mime,
                        client_phone=from_phone,
                        client_name=contacts_map.get(from_phone) or "Cliente WhatsApp",
                    )
                except AssistantQuotaExceeded:
                    # Sin cupo para transcribir: se pide al cliente que escriba (no cuesta modelo).
                    if access_token:
                        _send_whatsapp_cloud_message(
                            phone_number_id=phone_number_id,
                            access_token=access_token,
                            to_phone=from_phone,
                            text=AUDIO_UNAVAILABLE_REPLY,
                        )
                    processed_results.append({"type": "audio_quota_exceeded", "client_phone": from_phone})
                    continue
                except Exception:
                    # Un mensaje con error no debe tumbar el webhook: Meta lo reintentaría sin parar.
                    logger.exception("Falló el procesamiento de un mensaje de WhatsApp.")
                    db.rollback()
                    continue
                reply_text = turn_res.get("reply")
                conversation_obj = turn_res["conversation"]
                link_obj = turn_res.get("booking_link")
                booking_link_url = turn_res.get("booking_link_url")
                if not booking_link_url and link_obj is not None:
                    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
                    booking_link_url = f"{frontend_base}/p/{link_obj.token}"
                sent_ok: bool | None = None
                if reply_text and access_token:
                    sent_ok = dispatch_assistant_whatsapp_reply(
                        phone_number_id=phone_number_id,
                        access_token=access_token,
                        to_phone=from_phone,
                        reply_text=reply_text,
                        booking_link_url=booking_link_url,
                        whatsapp_actions=turn_res.get("whatsapp_actions"),
                    )
                # Sin contenido del mensaje ni teléfono del cliente: solo lo necesario para saber qué pasó.
                logger.info(
                    "WhatsApp entrante procesado: phone_number_id=%s tipo=%s estado_conversacion=%s motivo=%s respuesta=%s "
                    "token=%s enviada=%s",
                    phone_number_id,
                    msg_type,
                    conversation_obj.status,
                    getattr(conversation_obj, "escalation_reason", None),
                    "sí" if reply_text else "no",
                    "sí" if access_token else "no",
                    sent_ok,
                )
                link_obj = turn_res.get("booking_link")
                processed_results.append(
                    {
                        "type": "message_processed",
                        "conversation_id": str(turn_res["conversation"].id),
                        "status": turn_res["conversation"].status,
                        "reply": reply_text,
                        "booking_link_token": link_obj.token if link_obj else None,
                    }
                )

    return {"status": "ok", "processed": processed_results}
