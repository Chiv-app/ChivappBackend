import secrets
from datetime import date, datetime, timedelta
from typing import Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, Request
from app.api.v1.endpoints.auth import (
    _issue_login,
    generate_and_send_login_otp,
    verify_login_otp_or_raise,
)
from app.services.availability_match import assert_musician_available
from app.services.musician_profiles import resolve_active_profile
from app.services.booking_contract import create_booking_contract
from app.services.booking_lifecycle import expire_stale_booking_links
from app.services.email.auth_emails import send_email_verification
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from app.api import deps
from app.core.config import settings
from app.core.limiter import get_client_ip, limiter
from app.models.booking_link import BookingLink, BookingLinkStatus
from app.models.user import User, UserRole
from app.models.musician_profile import MusicianProfile
from app.models.profile_status import ProfileStatus
from app.models.contractor_profile import ContractorProfile
from app.models.booking import Booking, BookingStatus, BookingReview
from app.models.musician_media import MusicianMedia, MediaType
from app.services.payment_guard import (
    CHARGE_IN_PROGRESS_MESSAGE,
    charge_in_progress,
    owner_can_be_replaced,
    settle_uncertain_charge,
)
from app.services.platform_payment import get_or_create_platform_payment_settings, compute_platform_fee_amount, compute_contractor_payable_total
from app.schemas.booking_link import (
    BookingLinkCreate,
    BookingLinkOut,
    BookingLinkPublicOut,
    BookingLinkCheckout,
    MusicianLinkProfile,
    BookingLinkIdentityResponse,
    BookingLinkIdentityCheck,
    BookingLinkOtpRequest,
    CancellationPolicyPublicOut,
    BookingLinkAutocompleteRequest,
    BookingLinkAutocompleteOut,
    BookingLinkProgressUpdate,
    BookingLinkProgressOut,
    BookingLinkModeSwitch,
    BookingLinkPostPaymentDetails,
)

router = APIRouter()


def _get_lima_today() -> date:
    return datetime.now(ZoneInfo("America/Lima")).date()


def _assert_musician_eligible_for_link(musician: MusicianProfile | None, *, for_owner: bool = False) -> None:
    if not musician or not musician.user:
        raise HTTPException(
            status_code=400 if for_owner else 404,
            detail="Perfil de músico no encontrado.",
        )
    if not musician.user.is_active or not musician.user.is_verified:
        raise HTTPException(
            status_code=403 if for_owner else 404,
            detail=(
                "Tu cuenta de músico debe estar activa y verificada para usar enlaces de pago."
                if for_owner
                else "El músico no está disponible para reservas."
            ),
        )
    if musician.status != ProfileStatus.published:
        raise HTTPException(
            status_code=403 if for_owner else 404,
            detail=(
                "Tu perfil de músico debe estar publicado para crear enlaces de pago."
                if for_owner
                else "El músico no está disponible para reservas."
            ),
        )


@router.post("", response_model=BookingLinkOut, include_in_schema=False)
@router.post("/", response_model=BookingLinkOut)
def create_booking_link(
    payload: BookingLinkCreate,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user)
):
    """
    Musician creates a smart payment link (contrata rápida).
    """
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Sólo los músicos pueden crear enlaces de pago.")
        
    musician_profile = resolve_active_profile(db, current_user)
    _assert_musician_eligible_for_link(musician_profile, for_owner=True)

    lima_now = datetime.now(ZoneInfo("America/Lima"))
    if payload.event_date:
        if payload.event_date < lima_now.date():
            raise HTTPException(status_code=400, detail="La fecha del evento no puede ser anterior a hoy.")
        if payload.event_date == lima_now.date() and payload.start_time and payload.start_time < lima_now.time():
            raise HTTPException(status_code=400, detail="La hora del evento ya pasó.")
        
    token = secrets.token_urlsafe(16)
    target_booking = None
    if payload.booking_id:
        target_booking = db.get(Booking, payload.booking_id)
        if not target_booking or target_booking.musician_id != musician_profile.id:
            raise HTTPException(status_code=404, detail="Reserva vinculada no encontrada.")
        allowed_statuses = (
            BookingStatus.accepted,
            BookingStatus.contract_pending,
            BookingStatus.contract_signed,
        )
        if (payload.payment_mode or "platform") == "direct":
            allowed_statuses = allowed_statuses + (BookingStatus.payment_retained,)
        if target_booking.status not in allowed_statuses:
            raise HTTPException(
                status_code=400,
                detail="No se puede crear un enlace para una reserva en este estado.",
            )

    initial_draft = {
        "payment_mode": payload.payment_mode or "platform",
        "advance_amount": (
            float(payload.advance_amount)
            if payload.advance_amount is not None and payload.advance_amount > 0
            else None
        ),
    }

    booking_link = BookingLink(
        token=token,
        musician_id=musician_profile.id,
        price=payload.price,
        event_date=payload.event_date or (target_booking.event_date if target_booking else None),
        start_time=payload.start_time or (target_booking.start_time if target_booking else None),
        end_time=payload.end_time or (target_booking.end_time if target_booking else None),
        event_type=(payload.event_type or (target_booking.event_type if target_booking else "") or "").strip() or None,
        location_address=(payload.location_address or (target_booking.location_address if target_booking else "") or "").strip() or None,
        location_city=(payload.location_city or (target_booking.location_city if target_booking else "") or "").strip() or None,
        location_reference=(payload.location_reference or (target_booking.location_reference if target_booking else "") or "").strip() or None,
        client_fullname=(payload.client_fullname or "").strip() or None,
        client_phone=(payload.client_phone or "").strip() or None,
        client_email=payload.client_email,
        client_document_number=(payload.client_document_number or "").strip() or None,
        event_description=(payload.event_description or (target_booking.event_description if target_booking else "") or "").strip() or None,
        source=(payload.source or "manual").strip() or "manual",
        booking_id=target_booking.id if target_booking else None,
        draft_data=initial_draft,
        expires_at=datetime.utcnow() + timedelta(hours=24)
    )
    
    db.add(booking_link)
    db.commit()
    db.refresh(booking_link)
    
    return booking_link


@router.post("/autocomplete", response_model=BookingLinkAutocompleteOut)
@limiter.limit(settings.RATE_LIMIT_ASSISTANT)
def autocomplete_booking_link(
    request: Request,
    payload: BookingLinkAutocompleteRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Extrae desde un audio o texto dictado por el músico los campos del formulario de Nueva Contrata."""
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Sólo los músicos pueden usar el autocompletado.")
    if not (payload.text and payload.text.strip()) and not (payload.audio_base64 and payload.audio_base64.strip()):
        raise HTTPException(status_code=400, detail="Envía un texto o una grabación de voz para autocompletar.")

    from app.services.musician_assistant import extract_booking_fields_from_text_or_audio

    from app.services.assistant_usage import AssistantQuotaExceeded

    try:
        extracted = extract_booking_fields_from_text_or_audio(
            text=payload.text,
            audio_base64=payload.audio_base64,
            audio_mime_type=payload.audio_mime_type or "audio/webm",
            usage_db=db,
            usage_user_id=current_user.id,
        )
    except AssistantQuotaExceeded:
        raise HTTPException(
            status_code=429,
            detail="Llegaste al límite mensual de audios del asistente. Escribe los datos o inténtalo el próximo mes.",
        )
    return BookingLinkAutocompleteOut(**extracted)

@router.get("/me", response_model=list[BookingLinkOut])
def get_my_booking_links(
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user)
):
    """
    List all smart payment links created by the current musician.
    """
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Sólo los músicos pueden ver sus enlaces de pago.")
        
    links = db.query(BookingLink).filter(
        BookingLink.musician.has(user_id=current_user.id)
    ).order_by(BookingLink.created_at.desc()).all()

    expire_stale_booking_links(db, links, commit=True)
    return links

@router.get("/{token}", response_model=BookingLinkPublicOut)
def get_booking_link(
    token: str,
    email: Optional[str] = Query(default=None),
    db: Session = Depends(deps.get_db),
    current_user: Optional[User] = Depends(deps.get_current_user_optional),
):
    """
    Public endpoint for a client to load the payment link details.
    """
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace de pago no encontrado.")

    _assert_musician_eligible_for_link(link.musician, for_owner=False)
        
    effective_status = link.status
    if link.expires_at and link.expires_at < datetime.utcnow():
        if effective_status == BookingLinkStatus.active:
            effective_status = BookingLinkStatus.expired

    # Si el link tiene una reserva vinculada que fue cancelada, tratar el link como expirado
    # sin mutar el estado en BD en un GET público (BUG-35).
    if link.booking_id:
        existing_booking = db.get(Booking, link.booking_id)
        if existing_booking and existing_booking.status == BookingStatus.cancelled:
            effective_status = BookingLinkStatus.expired
        elif (
            effective_status == BookingLinkStatus.completed
            and existing_booking
            and existing_booking.status
            in (
                BookingStatus.accepted,
                BookingStatus.contract_pending,
                BookingStatus.contract_signed,
            )
            and (not link.expires_at or link.expires_at >= datetime.utcnow())
        ):
            effective_status = BookingLinkStatus.active

    if effective_status == BookingLinkStatus.expired:
        raise HTTPException(status_code=400, detail="Este enlace de pago ha expirado.")
    elif effective_status == BookingLinkStatus.completed:
        raise HTTPException(status_code=400, detail="Este enlace de pago ya ha sido completado.")
    elif effective_status != BookingLinkStatus.active:
        raise HTTPException(status_code=400, detail=f"Este enlace de pago ya no está activo ({effective_status.value}).")
        
    # Extraer multimedia del músico (fotos y videos) desde MusicianMedia
    media_records = (
        db.query(MusicianMedia)
        .filter(MusicianMedia.musician_id == link.musician_id)
        .order_by(MusicianMedia.order_index.asc(), MusicianMedia.created_at.asc())
        .all()
    )
    
    gallery_images = [m.url for m in media_records if m.type == MediaType.image and m.url]
    videos = [m.url for m in media_records if m.type == MediaType.video and m.url]
    
    # Fallback to legacy fields if empty
    if not gallery_images and getattr(link.musician, "gallery_images", None):
        gallery_images = list(link.musician.gallery_images)
    
    # Ensure profile photo is first if it exists
    if link.musician.profile_image_url and link.musician.profile_image_url not in gallery_images:
        gallery_images = [link.musician.profile_image_url] + gallery_images
    elif link.musician.profile_image_url and gallery_images and gallery_images[0] != link.musician.profile_image_url:
        gallery_images = [link.musician.profile_image_url] + [u for u in gallery_images if u != link.musician.profile_image_url]

    showreel_video_url = getattr(link.musician, "showreel_video_url", None)
    
    # Merge MusicianMedia videos with legacy videos and showreel
    raw_legacy_videos = list(getattr(link.musician, "videos", [])) if getattr(link.musician, "videos", None) else []
    legacy_videos = []
    for v in raw_legacy_videos:
        if v:
            for sub_v in v.split(","):
                if sub_v.strip():
                    legacy_videos.append(sub_v.strip())
    all_videos = videos + legacy_videos
    if showreel_video_url:
        all_videos.insert(0, showreel_video_url)
        
    # Deduplicate preserving order
    videos = []
    seen_videos = set()
    for v in all_videos:
        if v and v not in seen_videos:
            videos.append(v)
            seen_videos.add(v)
        
    # Extraer reseñas completadas del músico
    reviews_query = (
        db.query(BookingReview)
        .join(Booking)
        .filter(Booking.musician_id == link.musician_id)
        .filter(BookingReview.comment.isnot(None))
        .order_by(BookingReview.created_at.desc())
        .limit(10)
        .all()
    )
    
    reviews_data = [
        {
            "guest_name": r.guest_name or (r.author.fullname if r.author else "Usuario anónimo"),
            "rating": r.rating,
            "comment": r.comment,
            "created_at": r.created_at
        }
        for r in reviews_query
    ]
        
    # Calculate platform fee for public display (0 if direct mode or 1st-booking promo)
    from app.services.platform_payment import is_contractor_eligible_for_first_booking_promo

    is_direct_mode = (link.draft_data or {}).get("payment_mode") == "direct"
    first_booking_promo_eligible = False
    normal_fee_amount: float | None = None
    if is_direct_mode:
        fee_percent_val = 0.0
        fee_amount = 0.0
        total_payable = float(link.price)
    else:
        settings_obj = get_or_create_platform_payment_settings(db)
        normal_fee_decimal = compute_platform_fee_amount(
            link.price, settings_obj.platform_fee_percent
        )
        normal_fee_amount = float(normal_fee_decimal)

        resolved_contractor_id = None
        if current_user is not None and current_user.role == UserRole.contractor:
            cp = (
                db.query(ContractorProfile.id)
                .filter(ContractorProfile.user_id == current_user.id)
                .first()
            )
            if cp:
                resolved_contractor_id = cp[0]

        lookup_email = (
            (email or "").strip()
            or (current_user.email if current_user is not None else "")
            or (link.client_email or "").strip()
            or None
        )
        if resolved_contractor_id is not None or lookup_email:
            first_booking_promo_eligible = is_contractor_eligible_for_first_booking_promo(
                db,
                contractor_id=resolved_contractor_id,
                email=None if resolved_contractor_id is not None else lookup_email,
                exclude_booking_id=link.booking_id,
            )
        else:
            # Visitante nuevo sin correo ingresado aún: se muestra el beneficio de 1ra contrata
            # y se revalida al ingresar el correo o confirmar el checkout.
            first_booking_promo_eligible = True

        if first_booking_promo_eligible:
            fee_percent_val = 0.0
            fee_amount = 0.0
            total_payable = float(link.price)
        else:
            fee_percent_val = float(settings_obj.platform_fee_percent)
            fee_amount = normal_fee_decimal
            total_payable = compute_contractor_payable_total(
                link.price, settings_obj.platform_fee_percent
            )

    from app.services.contract_pdf import (
        DEFAULT_CONTRACT_TEMPLATE_BODY,
        DEFAULT_CONTRACT_TEMPLATE_TITLE,
        apply_cancellation_policy_to_contract_html,
        build_default_contract_template_body,
    )
    from app.services.html_sanitizer import sanitize_contract_html

    raw_title = (link.musician.contract_template_title or "").strip() or DEFAULT_CONTRACT_TEMPLATE_TITLE
    raw_body = (
        apply_cancellation_policy_to_contract_html((link.musician.contract_template_body or "").strip())
        or build_default_contract_template_body()
    )

    return BookingLinkPublicOut(
        token=link.token,
        price=float(link.price),
        fee_percent=fee_percent_val,
        fee_amount=float(fee_amount),
        normal_fee_amount=normal_fee_amount,
        first_booking_promo_eligible=first_booking_promo_eligible,
        total_payable=float(total_payable),
        event_date=link.event_date,
        start_time=link.start_time,
        end_time=link.end_time,
        event_type=link.event_type,
        location_address=link.location_address,
        location_city=link.location_city,
        location_reference=link.location_reference,
        client_fullname=link.client_fullname,
        client_phone=link.client_phone,
        client_email=link.client_email,
        client_document_number=link.client_document_number,
        event_description=link.event_description,
        source=link.source or "manual",
        musician=MusicianLinkProfile(
            id=link.musician.id,
            stage_name=link.musician.stage_name,
            profile_image_url=link.musician.profile_image_url,
            portfolio_description=link.musician.portfolio_description or link.musician.bio,
            gallery_images=gallery_images,
            videos=videos,
            showreel_video_url=showreel_video_url,
            rating_avg=float(link.musician.rating_avg) if link.musician.rating_avg else None,
            rating_count=link.musician.rating_count,
            genres=link.musician.genres,
            instruments=link.musician.instruments,
            location_city=link.musician.location_city,
            reviews=reviews_data
        ),
        status=effective_status.value,
        expires_at=link.expires_at,
        cancellation_policy=CancellationPolicyPublicOut(
            full_refund_min_days=int(settings.CANCEL_FULL_REFUND_MIN_DAYS),
            partial_refund_min_days=int(settings.CANCEL_PARTIAL_REFUND_MIN_DAYS),
            partial_refund_percent=int(settings.CANCEL_PARTIAL_REFUND_PERCENT),
        ),
        contract_template_title=raw_title,
        contract_template_body=sanitize_contract_html(raw_body),
        open_count=int(link.open_count or 0),
        first_opened_at=link.first_opened_at,
        last_opened_at=link.last_opened_at,
        last_activity_at=link.last_activity_at,
        current_step=int(link.current_step or 0),
        max_step_reached=int(link.max_step_reached or 0),
        draft_data=dict(link.draft_data or {}),
    )


@router.patch("/{token}/progress", response_model=BookingLinkProgressOut)
@router.post("/{token}/progress", response_model=BookingLinkProgressOut, include_in_schema=False)
def update_booking_link_progress(
    token: str,
    payload: BookingLinkProgressUpdate,
    db: Session = Depends(deps.get_db),
):
    """
    Registra aperturas reales del link, el paso actual del cliente y auto-guarda
    (o guarda manualmente) el borrador de los campos ingresados.
    """
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace de pago no encontrado.")

    now = datetime.utcnow()
    expire_stale_booking_links(db, [link], commit=True)
    if link.status == BookingLinkStatus.expired:
        raise HTTPException(status_code=400, detail="Este enlace de pago ha expirado.")

    if payload.record_open:
        link.open_count = int(link.open_count or 0) + 1
        if not link.first_opened_at:
            link.first_opened_at = now
        link.last_opened_at = now
        if int(link.current_step or 0) == 0:
            link.current_step = 1
            link.max_step_reached = max(int(link.max_step_reached or 0), 1)

    if payload.current_step is not None:
        link.current_step = payload.current_step
        link.max_step_reached = max(int(link.max_step_reached or 0), payload.current_step)

    draft = dict(link.draft_data or {})
    draft_fields = (
        "event_date",
        "start_time",
        "end_time",
        "event_type",
        "location_address",
        "location_city",
        "location_reference",
        "event_description",
        "client_fullname",
        "client_phone",
        "client_email",
        "client_document_number",
    )
    for field_name in draft_fields:
        val = getattr(payload, field_name, None)
        if val is not None:
            cleaned = val.strip() if isinstance(val, str) else val
            draft[field_name] = cleaned or None

    if payload.has_signature is not None:
        draft["has_signature"] = bool(payload.has_signature)
    if payload.payment_modal_opened is not None:
        draft["payment_modal_opened"] = bool(payload.payment_modal_opened)
        if payload.payment_modal_opened:
            link.current_step = 4
            link.max_step_reached = max(int(link.max_step_reached or 0), 4)

    draft["updated_at"] = now.isoformat()
    link.draft_data = draft
    link.last_activity_at = now

    db.commit()
    db.refresh(link)

    return BookingLinkProgressOut(
        open_count=int(link.open_count or 0),
        first_opened_at=link.first_opened_at,
        last_opened_at=link.last_opened_at,
        last_activity_at=link.last_activity_at,
        current_step=int(link.current_step or 0),
        max_step_reached=int(link.max_step_reached or 0),
        draft_data=dict(link.draft_data or {}),
        saved_at=now,
    )


@router.post("/{token}/check-identity", response_model=BookingLinkIdentityResponse)
@limiter.limit(settings.RATE_LIMIT_LOGIN)
def check_identity(
    token: str,
    payload: BookingLinkIdentityCheck,
    request: Request,
    db: Session = Depends(deps.get_db),
    session_user: User | None = Depends(deps.get_current_user_optional),
):
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace no encontrado.")
    _assert_musician_eligible_for_link(link.musician, for_owner=False)
    expire_stale_booking_links(db, [link], commit=True)
    if link.status == BookingLinkStatus.expired:
        raise HTTPException(status_code=400, detail="Este enlace de pago ha expirado.")
    if link.status != BookingLinkStatus.active:
        raise HTTPException(status_code=400, detail="Este enlace de pago ya no está activo.")

    email = payload.email.lower().strip()
    
    # 1. Self check
    musician_user = link.musician.user
    if musician_user.email.lower() == email:
        return BookingLinkIdentityResponse(status="self", message="No puedes usar tu propia cuenta de músico para contratarte a ti mismo.")
        
    user = db.query(User).filter(func.lower(User.email) == email).first()
    if not user:
        return BookingLinkIdentityResponse(status="new")

    if session_user and session_user.id == user.id:
        return BookingLinkIdentityResponse(status="new")

    if user.is_verified or not user.password_hash:
        return BookingLinkIdentityResponse(
            status="exists_verified",
            message="Este correo ya existe. Te enviaremos un código de verificación.",
        )

    return BookingLinkIdentityResponse(
        status="exists_unverified",
        message="Este correo ya existe pero requiere contraseña.",
    )


@router.post("/{token}/send-otp")
@limiter.limit(settings.RATE_LIMIT_OTP)
def send_identity_otp(
    token: str,
    payload: BookingLinkOtpRequest,
    request: Request,
    db: Session = Depends(deps.get_db)
):
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace no encontrado.")
    _assert_musician_eligible_for_link(link.musician, for_owner=False)
    expire_stale_booking_links(db, [link], commit=True)
    if link.status == BookingLinkStatus.expired:
        raise HTTPException(status_code=400, detail="Este enlace de pago ha expirado.")
    if link.status != BookingLinkStatus.active:
        raise HTTPException(status_code=400, detail="Este enlace de pago ya no está activo.")
        
    email = payload.email.lower().strip()
    user = db.query(User).filter(func.lower(User.email) == email).first()
    
    if user and user.is_active and user.role != UserRole.admin:
        from app.models.email_log import EmailLog

        started_at = datetime.utcnow()
        generate_and_send_login_otp(db, user)
        delivery = (
            db.query(EmailLog.status)
            .filter(
                EmailLog.user_id == user.id,
                EmailLog.template_slug == "login_otp",
                EmailLog.created_at >= started_at,
            )
            .order_by(EmailLog.created_at.desc())
            .first()
        )
        if delivery is not None and delivery[0] == "failed":
            # No se promete un código que no salió. La espera entre envíos se conserva para evitar abusos.
            raise HTTPException(
                status_code=502,
                detail="No pudimos enviar el código a tu correo. Inténtalo de nuevo en un minuto.",
            )
    return {"message": "OTP enviado"}


@router.post("/{token}/checkout")
@limiter.limit(settings.RATE_LIMIT_LOGIN)
def checkout_booking_link(
    token: str,
    payload: BookingLinkCheckout,
    request: Request,
    response: Response,
    db: Session = Depends(deps.get_db),
    session_user: User | None = Depends(deps.get_current_user_optional),
):
    """
    Client submits the accordion form (Event + Info).
    This creates a real Booking and initiates payment.
    """
    # Primero la reserva y luego el enlace, en el mismo orden que la confirmación del pago.
    linked = db.query(BookingLink.booking_id).filter(BookingLink.token == token).first()
    if linked and linked[0]:
        db.get(Booking, linked[0], with_for_update=True)
    link = (
        db.query(BookingLink)
        .filter(BookingLink.token == token)
        .with_for_update()
        .first()
    )
    if not link:
        raise HTTPException(status_code=404, detail="Enlace de pago no encontrado.")

    _assert_musician_eligible_for_link(link.musician, for_owner=False)
        
    if link.expires_at and link.expires_at < datetime.utcnow():
        if link.status == BookingLinkStatus.active:
            link.status = BookingLinkStatus.expired
            db.commit()
            db.refresh(link)

    existing_booking = db.get(Booking, link.booking_id) if link.booking_id else None
    if existing_booking and existing_booking.status == BookingStatus.cancelled:
        if link.status != BookingLinkStatus.expired:
            link.status = BookingLinkStatus.expired
            db.commit()
            db.refresh(link)
    booking_is_unpaid = bool(
        existing_booking
        and existing_booking.status
        in (
            BookingStatus.accepted,
            BookingStatus.contract_pending,
            BookingStatus.contract_signed,
        )
    )
    if link.status == BookingLinkStatus.completed and booking_is_unpaid:
        if not link.expires_at or link.expires_at >= datetime.utcnow():
            link.status = BookingLinkStatus.active
            db.flush()
            
    if link.status == BookingLinkStatus.expired:
        raise HTTPException(status_code=400, detail="Este enlace de pago ha expirado.")
    elif link.status == BookingLinkStatus.completed:
        raise HTTPException(status_code=400, detail="Este enlace de pago ya ha sido completado.")
    elif link.status != BookingLinkStatus.active:
        raise HTTPException(status_code=400, detail="Este enlace de pago ya no está activo.")

    email = payload.email.lower().strip()
    if link.client_email and link.client_email.strip().lower() != email:
        raise HTTPException(
            status_code=403,
            detail="Este enlace de pago fue emitido exclusivamente para otro correo electrónico.",
        )
    is_direct_mode = (link.draft_data or {}).get("payment_mode") == "direct"
    direct_advance_amount = (link.draft_data or {}).get("advance_amount")
    is_editable_prefill = is_direct_mode or (link.source or "manual") in (
        "assistant_whatsapp",
        "whatsapp_ai",
        "assistant_simulator",
        "simulator",
        "voice_autocomplete",
        "voice_dictation",
    )
    if not is_editable_prefill:
        if link.event_date and payload.event_date != link.event_date:
            raise HTTPException(
                status_code=400,
                detail="La fecha del evento no coincide con la fijada en el enlace de pago.",
            )
        if link.start_time and payload.start_time != link.start_time:
            raise HTTPException(
                status_code=400,
                detail="La hora de inicio no coincide con la fijada en el enlace de pago.",
            )

    effective_date = payload.event_date if is_editable_prefill else (link.event_date or payload.event_date)
    effective_start = payload.start_time if is_editable_prefill else (link.start_time or payload.start_time)

    lima_now = datetime.now(ZoneInfo("America/Lima"))
    if effective_date < lima_now.date():
        raise HTTPException(status_code=400, detail="La fecha del evento no puede ser anterior a hoy.")
    if effective_date == lima_now.date() and effective_start < lima_now.time():
        raise HTTPException(status_code=400, detail="La hora del evento ya pasó.")

    # 1. Find or create the user (Contractor)
    if link.musician.user.email.lower() == email:
        raise HTTPException(
            status_code=400,
            detail="No puedes usar tu propia cuenta de músico para contratarte a ti mismo.",
        )

    from app.services.uniqueness import (
        assert_phone_unique,
        normalize_document_number,
        normalize_phone,
    )

    norm_doc = normalize_document_number(payload.document_number)
    norm_phone = normalize_phone(payload.phone)
    user = db.query(User).filter(func.lower(User.email) == email).first()

    if not user:
        if norm_phone:
            try:
                assert_phone_unique(db, norm_phone)
            except HTTPException:
                raise HTTPException(status_code=400, detail="Este celular ya está registrado a otra cuenta.")
        if norm_doc:
            existing_doc = (
                db.query(ContractorProfile)
                .filter(
                    func.upper(func.replace(func.btrim(ContractorProfile.document_number), " ", ""))
                    == norm_doc
                )
                .first()
            )
            if existing_doc:
                raise HTTPException(
                    status_code=409,
                    detail="Este número de documento ya está registrado en otra cuenta.",
                )

        user = User(
            email=email,
            fullname=payload.fullname,
            phone=norm_phone,
            role=UserRole.contractor,
            is_active=True,
            is_verified=False,
            password_hash=None,
        )
        db.add(user)
        db.flush()
        # No se envía correo de verificación aquí: si la persona nunca paga, el correo ingresado no
        # recibe nada. Al confirmarse el pago, el correo de confirmación trae el enlace que verifica.

        # SEC4-08: una cuenta recién creada sin verificar correo no bloquea el DNI
        # en el índice único de contractor_profile (se guarda en el snapshot del contrato).
        contractor = ContractorProfile(
            user_id=user.id,
            document_number=None,
        )
        db.add(contractor)
        db.flush()
    else:
        from app.core.hashing import verify_password

        if getattr(user, "is_active", True) is False:
            raise HTTPException(status_code=403, detail="Tu cuenta está desactivada.")
        if user.role != UserRole.contractor:
            raise HTTPException(
                status_code=403,
                detail="Este correo pertenece a una cuenta que no es de cliente.",
            )

        is_authenticated_same_user = bool(session_user and session_user.id == user.id)
        if not is_authenticated_same_user:
            if payload.otp:
                verify_login_otp_or_raise(db, user, payload.otp)
            elif payload.password and user.password_hash:
                if not verify_password(payload.password, user.password_hash):
                    raise HTTPException(status_code=401, detail="Contraseña incorrecta.")
            else:
                if user.is_verified or not user.password_hash:
                    raise HTTPException(
                        status_code=401,
                        detail="Este correo ya está registrado y requiere un código OTP.",
                    )
                raise HTTPException(
                    status_code=401,
                    detail="Este correo ya está en uso. Ingrese su contraseña.",
                )

        if norm_doc:
            existing_doc = (
                db.query(ContractorProfile)
                .filter(
                    func.upper(func.replace(func.btrim(ContractorProfile.document_number), " ", ""))
                    == norm_doc,
                    ContractorProfile.user_id != user.id,
                )
                .first()
            )
            if existing_doc:
                raise HTTPException(
                    status_code=409,
                    detail="Este número de documento ya está registrado en otra cuenta.",
                )

        user_is_verified = bool(user.is_verified or user.email_verified_at is not None)
        contractor_check = db.query(ContractorProfile).filter(ContractorProfile.user_id == user.id).first()
        contractor = contractor_check
        if not contractor:
            contractor = ContractorProfile(
                user_id=user.id,
                document_number=norm_doc if user_is_verified else None,
            )
            db.add(contractor)
            db.flush()
        elif norm_doc and not contractor.document_number and user_is_verified:
            contractor.document_number = norm_doc
            db.flush()

        if norm_phone:
            try:
                assert_phone_unique(db, norm_phone, exclude_user_id=user.id)
            except HTTPException:
                raise HTTPException(status_code=400, detail="Este celular ya está registrado a otra cuenta.")
            if not user.phone:
                user.phone = norm_phone
                db.flush()

    reuse_existing = False
    if existing_booking:
        existing_profile = (
            db.get(ContractorProfile, existing_booking.contractor_id)
            if existing_booking.contractor_id
            else None
        )
        existing_user = (
            db.get(User, existing_profile.user_id)
            if existing_profile and existing_profile.user_id
            else None
        )
        owner_is_replaceable = owner_can_be_replaced(db, existing_booking, existing_user)
        can_reuse_direct = (
            is_direct_mode
            and existing_booking.status == BookingStatus.payment_retained
            and (
                existing_booking.contractor_id == contractor.id
                or owner_is_replaceable
            )
        )
        if booking_is_unpaid or can_reuse_direct:
            if (
                existing_booking.contractor_id != contractor.id
                and not owner_is_replaceable
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Otra persona ya está usando este enlace para pagar. Pídele al músico un enlace nuevo.",
                )
            reuse_existing = True
        elif existing_booking.status != BookingStatus.cancelled:
            raise HTTPException(
                status_code=409,
                detail="La reserva vinculada a este enlace ya fue confirmada o está en curso.",
            )

    effective_end = payload.end_time or link.end_time

    # Lock musician row to serialize concurrent availability checks.
    db.query(MusicianProfile).filter(
        MusicianProfile.id == link.musician_id
    ).with_for_update().first()

    assert_musician_available(
        db,
        link.musician_id,
        effective_date,
        effective_start,
        end_time=effective_end,
        exclude_booking_id=existing_booking.id if reuse_existing else None,
        # Si la fecha y hora las puso el músico en el enlace, ya dijo que puede.
        respect_published_hours=(effective_date, effective_start) != (link.event_date, link.start_time),
    )

    from decimal import Decimal
    from app.services.platform_payment import sync_booking_platform_fee
    from app.services.uploads import assert_private_upload_owned, save_data_url_upload

    # Enlace de pago: se firma y se paga primero. El correo se verifica después, con el enlace de
    # acceso que trae el correo de confirmación del pago (así no hay una pausa para buscar un código).
    saved_sig_url = payload.signature_image_url
    if saved_sig_url and saved_sig_url.startswith("data:image/"):
        try:
            saved_sig_url = save_data_url_upload(
                saved_sig_url,
                private=True,
                owner_id=user.id,
                db=db,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    elif saved_sig_url:
        assert_private_upload_owned(db, saved_sig_url, user.id, "firma")
    
    effective_address = (
        (payload.location_address or "").strip()
        or (link.location_address or "").strip()
        or "Ubicación por confirmar"
    )
    effective_description = (
        payload.event_description.strip()
        if payload.event_description and payload.event_description.strip()
        else link.event_description
    )
    direct_notes = None
    if is_direct_mode and direct_advance_amount is not None and float(direct_advance_amount) > 0:
        direct_notes = f"Monto abonado: S/ {float(direct_advance_amount):.2f}"

    target_status = (
        BookingStatus.payment_retained
        if is_direct_mode
        else (BookingStatus.contract_signed if saved_sig_url else BookingStatus.contract_pending)
    )

    # 2. Reuse existing Booking or create a new Booking
    if reuse_existing:
        booking = existing_booking
        booking.contractor_id = contractor.id
        booking.event_date = effective_date
        booking.start_time = effective_start
        booking.end_time = effective_end
        booking.event_type = payload.event_type
        booking.location_address = effective_address
        booking.location_city = payload.location_city
        booking.location_reference = payload.location_reference
        booking.event_description = effective_description
        booking.price_agreed = link.price
        booking.payment_mode = "direct" if is_direct_mode else "platform"
        if direct_notes and not booking.musician_quote_notes:
            booking.musician_quote_notes = direct_notes
        booking.status = target_status
    else:
        booking = Booking(
            musician_id=link.musician_id,
            contractor_id=contractor.id,
            payment_mode="direct" if is_direct_mode else "platform",
            event_date=effective_date,
            start_time=effective_start,
            end_time=effective_end,
            event_type=payload.event_type,
            location_address=effective_address,
            location_city=payload.location_city,
            location_reference=payload.location_reference,
            event_description=effective_description,
            price_agreed=link.price,
            musician_quote_notes=direct_notes,
            status=target_status,
        )
        db.add(booking)
    if is_direct_mode:
        booking.first_booking_promo_applied = False
        booking.platform_fee_percent = Decimal("0.00")
        booking.platform_fee_amount = Decimal("0.00")
    else:
        sync_booking_platform_fee(db, booking, use_current_settings=True)
    db.flush()
    
    # 3. Link the booking to the payment link
    link.booking_id = booking.id
    if is_direct_mode:
        link.status = BookingLinkStatus.completed
    now_checkout = datetime.utcnow()
    link.last_activity_at = now_checkout
    link.current_step = 4
    link.max_step_reached = max(int(link.max_step_reached or 0), 4)
    checkout_draft = dict(link.draft_data or {})
    checkout_draft.update(
        {
            "event_date": str(effective_date),
            "start_time": str(effective_start)[:5],
            "end_time": str(effective_end)[:5] if effective_end else None,
            "event_type": payload.event_type,
            "location_address": payload.location_address,
            "location_city": payload.location_city,
            "location_reference": payload.location_reference,
            "event_description": effective_description,
            "client_fullname": payload.fullname,
            "client_email": email,
            "client_phone": norm_phone or payload.phone,
            "client_document_number": norm_doc or payload.document_number,
            "has_signature": bool(saved_sig_url),
            "payment_modal_opened": True,
            "updated_at": now_checkout.isoformat(),
        }
    )
    link.draft_data = checkout_draft
    
    # Generate contract
    db.flush()
    keep_doc_in_profile = bool(
        contractor.document_number
        and (user.is_verified or user.email_verified_at is not None)
    )
    try:
        with db.no_autoflush:
            if not keep_doc_in_profile and norm_doc:
                contractor.document_number = norm_doc
            contract = create_booking_contract(
                db, 
                booking, 
                musician=link.musician, 
                musician_user=link.musician.user, 
                contractor=contractor, 
                contractor_user=user,
                refresh_snapshot=True,
            )
            if not keep_doc_in_profile:
                contractor.document_number = None
        # Mark terms as implicitly accepted via the public checkout form checkbox
        from app.services.contract_pdf import compute_contract_body_sha256

        client_ip = get_client_ip(request) or "public_checkout"
        contract.terms_accepted = True
        contract.terms_accepted_at = datetime.utcnow()
        contract.terms_accepted_ip = client_ip
        ctx = dict(contract.context or {})
        ctx["__signed_body_sha256__"] = compute_contract_body_sha256(
            contract.title, contract.body
        )
        contract.context = ctx

        if saved_sig_url:
            contract.contractor_signature_url = saved_sig_url
        contract.contractor_signed = True
        contract.contractor_sign_timestamp = datetime.utcnow()
        contract.contractor_sign_ip = client_ip
        booking.status = (
            BookingStatus.payment_retained
            if is_direct_mode
            else BookingStatus.contract_signed
        )
        if is_direct_mode:
            contract.context = {
                **(contract.context or {}),
                "__already_paid_external__": True,
            }
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))

    if is_direct_mode:
        import logging
        from app.services.booking_notifications import notify_booking_confirmed
        from app.services.email.auth_emails import send_email_verification

        direct_musician = db.get(MusicianProfile, booking.musician_id)
        musician_user = (
            db.get(User, direct_musician.user_id) if direct_musician else None
        )
        if musician_user:
            notify_booking_confirmed(db, musician_user, str(booking.id), user)
        if user.email and user.email_verified_at is None:
            try:
                send_email_verification(db, user)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "No se pudo enviar correo de activación tras checkout directo %s: %s",
                    booking.id,
                    exc,
                )

    db.commit()
    
    # Authenticate the user implicitly so they can view the dashboard and pay
    _issue_login(response, user)
    
    return {
        "message": (
            "Reserva confirmada exitosamente"
            if is_direct_mode
            else "Reserva creada exitosamente"
        ),
        "booking_id": booking.id,
        "direct_confirmed": bool(is_direct_mode),
        "signature_image_url": saved_sig_url,
        "contract_body_sha256": (contract.context or {}).get("__signed_body_sha256__"),
    }


@router.patch("/{token}/post-payment-details")
def update_post_payment_details(
    token: str,
    payload: BookingLinkPostPaymentDetails,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Permite al contratista completar ubicación exacta y notas justo después de pagar en el checkout express."""
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link or not link.booking_id:
        raise HTTPException(status_code=404, detail="Reserva asociada al enlace no encontrada.")

    booking = db.get(Booking, link.booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada.")

    contractor_profile = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.user_id == current_user.id)
        .first()
    )
    if not contractor_profile or booking.contractor_id != contractor_profile.id:
        raise HTTPException(status_code=403, detail="No autorizado para editar esta reserva.")

    if booking.status in (BookingStatus.cancelled, BookingStatus.completed):
        raise HTTPException(status_code=400, detail="Esta reserva ya no admite cambios de ubicación.")

    if payload.location_address and payload.location_address.strip():
        booking.location_address = payload.location_address.strip()
    if payload.location_city and payload.location_city.strip():
        booking.location_city = payload.location_city.strip()
    if payload.location_reference and payload.location_reference.strip():
        booking.location_reference = payload.location_reference.strip()
    if payload.event_description is not None and payload.event_description.strip():
        booking.event_description = payload.event_description.strip()

    # Refrescar el snapshot del contrato para que el PDF refleje la dirección confirmada
    # en lugar de quedar congelado con "Ubicación por confirmar".
    from app.models.contract import Contract
    from app.services.contract_pdf import build_booking_contract_snapshot

    contract = db.query(Contract).filter(Contract.booking_id == booking.id).first()
    if contract:
        musician = db.get(MusicianProfile, booking.musician_id)
        musician_user = db.get(User, musician.user_id) if musician else None
        if musician and musician_user:
            prev_ctx = dict(contract.context or {})
            new_title, new_body, new_ctx = build_booking_contract_snapshot(
                booking,
                musician,
                musician_user,
                contractor_profile,
                current_user,
            )
            for meta_key in ("__already_paid_external__", "__signed_body_sha256__"):
                if meta_key in prev_ctx:
                    new_ctx[meta_key] = prev_ctx[meta_key]
            contract.title = new_title
            contract.body = new_body
            contract.context = new_ctx

    db.commit()
    db.refresh(booking)
    return {
        "booking_id": str(booking.id),
        "location_address": booking.location_address,
        "location_city": booking.location_city,
        "location_reference": booking.location_reference,
        "event_description": booking.event_description,
    }


@router.post("/{token}/switch-mode", response_model=BookingLinkOut)
def switch_booking_link_mode(
    token: str,
    payload: BookingLinkModeSwitch,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """
    Permite al músico cambiar un link activo entre modalidad 'platform' (con pasarela)
    y 'direct' (pago directo por fuera / 0% comisión, solo para llenar datos y firmar).
    """
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace de pago no encontrado.")
    if link.musician.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No autorizado.")
    if link.status == BookingLinkStatus.completed:
        raise HTTPException(status_code=400, detail="Este enlace ya fue completado.")

    existing_booking = db.get(Booking, link.booking_id) if link.booking_id else None
    if existing_booking:
        settle_uncertain_charge(db, existing_booking)
        existing_booking = db.get(
            Booking, link.booking_id, with_for_update=True, populate_existing=True
        )
        if existing_booking.status == BookingStatus.cancelled:
            raise HTTPException(
                status_code=400,
                detail="No se puede cambiar la modalidad de un enlace cuya reserva fue cancelada.",
            )
        if existing_booking.status not in (
            BookingStatus.accepted,
            BookingStatus.contract_pending,
            BookingStatus.contract_signed,
        ):
            raise HTTPException(
                status_code=400,
                detail="Solo puedes cambiar la modalidad antes de que la reserva sea pagada o confirmada.",
            )
        if existing_booking.payment_mode != payload.payment_mode and charge_in_progress(
            db, existing_booking
        ):
            raise HTTPException(status_code=409, detail=CHARGE_IN_PROGRESS_MESSAGE)
        from decimal import Decimal
        from app.services.platform_payment import sync_booking_platform_fee

        if payload.payment_mode == "direct":
            existing_booking.payment_mode = "direct"
            existing_booking.first_booking_promo_applied = False
            existing_booking.platform_fee_percent = Decimal("0.00")
            existing_booking.platform_fee_amount = Decimal("0.00")
        else:
            existing_booking.payment_mode = "platform"
            sync_booking_platform_fee(db, existing_booking, use_current_settings=True)

    draft = dict(link.draft_data or {})
    draft["payment_mode"] = payload.payment_mode
    if payload.advance_amount is not None:
        draft["advance_amount"] = (
            float(payload.advance_amount) if payload.advance_amount > 0 else None
        )
    link.draft_data = draft
    if link.status == BookingLinkStatus.expired or (
        link.expires_at is not None and link.expires_at < datetime.utcnow()
    ):
        link.status = BookingLinkStatus.active
        link.expires_at = datetime.utcnow() + timedelta(hours=24)
    db.commit()
    db.refresh(link)
    return link

@router.post("/{token}/reset-expiration", response_model=BookingLinkOut)
def reset_link_expiration(
    token: str,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user)
):
    """
    Musician can reset expiration time to 24h from now.
    """
    link = db.query(BookingLink).filter(BookingLink.token == token).first()
    if not link:
        raise HTTPException(status_code=404, detail="Enlace de pago no encontrado.")
        
    if link.musician.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No autorizado.")
        
    existing_booking = db.get(Booking, link.booking_id) if link.booking_id else None
    if link.status == BookingLinkStatus.completed:
        if not existing_booking or existing_booking.status not in (
            BookingStatus.cancelled,
            BookingStatus.accepted,
            BookingStatus.contract_pending,
            BookingStatus.contract_signed,
        ):
            raise HTTPException(status_code=400, detail="El enlace ya fue completado.")

    if existing_booking and existing_booking.status == BookingStatus.cancelled:
        link.booking_id = None

    link.status = BookingLinkStatus.active
    link.expires_at = datetime.utcnow() + timedelta(hours=24)
    db.commit()
    db.refresh(link)

    return link

# Trigger deployment
