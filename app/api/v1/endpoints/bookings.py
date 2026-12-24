import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

def get_lima_today() -> date:
    return datetime.now(ZoneInfo("America/Lima")).date()


from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session, joinedload, sessionmaker

from app.api import deps
from app.core.config import settings
from app.schemas.booking_link import CancellationPolicyPublicOut
from app.services.booking_lifecycle import (
    attach_booking_facts,
    booking_sort_key,
    can_requote,
    clear_quote_expiration,
    QUOTE_STAGE_STATUSES,
    expire_stale_quote_bookings,
    is_pre_event,
    needs_client_action,
    needs_musician_action,
)
from app.api.booking_helpers import (
    assert_booking_contractor_owner,
    assert_booking_musician_owner,
    assert_booking_participant,
    assert_booking_viewer,
    booking_parties_load_options,
    get_booking_or_404,
    get_contractor_profile_or_400,
    get_musician_profile_or_400,
    list_member_booking_ids,
    parse_uuid,
    resolve_member_invite_status,
    serialize_booking_out,
)
from app.api.profile_helpers import get_or_create_contractor_profile
from app.models.user import User, UserRole
from app.services.booking_state_machine import assert_can_execute_action, BookingAction
from app.models.booking import Booking, BookingStatus
from app.services.payment_guard import (
    CHARGE_IN_PROGRESS_MESSAGE,
    charge_in_progress,
    owner_can_be_replaced,
    settle_uncertain_charge,
)
from app.services.platform_payment import sync_booking_platform_fee
from app.models.contract import Contract
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.payment import Payment, PaymentStatus
from app.models.profile_status import ProfileStatus
from app.schemas.booking import (
    BookingAcceptQuote,
    BookingBatchCreate,
    BookingCreate,
    BookingDirectConfirm,
    BookingOut,
    BookingQuote,
    BookingReject,
    BookingReopenQuote,
    BookingRequestedRepertoireUpdate,
    BookingSwitchPaymentMode,
    BookingUpdate,
    MusicianBookingCreate,
    OtherProfilePendingOut,
    BookingCalendarSyncRequest,
    CancellationQuoteOut,
)
from app.services.cancellation_policy import (
    CANCELLABLE_STATUSES,
    REFUND_PENDING_APPROVAL,
    RETAINED_STATUSES,
    quote_cancellation,
    record_cancellation,
)
from app.services.availability_match import assert_musician_available
from app.services.booking_contract import create_booking_contract
from app.services.contract_pdf import compute_contract_body_sha256
from app.services.payment_evidence import (
    apply_evidence_urls,
    assert_evidence_uploads,
    normalize_evidence_urls,
)
from app.services.booking_notifications import (
    notify_admins,
    notify_booking_cancelled,
    notify_booking_confirmed,
    notify_booking_created,
    notify_booking_requested_contractor,
    notify_booking_quote_accepted,
    notify_booking_quote_updated,
    notify_booking_quoted,
    notify_booking_rejected,
    notify_booking_updated,
    notify_user,
)
from app.services.musician_booking import create_musician_booking
from app.services.musician_profiles import user_profile_ids
from app.services.uploads import upload_exists


router = APIRouter(prefix="/bookings", tags=["Bookings"])


def _get_booking_with_parties(db: Session, booking_id: str) -> Booking:
    booking = (
        db.query(Booking)
        .options(*booking_parties_load_options())
        .filter(Booking.id == parse_uuid(booking_id, "booking_id"))
        .first()
    )
    if not booking:
        raise HTTPException(status_code=404, detail="Booking no encontrado")
    return booking


def _load_musician_user(db: Session, musician: MusicianProfile) -> User:
    return db.query(User).filter(User.id == musician.user_id).first()


def _load_contractor_user(db: Session, contractor_id) -> User:
    from app.models.contractor_profile import ContractorProfile

    contractor = db.query(ContractorProfile).filter(
        ContractorProfile.id == contractor_id
    ).first()
    if not contractor:
        raise HTTPException(404, "Cliente no encontrado")
    user = db.query(User).filter(User.id == contractor.user_id).first()
    if not user:
        raise HTTPException(404, "Usuario cliente no encontrado")
    return user


@router.get("/cancellation-policy", response_model=CancellationPolicyPublicOut)
def get_public_cancellation_policy():
    """Single source of truth for the platform cancellation policy (FE4-04 / BUG4-06)."""
    return CancellationPolicyPublicOut(
        full_refund_min_days=int(settings.CANCEL_FULL_REFUND_MIN_DAYS),
        partial_refund_min_days=int(settings.CANCEL_PARTIAL_REFUND_MIN_DAYS),
        partial_refund_percent=int(settings.CANCEL_PARTIAL_REFUND_PERCENT),
    )


def _requested_end_time(payload: BookingCreate) -> time | None:
    """Hora de fin de la solicitud: la indicada o, si solo dieron la duración, inicio + duración."""
    if payload.end_time is not None or payload.duration_hours is None:
        return payload.end_time
    minutes = int(round(float(payload.duration_hours) * 60))
    if minutes <= 0 or minutes >= 24 * 60:
        return None
    return (datetime.combine(payload.event_date, payload.start_time) + timedelta(minutes=minutes)).time()


def _prepare_booking(
    payload: BookingCreate,
    current_user: User,
    db: Session,
) -> tuple[Booking, MusicianProfile]:
    """Valida y arma la solicitud de cotización sin confirmar la transacción."""
    if current_user.role != UserRole.contractor:
        raise HTTPException(403, "Solo los clientes pueden crear reservas")

    contractor = get_or_create_contractor_profile(db, current_user)
    if not current_user.is_active:
        raise HTTPException(
            status_code=403,
            detail="Tu cuenta de cliente está desactivada",
        )



    musician = (
        db.query(MusicianProfile)
        .join(User)
        .options(joinedload(MusicianProfile.user))
        .filter(
            MusicianProfile.id == payload.musician_id,
            MusicianProfile.status == ProfileStatus.published,
            User.is_verified.is_(True),
            User.is_active.is_(True),
        )
        .first()
    )

    if not musician:
        raise HTTPException(404, "Este músico no está disponible para reservas.")

    if payload.event_date < get_lima_today():
        raise HTTPException(400, "La fecha del evento no puede ser anterior a hoy")
    if (
        payload.event_date == get_lima_today()
        and payload.start_time < datetime.now(ZoneInfo("America/Lima")).time()
    ):
        raise HTTPException(400, "La hora del evento ya pasó")

    # WP-13 (BE-05): Serializar solicitudes concurrentes sobre la agenda del mismo músico.
    db.get(MusicianProfile, musician.id, with_for_update=True)
    end_time = _requested_end_time(payload)
    assert_musician_available(
        db,
        musician.id,
        payload.event_date,
        payload.start_time,
        end_time=end_time,
    )

    desc_parts: list[str] = []
    if payload.event_description and payload.event_description.strip():
        desc_parts.append(payload.event_description.strip())
    extras: list[str] = []
    if payload.guests_count is not None:
        extras.append(f"Invitados aprox.: {payload.guests_count}")
    if payload.duration_hours is not None:
        extras.append(f"Duración estimada: {payload.duration_hours} h")
    if payload.estimated_budget is not None:
        extras.append(f"Presupuesto referencial: S/ {float(payload.estimated_budget):.2f}")
    if extras:
        desc_parts.append(" | ".join(extras))
    final_description = "\n".join(desc_parts) if desc_parts else None

    booking = Booking(
        contractor_id=contractor.id,
        musician_id=payload.musician_id,
        event_date=payload.event_date,
        start_time=payload.start_time,
        end_time=end_time,
        location_address=payload.location_address or f"Por definir en {payload.location_city or 'Perú'}",
        location_city=payload.location_city,
        location_reference=payload.location_reference,
        event_type=payload.event_type,
        event_description=final_description,
        status=BookingStatus.requested,
    )

    from app.services.platform_payment import sync_booking_platform_fee
    sync_booking_platform_fee(db, booking, use_current_settings=True)
    db.add(booking)
    return booking, musician


def _notify_booking_requested(
    db: Session,
    booking: Booking,
    musician: MusicianProfile,
    current_user: User,
) -> None:
    musician_user = musician.user or _load_musician_user(db, musician)
    if musician_user:
        notify_booking_created(db, musician_user, str(booking.id))
    if current_user:
        notify_booking_requested_contractor(db, current_user, str(booking.id))


def _notify_booking_requested_bg(
    bind,
    booking_id: str,
    musician_profile_id,
    contractor_user_id,
) -> None:
    bg_session = sessionmaker(bind=bind, autocommit=False, autoflush=False)()
    try:
        musician = bg_session.get(MusicianProfile, musician_profile_id)
        contractor_user = bg_session.get(User, contractor_user_id)
        if musician:
            musician_user = musician.user or _load_musician_user(bg_session, musician)
            if musician_user:
                notify_booking_created(bg_session, musician_user, booking_id)
        if contractor_user:
            notify_booking_requested_contractor(bg_session, contractor_user, booking_id)
        bg_session.commit()
    except Exception:
        bg_session.rollback()
        logger.exception("Error sending background notifications for booking %s", booking_id)
    finally:
        bg_session.close()


@router.post("", response_model=BookingOut, status_code=201)
@router.post("/", response_model=BookingOut, status_code=201, include_in_schema=False)
def create_booking(
    payload: BookingCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking, musician = _prepare_booking(payload, current_user, db)
    db.commit()
    db.refresh(booking)
    background_tasks.add_task(
        _notify_booking_requested_bg,
        db.get_bind(),
        str(booking.id),
        musician.id,
        current_user.id,
    )
    return booking


@router.post("/batch", response_model=list[BookingOut], status_code=201)
def create_bookings_batch(
    payload: BookingBatchCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Cotización múltiple: envía la misma solicitud a varios artistas (máx. 5).

    Es todo o nada: si algún artista no puede recibir la solicitud (no existe, no está
    disponible esa fecha, etc.) no se crea ninguna y se indica cuál falló.
    """
    seen: set = set()
    unique_ids = []
    for mid in payload.musician_ids:
        if mid not in seen:
            seen.add(mid)
            unique_ids.append(mid)

    from pydantic import ValidationError

    prepared: list[tuple[Booking, MusicianProfile]] = []
    for mid in unique_ids:
        try:
            single = BookingCreate(
                musician_id=mid,
                event_date=payload.event_date,
                start_time=payload.start_time,
                end_time=payload.end_time,
                location_address=payload.location_address,
                location_city=payload.location_city,
                location_reference=payload.location_reference,
                event_type=payload.event_type,
                event_description=payload.event_description,
                guests_count=payload.guests_count,
                duration_hours=payload.duration_hours,
                estimated_budget=payload.estimated_budget,
            )
        except ValidationError as exc:
            db.rollback()
            first_msg = exc.errors()[0].get("msg", "Datos de reserva inválidos") if exc.errors() else "Datos de reserva inválidos"
            raise HTTPException(status_code=422, detail=first_msg) from exc
        try:
            prepared.append(_prepare_booking(single, current_user, db))
        except HTTPException as exc:
            db.rollback()
            failed = db.get(MusicianProfile, mid)
            name = (failed.stage_name if failed and failed.stage_name else "uno de los músicos")
            raise HTTPException(
                status_code=exc.status_code,
                detail=f"No se envió ninguna solicitud. {name}: {exc.detail}",
            ) from exc

    db.commit()
    bind = db.get_bind()
    created: list[Booking] = []
    for booking, musician in prepared:
        db.refresh(booking)
        background_tasks.add_task(
            _notify_booking_requested_bg,
            bind,
            str(booking.id),
            musician.id,
            current_user.id,
        )
        created.append(booking)
    return created


@router.post("/musician-created", response_model=BookingOut, status_code=201)
def create_booking_as_musician(
    payload: MusicianBookingCreate,
    request: Request,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """El músico crea una cotización para un cliente; el cliente la acepta, firma y paga."""
    if current_user.role != UserRole.musician:
        raise HTTPException(403, "Solo los músicos pueden crear contratas desde este flujo")

    musician = get_musician_profile_or_400(db, current_user, require_verified=True)
    booking = create_musician_booking(
        db,
        musician=musician,
        musician_user=current_user,
        payload=payload,
        sign_ip=_client_ip(request),
    )

    # Notifica al contratista (y al músico si ya está pagada) por correo y en la app.
    try:
        contractor_user = _load_contractor_user(db, booking.contractor_id)
        has_contractor_email = bool(
            contractor_user
            and contractor_user.is_active
            and contractor_user.email
            and not contractor_user.email.endswith("@guest.local")
        )
        if payload.already_paid:
            notify_booking_confirmed(
                db,
                current_user,
                str(booking.id),
                contractor_user if has_contractor_email else None,
            )
            if not has_contractor_email:
                from app.services.booking_notifications import notify_user

                notify_user(
                    db,
                    user=current_user,
                    type="booking_created_guest",
                    title="Contrata registrada para cliente sin correo",
                    message=(
                        "Registraste una contrata para un cliente sin correo electrónico. "
                        "Comparte el enlace de seguimiento por WhatsApp para que pueda ver los detalles del evento."
                    ),
                    booking_id=str(booking.id),
                    meta={
                        "contractor_phone": contractor_user.phone if contractor_user else None,
                        "requires_manual_share": True,
                    },
                )
            db.commit()
        else:
            if has_contractor_email:
                notify_booking_quoted(db, contractor_user, str(booking.id))
                db.commit()
            else:
                from app.services.booking_notifications import notify_user

                notify_user(
                    db,
                    user=current_user,
                    type="booking_created_guest",
                    title="Cotización creada para cliente sin correo",
                    message=(
                        "Creaste una contrata para un cliente sin correo electrónico. "
                        "Comparte el enlace de la reserva por WhatsApp o teléfono para que pueda firmar y pagar."
                    ),
                    booking_id=str(booking.id),
                    meta={
                        "contractor_phone": contractor_user.phone if contractor_user else None,
                        "requires_manual_share": True,
                    },
                )
                db.commit()
    except HTTPException:
        pass

    return booking


def _preview_requested_fee_percent(db: Session) -> Decimal:
    from app.services.platform_payment import get_cached_platform_fee_percent

    return get_cached_platform_fee_percent(db)


def _serialize_booking_clean(
    db: Session,
    booking: Booking,
    *,
    viewer_role: str = "owner",
    member_invite_status: str | None = None,
    requested_fee_percent: Decimal | None = None,
    viewer_user: User | None = None,
) -> BookingOut:
    out = serialize_booking_out(
        booking,
        viewer_role=viewer_role,
        member_invite_status=member_invite_status,
        viewer_user=viewer_user,
    )
    if viewer_role == "member":
        # El integrante no ve precios ni comisión: no se recalcula nada para él.
        return out
    is_requested = getattr(booking, "status", None) == BookingStatus.requested
    is_payable_unpaid = getattr(booking, "status", None) in (
        BookingStatus.requested,
        BookingStatus.accepted,
        BookingStatus.contract_pending,
        BookingStatus.contract_signed,
    )
    if getattr(booking, "first_booking_promo_applied", False):
        if is_payable_unpaid and booking.contractor_id is not None:
            from app.services.platform_payment import (
                compute_platform_fee_amount,
                is_contractor_eligible_for_first_booking_promo,
            )

            still_eligible = is_contractor_eligible_for_first_booking_promo(
                db,
                contractor_id=booking.contractor_id,
                exclude_booking_id=booking.id,
            )
            if not still_eligible:
                pct = (
                    requested_fee_percent
                    if requested_fee_percent is not None
                    else _preview_requested_fee_percent(db)
                )
                amt = (
                    compute_platform_fee_amount(Decimal(str(booking.price_agreed)), pct)
                    if booking.price_agreed is not None and not is_requested
                    else None
                )
                return out.model_copy(
                    update={
                        "first_booking_promo_applied": False,
                        "platform_fee_percent": pct,
                        "platform_fee_amount": amt,
                    }
                )
        return out.model_copy(
            update={
                "first_booking_promo_applied": True,
                "platform_fee_percent": Decimal("0.00"),
                "platform_fee_amount": Decimal("0.00")
                if booking.price_agreed is not None and not is_requested
                else None,
            }
        )

    if getattr(booking, "payment_mode", "platform") == "direct":
        return out.model_copy(
            update={
                "first_booking_promo_applied": False,
                "platform_fee_percent": Decimal("0.00"),
                "platform_fee_amount": Decimal("0.00")
                if booking.price_agreed is not None
                else None,
            }
        )

    if is_requested or out.platform_fee_percent is None:
        pct = (
            Decimal(str(booking.platform_fee_percent))
            if booking.platform_fee_percent is not None
            else (
                requested_fee_percent
                if requested_fee_percent is not None
                else _preview_requested_fee_percent(db)
            )
        )
        amt = out.platform_fee_amount
        if is_requested or booking.price_agreed is None:
            amt = None
        elif amt is None:
            from app.services.platform_payment import compute_platform_fee_amount

            amt = compute_platform_fee_amount(Decimal(str(booking.price_agreed)), pct)
        out = out.model_copy(update={"platform_fee_percent": pct, "platform_fee_amount": amt})
    return out


@router.get("/first-booking-promo")
def get_first_booking_promo_status(
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    """Indica si el contratista autenticado califica para 0% de comisión en su 1ra contrata."""
    from app.services.platform_payment import (
        get_cached_platform_fee_percent,
        is_contractor_eligible_for_first_booking_promo,
    )

    normal_pct = float(get_cached_platform_fee_percent(db))
    if current_user.role != UserRole.contractor:
        return {"eligible": False, "normal_fee_percent": normal_pct}

    contractor = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.user_id == current_user.id)
        .first()
    )
    if not contractor:
        return {"eligible": True, "normal_fee_percent": normal_pct}

    eligible = is_contractor_eligible_for_first_booking_promo(
        db, contractor_id=contractor.id
    )
    return {"eligible": eligible, "normal_fee_percent": normal_pct}


@router.get("", response_model=list[BookingOut])
@router.get("/", response_model=list[BookingOut], include_in_schema=False)
def list_bookings(
    response: Response,
    skip: int = Query(default=0, ge=0),
    limit: int | None = Query(default=None, ge=1, le=200),
    status_filter: BookingStatus | None = Query(default=None, alias="status"),
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role == UserRole.contractor:
        contractor = get_contractor_profile_or_400(db, current_user)
        stale_candidates = (
            db.query(Booking)
            .filter(
                Booking.contractor_id == contractor.id,
                # También las propuestas de nueva fecha sin respuesta.
                Booking.status.in_([*QUOTE_STAGE_STATUSES, BookingStatus.change_pending]),
            )
            .all()
        )
        expire_stale_quote_bookings(db, stale_candidates)

        q = (
            db.query(Booking)
            .options(*booking_parties_load_options())
            .filter(Booking.contractor_id == contractor.id)
        )
        if status_filter is not None:
            q = q.filter(Booking.status == status_filter)
        # Orden: por atender, próximas, pasadas y canceladas. Depende de pagos, reclamos y calificaciones,
        # así que se ordenan las reservas de este cliente y se corta la página después.
        bookings = q.all()
        response.headers["X-Total-Count"] = str(len(bookings))
        attach_booking_facts(db, bookings)
        bookings.sort(key=lambda b: booking_sort_key(b, needs_client_action(b)))
        bookings = bookings[skip : skip + limit if limit is not None else None]
        fee_pct = (
            _preview_requested_fee_percent(db)
            if any(
                getattr(b, "status", None) == BookingStatus.requested
                or b.platform_fee_percent is None
                for b in bookings
            )
            else None
        )
        return [
            _serialize_booking_clean(
                db, b, viewer_role="owner", requested_fee_percent=fee_pct, viewer_user=current_user
            )
            for b in bookings
        ]

    if current_user.role == UserRole.musician:
        active_profile = get_musician_profile_or_400(db, current_user)
        # Solo las reservas del perfil activo. Lo pendiente en otros perfiles se avisa con
        # GET /bookings/other-profiles-pending y cada reserva sigue abriendo por su enlace.
        owned = (
            db.query(Booking)
            .options(*booking_parties_load_options())
            .filter(Booking.musician_id == active_profile.id)
            .all()
        )
        expire_stale_quote_bookings(db, owned)
        attach_booking_facts(db, owned)
        # Las propias de otro perfil no se cuelan como «integrante».
        owned_ids = {
            row[0]
            for row in db.query(Booking.id)
            .filter(Booking.musician_id.in_(user_profile_ids(db, current_user)))
            .all()
        }

        member_ids = list_member_booking_ids(db, current_user)
        member_only_ids = [bid for bid in member_ids if bid not in owned_ids]
        member_bookings: list[Booking] = []
        if member_only_ids:
            member_bookings = (
                db.query(Booking)
                .options(*booking_parties_load_options())
                .filter(Booking.id.in_(member_only_ids))
                .all()
            )

        fee_pct = (
            _preview_requested_fee_percent(db)
            if any(
                getattr(b, "status", None) == BookingStatus.requested
                or b.platform_fee_percent is None
                for b in owned
            )
            else None
        )
        results = [
            _serialize_booking_clean(
                db, b, viewer_role="owner", requested_fee_percent=fee_pct, viewer_user=current_user
            )
            for b in owned
        ] + [
            serialize_booking_out(
                b,
                viewer_role="member",
                member_invite_status=resolve_member_invite_status(
                    db, b, current_user
                ),
                viewer_user=current_user,
            )
            for b in member_bookings
        ]
        results.sort(key=lambda row: booking_sort_key(row, row.needs_musician_action))
        return results

    return []


@router.get("/other-profiles-pending", response_model=list[OtherProfilePendingOut])
def list_other_profiles_pending(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Cuántas reservas por atender hay en los otros perfiles de la misma persona."""
    if current_user.role != UserRole.musician:
        return []
    active_profile = get_musician_profile_or_400(db, current_user)
    other_ids = [pid for pid in user_profile_ids(db, current_user) if pid != active_profile.id]
    if not other_ids:
        return []
    bookings = (
        db.query(Booking)
        .options(joinedload(Booking.musician))
        .filter(
            Booking.musician_id.in_(other_ids),
            Booking.status != BookingStatus.cancelled,
        )
        .all()
    )
    expire_stale_quote_bookings(db, bookings)
    attach_booking_facts(db, bookings)
    grouped: dict = {}
    for booking in bookings:
        if needs_musician_action(booking):
            grouped.setdefault(booking.musician_id, []).append(booking)
    result = []
    for profile_id, rows in grouped.items():
        rows.sort(key=lambda b: booking_sort_key(b, True))
        result.append(
            OtherProfilePendingOut(
                profile_id=profile_id,
                profile_name=rows[0].musician.stage_name or "Otro perfil",
                pending_count=len(rows),
                booking_id=rows[0].id,
            )
        )
    result.sort(key=lambda row: row.profile_name.lower())
    return result


@router.get("/{booking_id}", response_model=BookingOut)
def get_booking(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = _get_booking_with_parties(db, booking_id)
    viewer_role = assert_booking_viewer(db, booking, current_user)
    expire_stale_quote_bookings(db, [booking])
    attach_booking_facts(db, [booking])
    invite_status = (
        resolve_member_invite_status(db, booking, current_user)
        if viewer_role == "member"
        else None
    )
    return _serialize_booking_clean(
        db,
        booking,
        viewer_role=viewer_role,
        member_invite_status=invite_status,
        viewer_user=current_user,
    )


@router.put("/{booking_id}", response_model=BookingOut)
def update_booking(
    booking_id: str,
    payload: BookingUpdate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    assert_can_execute_action(booking, BookingAction.UPDATE_REQUEST, current_user)

    update_data = {
        k: v
        for k, v in payload.model_dump(exclude_unset=True).items()
        if v is not None or k in ("end_time", "location_reference", "event_description")
    }
    if "event_date" in update_data and update_data["event_date"] < get_lima_today():
        raise HTTPException(400, "La fecha del evento no puede ser anterior a hoy")

    for field, value in update_data.items():
        setattr(booking, field, value)

    if booking.end_time is not None and booking.end_time == booking.start_time:
        raise HTTPException(400, "La hora de fin no puede ser igual a la hora de inicio")
    if (
        any(k in update_data for k in ("event_date", "start_time"))
        and booking.event_date == get_lima_today()
        and booking.start_time < datetime.now(ZoneInfo("America/Lima")).time()
    ):
        raise HTTPException(400, "La hora del evento ya pasó")

    if any(k in update_data for k in ("event_date", "start_time", "end_time")):
        assert_musician_available(
            db,
            booking.musician_id,
            booking.event_date,
            booking.start_time,
            end_time=booking.end_time,
            exclude_booking_id=booking.id,
        )

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    if musician:
        musician_user = _load_musician_user(db, musician)
        if musician_user:
            notify_booking_updated(db, musician_user, str(booking.id))

    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/reject", response_model=BookingOut)
def reject_booking(
    booking_id: str,
    payload: BookingReject,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)

    assert_can_execute_action(booking, BookingAction.REJECT_REQUEST, current_user)

    booking.status = BookingStatus.cancelled
    booking.cancelled_by = "musician"
    booking.rejection_reason = payload.rejection_reason or "Solicitud rechazada por el músico"

    from app.models.booking_link import BookingLink, BookingLinkStatus

    for bl in db.query(BookingLink).filter(BookingLink.booking_id == booking.id).all():
        if bl.status != BookingLinkStatus.completed:
            bl.status = BookingLinkStatus.expired

    contractor_user = _load_contractor_user(db, booking.contractor_id)
    notify_booking_rejected(
        db,
        contractor_user,
        str(booking.id),
        by_role="musician",
    )

    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/quote", response_model=BookingOut)
def quote_booking(
    booking_id: str,
    payload: BookingQuote,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    musician = assert_booking_musician_owner(db, booking, current_user)

    assert_can_execute_action(booking, BookingAction.QUOTE, current_user)

    # WP-13 (BE-05): Bloquear fila del perfil del músico antes de verificar disponibilidad.
    db.get(MusicianProfile, booking.musician_id, with_for_update=True)
    assert_musician_available(
        db,
        booking.musician_id,
        booking.event_date,
        booking.start_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
        respect_published_hours=False,
    )

    is_update = booking.status == BookingStatus.accepted

    if not musician.contract_template_body or len(musician.contract_template_body.strip()) < 50:
        from app.services.contract_pdf import (
            DEFAULT_CONTRACT_TEMPLATE_BODY,
            DEFAULT_CONTRACT_TEMPLATE_TITLE,
        )

        if not musician.contract_template_title:
            musician.contract_template_title = DEFAULT_CONTRACT_TEMPLATE_TITLE
        musician.contract_template_body = DEFAULT_CONTRACT_TEMPLATE_BODY

    booking.price_agreed = payload.price_agreed
    booking.musician_quote_notes = payload.musician_quote_notes
    booking.quoted_at = datetime.utcnow()
    booking.status = BookingStatus.accepted

    from app.services.platform_payment import sync_booking_platform_fee

    if payload.payment_mode == "direct":
        booking.payment_mode = "direct"
        booking.first_booking_promo_applied = False
        booking.platform_fee_percent = Decimal("0.00")
        booking.platform_fee_amount = Decimal("0.00")
    else:
        booking.payment_mode = "platform"
        sync_booking_platform_fee(db, booking, use_current_settings=True)

    if payload.location_address:
        booking.location_address = payload.location_address
    if payload.location_city:
        booking.location_city = payload.location_city
    if payload.location_reference:
        booking.location_reference = payload.location_reference

    existing_contract = (
        db.query(Contract).filter(Contract.booking_id == booking.id).first()
    )
    if existing_contract and not existing_contract.contractor_signed:
        db.delete(existing_contract)
        db.flush()

    contractor_user = _load_contractor_user(db, booking.contractor_id)
    musician_user = _load_musician_user(db, musician)
    contractor_profile = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.id == booking.contractor_id)
        .first()
    )
    if musician_user and contractor_profile and contractor_user:
        try:
            create_booking_contract(
                db,
                booking,
                musician=musician,
                musician_user=musician_user,
                contractor=contractor_profile,
                contractor_user=contractor_user,
            )
            booking.status = BookingStatus.accepted
        except ValueError:
            booking.status = BookingStatus.accepted
    if is_update:
        notify_booking_quote_updated(db, contractor_user, str(booking.id))
    else:
        notify_booking_quoted(db, contractor_user, str(booking.id))

    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/switch-payment-mode", response_model=BookingOut)
def switch_booking_payment_mode(
    booking_id: str,
    payload: BookingSwitchPaymentMode,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Permite al músico cambiar una reserva aún no pagada entre cobro por Chivapp y pago por otra vía (0% comisión)."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)

    settle_uncertain_charge(db, booking)
    booking = db.get(Booking, booking.id, with_for_update=True, populate_existing=True)

    if booking.status not in (
        BookingStatus.accepted,
        BookingStatus.contract_pending,
        BookingStatus.contract_signed,
    ):
        raise HTTPException(
            status_code=400,
            detail="Solo puedes cambiar la modalidad de pago antes de que la reserva sea pagada o confirmada.",
        )
    if booking.payment_mode != payload.payment_mode and charge_in_progress(db, booking):
        raise HTTPException(status_code=409, detail=CHARGE_IN_PROGRESS_MESSAGE)

    if payload.payment_mode == "direct":
        booking.payment_mode = "direct"
        booking.first_booking_promo_applied = False
        booking.platform_fee_percent = Decimal("0.00")
        booking.platform_fee_amount = Decimal("0.00")
    else:
        booking.payment_mode = "platform"
        sync_booking_platform_fee(db, booking, use_current_settings=True)

    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/confirm-direct", response_model=BookingOut)
def confirm_direct_booking(
    booking_id: str,
    payload: BookingDirectConfirm,
    request: Request,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Permite al contratista completar datos restantes y firmar una reserva en modalidad de pago por otra vía (sin Mercado Pago)."""
    from app.core.limiter import get_client_ip
    from app.models.booking_link import BookingLink, BookingLinkStatus
    from app.services.availability_match import assert_musician_available
    from app.services.uploads import assert_private_upload_owned, save_data_url_upload

    booking_uuid = parse_uuid(booking_id)
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_uuid)
        .with_for_update()
        .first()
    )
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada.")
    contractor = assert_booking_contractor_owner(db, booking, current_user)

    expire_stale_quote_bookings(db, [booking], commit=True)
    if booking.status == BookingStatus.cancelled:
        raise HTTPException(
            status_code=400,
            detail="Esta cotización venció. Pide al músico que vuelva a cotizar.",
        )

    if booking.status not in (
        BookingStatus.accepted,
        BookingStatus.contract_pending,
        BookingStatus.contract_signed,
    ):
        raise HTTPException(
            status_code=400,
            detail="Esta reserva no está pendiente de confirmación directa.",
        )

    if not is_pre_event(booking):
        raise HTTPException(
            status_code=400,
            detail="No puedes confirmar una reserva cuya fecha y hora ya pasaron.",
        )

    is_direct_mode = getattr(booking, "payment_mode", "platform") == "direct"
    if not is_direct_mode:
        raise HTTPException(
            status_code=400,
            detail="Esta reserva requiere pago en plataforma. El músico debe habilitar pago por otra vía primero.",
        )

    if not payload.accept_terms:
        raise HTTPException(
            status_code=400,
            detail="Debes aceptar el contrato digital para confirmar la reserva.",
        )

    # Persistir lo que ya tenía la reserva y completar únicamente los datos restantes provistos.
    if payload.location_address and payload.location_address.strip():
        booking.location_address = payload.location_address.strip()
    if payload.location_city and payload.location_city.strip():
        booking.location_city = payload.location_city.strip()
    if payload.location_reference and payload.location_reference.strip():
        booking.location_reference = payload.location_reference.strip()
    if payload.event_description is not None and payload.event_description.strip():
        booking.event_description = payload.event_description.strip()

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .with_for_update()
        .first()
    )
    if not musician:
        raise HTTPException(404, "Músico no encontrado")

    assert_musician_available(
        db,
        musician.id,
        booking.event_date,
        booking.start_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
        respect_published_hours=False,
    )

    saved_sig_url = (
        payload.signature_image_url.strip()
        if payload.signature_image_url and payload.signature_image_url.strip()
        else None
    )
    if saved_sig_url and saved_sig_url.startswith("data:image/"):
        try:
            saved_sig_url = save_data_url_upload(
                saved_sig_url,
                private=True,
                owner_id=current_user.id,
                db=db,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    elif saved_sig_url:
        assert_private_upload_owned(db, saved_sig_url, current_user.id, "firma")

    musician_user = _load_musician_user(db, musician)

    contract = db.query(Contract).filter(Contract.booking_id == booking.id).first()
    if not contract and musician_user:
        contract = create_booking_contract(
            db,
            booking,
            musician=musician,
            musician_user=musician_user,
            contractor=contractor,
            contractor_user=current_user,
        )
        db.flush()
    elif contract and musician_user:
        from app.services.contract_pdf import build_booking_contract_snapshot

        new_title, new_body, new_ctx = build_booking_contract_snapshot(
            booking,
            musician,
            musician_user,
            contractor,
            current_user,
        )
        contract.title = new_title
        contract.body = new_body
        contract.context = {**(contract.context or {}), **new_ctx}

    if contract:
        from app.services.contract_pdf import compute_contract_body_sha256

        expected_sha = compute_contract_body_sha256(contract.title, contract.body)
        provided_sha = (payload.contract_body_sha256 or "").strip().lower()
        if provided_sha and provided_sha != expected_sha:
            raise HTTPException(
                status_code=409,
                detail="El contrato cambió mientras lo revisabas. Recarga y vuelve a confirmar.",
            )

        now_utc = datetime.utcnow()
        client_ip = get_client_ip(request)
        contract.contractor_signed = True
        if saved_sig_url:
            contract.contractor_signature_url = saved_sig_url
        contract.contractor_sign_timestamp = now_utc
        contract.terms_accepted = True
        contract.terms_accepted_at = now_utc
        if client_ip:
            contract.contractor_sign_ip = client_ip
            contract.terms_accepted_ip = client_ip
        ctx = dict(contract.context or {})
        ctx["__already_paid_external__"] = True
        ctx["__signed_body_sha256__"] = expected_sha
        contract.context = ctx

    booking.status = BookingStatus.payment_retained

    for bl in (
        db.query(BookingLink)
        .filter(
            BookingLink.booking_id == booking.id,
            BookingLink.status == BookingLinkStatus.active,
        )
        .all()
    ):
        bl.status = BookingLinkStatus.completed

    from app.services.booking_notifications import (
        mark_booking_notifications_read,
        notify_booking_confirmed,
    )

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
    if musician_user:
        notify_booking_confirmed(db, musician_user, str(booking.id), current_user)

    db.commit()
    db.refresh(booking)
    return booking


def _lock_unpaid_quote(db: Session, booking: Booking) -> None:
    """Con un cobro en curso el cliente no rechaza ni edita: el pago podría aprobarse en ese momento."""
    settle_uncertain_charge(db, booking)
    db.refresh(booking, with_for_update=True)
    if booking.status in QUOTE_STAGE_STATUSES and charge_in_progress(db, booking):
        raise HTTPException(409, CHARGE_IN_PROGRESS_MESSAGE)


@router.post("/{booking_id}/reject-quote", response_model=BookingOut)
def reject_quote(
    booking_id: str,
    payload: BookingReject,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    _lock_unpaid_quote(db, booking)
    assert_can_execute_action(booking, BookingAction.REJECT_QUOTE, current_user)

    booking.status = BookingStatus.cancelled
    booking.cancelled_by = "contractor"
    booking.rejection_reason = payload.rejection_reason or "Cotización rechazada por el cliente"

    from app.models.booking_link import BookingLink, BookingLinkStatus

    for bl in db.query(BookingLink).filter(BookingLink.booking_id == booking.id).all():
        if bl.status != BookingLinkStatus.completed:
            bl.status = BookingLinkStatus.expired

    musician = db.query(MusicianProfile).filter(
        MusicianProfile.id == booking.musician_id
    ).first()
    if musician:
        musician_user = _load_musician_user(db, musician)
        if musician_user:
            notify_booking_rejected(
                db,
                musician_user,
                str(booking.id),
                by_role="contractor",
            )

    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/accept-quote", response_model=BookingOut)
def accept_quote(
    booking_id: str,
    payload: BookingAcceptQuote | None = None,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    contractor = assert_booking_contractor_owner(db, booking, current_user)

    if expire_stale_quote_bookings(db, [booking]):
        raise HTTPException(
            status_code=400,
            detail="Esta cotización venció porque pasó su plazo o la fecha del evento. La reserva se canceló automáticamente.",
        )

    assert_can_execute_action(booking, BookingAction.ACCEPT_QUOTE, current_user)
    if not is_pre_event(booking):
        raise HTTPException(
            status_code=400,
            detail="No puedes aceptar la cotización porque la fecha u hora del evento ya pasó.",
        )

    # WP-13 (BE-05): Bloquear fila del perfil del músico antes de verificar disponibilidad.
    db.get(MusicianProfile, booking.musician_id, with_for_update=True)
    assert_musician_available(
        db,
        booking.musician_id,
        booking.event_date,
        booking.start_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
        respect_published_hours=False,
    )

    musician = db.query(MusicianProfile).filter(
        MusicianProfile.id == booking.musician_id
    ).first()
    if not musician:
        raise HTTPException(404, "Músico no encontrado")

    musician_user = _load_musician_user(db, musician)
    contractor_user = current_user
    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)

    try:
        contract = create_booking_contract(
            db,
            booking,
            musician,
            musician_user,
            contractor,
            contractor_user,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    expected_hash = compute_contract_body_sha256(contract.title, contract.body)
    if not payload or not payload.contract_body_sha256 or not payload.contract_body_sha256.strip():
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail="contract_body_sha256 es obligatorio para aceptar la cotización y el contrato.",
        )
    if payload.contract_body_sha256.strip().lower() != expected_hash.lower():
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="El contenido del contrato cambió desde que lo leíste. Recarga la página antes de aceptar.",
        )
    new_ctx = dict(contract.context or {})
    if new_ctx.get("__musician_created_unaccepted__"):
        from app.services.contract_pdf import build_booking_contract_snapshot

        _, _, real_ctx = build_booking_contract_snapshot(
            booking,
            musician,
            musician_user,
            contractor,
            contractor_user,
        )
        new_ctx.update(real_ctx)
        new_ctx.pop("__musician_created_unaccepted__", None)
    new_ctx["__signed_body_sha256__"] = expected_hash
    contract.context = new_ctx

    notify_booking_quote_accepted(db, musician_user, str(booking.id))

    db.commit()
    db.refresh(booking)
    return booking


def _musician_repertoire_titles(musician: MusicianProfile) -> set[str]:
    titles: set[str] = set()
    for song in musician.songs or []:
        if song and str(song).strip():
            titles.add(str(song).strip())
    for item in musician.repertoire or []:
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
            if title:
                titles.add(title)
        elif item:
            titles.add(str(item).strip())
    return titles


def _normalize_other_title(title: str) -> str | None:
    """Permite temas especiales con prefijo 'Otros:'."""
    raw = (title or "").strip()
    if not raw.lower().startswith("otros:"):
        return None
    custom = raw.split(":", 1)[-1].strip()
    if not custom:
        return None
    return f"Otros: {custom[:140]}"


def _set_requested_repertoire(
    booking: Booking,
    musician: MusicianProfile,
    titles: list[str],
) -> None:
    allowed = _musician_repertoire_titles(musician)
    cleaned: list[str] = []
    seen: set[str] = set()
    for title in titles:
        normalized_other = _normalize_other_title(title)
        if normalized_other:
            value = normalized_other
        elif title in allowed:
            value = title
        else:
            continue
        if value in seen:
            continue
        seen.add(value)
        cleaned.append(value)
    booking.requested_repertoire = cleaned


@router.put("/{booking_id}/requested-repertoire", response_model=BookingOut)
def update_requested_repertoire(
    booking_id: str,
    payload: BookingRequestedRepertoireUpdate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """El cliente elige temas del repertorio cuando quiera, hasta la hora del show."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    if booking.status not in (
        BookingStatus.accepted,
        BookingStatus.contract_pending,
        BookingStatus.contract_signed,
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
    ) or not is_pre_event(booking):
        raise HTTPException(
            status_code=400,
            detail="Solo puedes elegir canciones antes de la hora del show.",
        )

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    if not musician:
        raise HTTPException(404, "Músico no encontrado")

    _set_requested_repertoire(booking, musician, payload.requested_repertoire)
    musician_user = _load_musician_user(db, musician)
    if musician_user and booking.status in (
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
    ):
        notify_user(
            db,
            user=musician_user,
            type="booking_updated",
            title="Canciones elegidas",
            message="El cliente eligió las canciones para el show. Revísalas en la reserva.",
            booking_id=str(booking.id),
        )
    db.commit()
    db.refresh(booking)
    return booking


def _reset_to_requested(db: Session, booking: Booking) -> None:
    """Vuelve a «solicitud»: sin precio ni contrato, lista para una cotización nueva."""
    contract = db.query(Contract).filter(Contract.booking_id == booking.id).first()
    if contract:
        db.delete(contract)
    booking.price_agreed = None
    booking.payment_mode = "platform"
    sync_booking_platform_fee(db, booking, use_current_settings=True)
    booking.musician_quote_notes = None
    booking.quoted_at = None
    booking.status = BookingStatus.requested


@router.post("/{booking_id}/requote", response_model=BookingOut)
def requote_expired_booking(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """«Volver a cotizar»: reabre una reserva cuya cotización venció sola, con los mismos datos."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    db.refresh(booking, with_for_update=True)
    if booking.status == BookingStatus.requested:
        # La otra parte ya la reabrió.
        return booking
    if not can_requote(booking):
        raise HTTPException(
            400,
            "Solo se puede volver a cotizar una cotización vencida cuya fecha de show aún no llega.",
        )
    musician = db.get(MusicianProfile, booking.musician_id, with_for_update=True)
    if not musician:
        raise HTTPException(404, "Músico no encontrado")
    musician_user = _load_musician_user(db, musician)
    if current_user.role == UserRole.contractor and (
        musician.status != ProfileStatus.published or not musician_user or not musician_user.is_active
    ):
        raise HTTPException(400, "Este músico no está disponible para reservas.")
    assert_musician_available(
        db,
        booking.musician_id,
        booking.event_date,
        booking.start_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
        respect_published_hours=False,
    )
    _reset_to_requested(db, booking)
    clear_quote_expiration(booking)
    if current_user.role == UserRole.contractor and musician_user:
        notify_user(
            db,
            user=musician_user,
            type="booking_requested",
            title="Te piden volver a cotizar",
            message="La cotización anterior venció y el cliente sigue interesado. Envíale un precio nuevo.",
            booking_id=str(booking.id),
        )
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/reopen-quote", response_model=BookingOut)
def reopen_quote(
    booking_id: str,
    payload: BookingReopenQuote,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Edita la solicitud y vuelve a cotización (borra contrato/precio)."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    _lock_unpaid_quote(db, booking)
    assert_can_execute_action(booking, BookingAction.REOPEN_QUOTE, current_user)

    data = {
        k: v
        for k, v in payload.model_dump(exclude_unset=True).items()
        if v is not None or k in ("end_time", "location_reference", "event_description", "requested_repertoire")
    }
    repertoire = data.pop("requested_repertoire", None)
    for field, value in data.items():
        setattr(booking, field, value)

    if booking.event_date < get_lima_today():
        raise HTTPException(400, "La fecha del evento no puede ser anterior a hoy")
    if booking.end_time is not None and booking.end_time == booking.start_time:
        raise HTTPException(400, "La hora de fin no puede ser igual a la hora de inicio")
    if (
        booking.event_date == get_lima_today()
        and booking.start_time < datetime.now(ZoneInfo("America/Lima")).time()
    ):
        raise HTTPException(400, "La hora del evento ya pasó")

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    if repertoire is not None and musician:
        _set_requested_repertoire(booking, musician, repertoire)

    assert_musician_available(
        db,
        booking.musician_id,
        booking.event_date,
        booking.start_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
    )

    _reset_to_requested(db, booking)

    if musician:
        musician_user = _load_musician_user(db, musician)
        if musician_user:
            notify_booking_updated(db, musician_user, str(booking.id))

    db.commit()
    db.refresh(booking)
    return booking


def _client_ip(request: Request, fallback: str | None = None) -> str:
    from app.core.limiter import get_client_ip

    return get_client_ip(request) or fallback or "unknown"


def _assert_upload_exists(upload_url: str, label: str) -> None:
    if not upload_exists(upload_url):
        raise HTTPException(
            status_code=400,
            detail=f"No se encontró el archivo de {label}. Vuelve a subirlo.",
        )


@router.get("/{booking_id}/cancellation-quote", response_model=CancellationQuoteOut)
def get_cancellation_quote(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    cancelled_by = "musician" if current_user.role == UserRole.musician else "contractor"
    from app.services.booking_lifecycle import is_event_started

    quote = quote_cancellation(db, booking, cancelled_by)
    can_cancel = booking.status in CANCELLABLE_STATUSES and not (
        booking.status in RETAINED_STATUSES and is_event_started(booking)
    )
    return CancellationQuoteOut(
        can_cancel=can_cancel,
        **quote.__dict__,
    )


@router.post("/{booking_id}/cancel", response_model=BookingOut)
def cancel_booking(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
    payload: BookingReject | None = None,
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)

    # Bloquear la fila evita dos cancelaciones (y dos reembolsos) simultáneas.
    db.refresh(booking, with_for_update=True)
    if booking.status not in CANCELLABLE_STATUSES:
        raise HTTPException(400, "No se puede cancelar en este estado")
    from app.services.booking_lifecycle import is_event_started
    if booking.status in RETAINED_STATUSES and is_event_started(booking):
        raise HTTPException(
            400,
            "No se puede cancelar una reserva cuyo evento ya inició. Si hubo un inconveniente, registra un reclamo al finalizar.",
        )

    cancelled_by = "musician" if current_user.role == UserRole.musician else "contractor"
    quote = quote_cancellation(db, booking, cancelled_by)
    record_cancellation(booking, quote)

    if payload and payload.rejection_reason:
        booking.rejection_reason = payload.rejection_reason

    _remove_calendar_event(booking)

    from app.services.booking_share import disable_booking_share
    from app.models.booking_link import BookingLink, BookingLinkStatus

    disable_booking_share(booking)
    for bl in db.query(BookingLink).filter(BookingLink.booking_id == booking.id).all():
        if bl.status != BookingLinkStatus.completed:
            bl.status = BookingLinkStatus.expired

    other_user = None
    if cancelled_by == "musician":
        other_user = _load_contractor_user(db, booking.contractor_id)
    else:
        musician = (
            db.query(MusicianProfile)
            .filter(MusicianProfile.id == booking.musician_id)
            .first()
        )
        if musician:
            other_user = _load_musician_user(db, musician)

    if other_user:
        notify_booking_cancelled(
            db,
            other_user,
            str(booking.id),
            by_role=cancelled_by,
        )

    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)

    if booking.cancellation_refund_status == REFUND_PENDING_APPROVAL:
        notify_admins(
            db,
            type="admin_refund_approval_requested",
            title="Reembolso por aprobar",
            message=(
                f"Se canceló una reserva con un reembolso de S/ {booking.cancellation_refund_amount:.2f}. "
                "Revísalo y apruébalo en Reservas."
            ),
            meta={"booking_id": str(booking.id)},
        )

    db.commit()
    db.refresh(booking)
    return booking


def _remove_calendar_event(booking: Booking) -> None:
    if not booking.calendar_event_id:
        return
    from sqlalchemy.orm import object_session
    from app.services.calendar_service import cancel_booking_calendar_event

    try:
        cancel_booking_calendar_event(object_session(booking), booking)
    except Exception:  # noqa: BLE001 - no bloquear la cancelación por Calendar
        logging.getLogger(__name__).exception("No se pudo borrar el evento de Calendar %s", booking.calendar_event_id)


@router.post("/{booking_id}/calendar-sync", response_model=BookingOut)
def sync_booking_calendar_endpoint(
    booking_id: str,
    payload: BookingCalendarSyncRequest,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from app.services.calendar_service import (
        CALENDAR_SYNC_STATUS_NAMES,
        set_booking_calendar_event_id_for_viewer,
        sync_booking_calendar,
        sync_participant_booking_calendar,
    )

    booking = _get_booking_with_parties(db, booking_id)
    viewer_role = assert_booking_viewer(db, booking, current_user)

    if getattr(booking.status, "value", booking.status) not in CALENDAR_SYNC_STATUS_NAMES:
        raise HTTPException(
            400,
            "Solo puedes agendar una reserva que ya tiene el pago confirmado y sigue vigente.",
        )

    invite_status: str | None = None

    if current_user.role == UserRole.musician and viewer_role == "owner":
        str_member_ids = [str(uid) for uid in payload.ensemble_member_ids]
        new_event_id = sync_booking_calendar(
            db, str(booking.id), payload.include_contractor, str_member_ids
        )
        if new_event_id:
            set_booking_calendar_event_id_for_viewer(
                booking, new_event_id, role="owner"
            )
            db.commit()
        else:
            raise HTTPException(
                400,
                "No se pudo sincronizar. Asegúrate de tener conectado tu Google Calendar y verifica los permisos.",
            )

        # Enviar invitaciones (emails y BD) usando la funcion oficial
        try:
            from app.api.v1.endpoints.ensemble_members import create_booking_invites
            from app.schemas.ensemble import BookingMemberInviteCreate
            import uuid

            if str_member_ids:
                invite_payload = BookingMemberInviteCreate(
                    ensemble_member_ids=[uuid.UUID(m) for m in str_member_ids]
                )
                create_booking_invites(
                    booking_id=uuid.UUID(booking_id),
                    payload=invite_payload,
                    db=db,
                    current_user=current_user,
                )
        except Exception as e:
            import logging

            logger = logging.getLogger(__name__)
            logger.error(f"Error creando invitaciones de reserva: {e}")

    elif current_user.role == UserRole.contractor and viewer_role == "owner":
        new_event_id = sync_participant_booking_calendar(
            db,
            str(booking.id),
            current_user,
            role="contractor",
            include_counterparty=payload.include_contractor,
        )
        if not new_event_id:
            raise HTTPException(
                400,
                "No se pudo sincronizar. Asegúrate de tener conectado tu Google Calendar y verifica los permisos.",
            )

    elif current_user.role == UserRole.musician and viewer_role == "member":
        invite_status = resolve_member_invite_status(db, booking, current_user)
        if invite_status != "accepted":
            raise HTTPException(
                403,
                "Debes aceptar la convocatoria antes de sincronizar la agenda.",
            )
        new_event_id = sync_participant_booking_calendar(
            db,
            str(booking.id),
            current_user,
            role="member",
            include_counterparty=False,
        )
        if not new_event_id:
            raise HTTPException(
                400,
                "No se pudo sincronizar. Asegúrate de tener conectado tu Google Calendar y verifica los permisos.",
            )
    else:
        raise HTTPException(403, "No tienes permiso para sincronizar esta agenda.")

    return serialize_booking_out(
        booking,
        viewer_role=viewer_role,
        member_invite_status=invite_status,
        viewer_user=current_user,
    )


@router.post("/{booking_id}/contractor-access-link")
def create_contractor_booking_access_link(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Genera un enlace firmado para que el contratista acceda directamente a la reserva
    (iniciando sesión o creando su cuenta predefinida como contratista)."""
    from app.core.jwt import create_signed_state

    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)
    if booking.status == BookingStatus.cancelled:
        raise HTTPException(
            status_code=400,
            detail="No se puede compartir una reserva cancelada.",
        )

    token = create_signed_state(
        "contractor_booking_access",
        {"bid": str(booking.id)},
        minutes=60 * 24 * 30,
    )
    contractor_profile = (
        db.get(ContractorProfile, booking.contractor_id)
        if booking.contractor_id
        else None
    )
    contractor = (
        db.get(User, contractor_profile.user_id)
        if contractor_profile and contractor_profile.user_id
        else None
    )
    return {
        "token": token,
        "path": f"/booking-access/{token}",
        "contractor_name": contractor.fullname if contractor else None,
        "contractor_phone": contractor.phone if contractor else None,
    }


@router.get("/contractor-access/{token}/preview")
def preview_contractor_booking_access(
    token: str,
    db: Session = Depends(deps.get_db),
):
    """Vista previa pública mínima del enlace compartido de una reserva para el contratista."""
    from app.core.jwt import decode_signed_state

    payload = decode_signed_state(token, "contractor_booking_access")
    if not payload or not payload.get("bid"):
        raise HTTPException(status_code=404, detail="El enlace de acceso es inválido o expiró.")

    booking = get_booking_or_404(db, str(payload["bid"]))
    if booking.status == BookingStatus.cancelled:
        raise HTTPException(status_code=410, detail="Esta reserva fue cancelada.")

    contractor_profile = (
        db.get(ContractorProfile, booking.contractor_id)
        if booking.contractor_id
        else None
    )
    contractor = (
        db.get(User, contractor_profile.user_id)
        if contractor_profile and contractor_profile.user_id
        else None
    )
    raw_email = (contractor.email or "").strip() if contractor else ""
    lower_email = raw_email.lower()
    is_placeholder_email = (
        not lower_email
        or lower_email.endswith("@guest.local")
        or lower_email.endswith("@guest.chivapp.local")
        or lower_email.endswith("@walkin.chivapp.local")
    )
    has_account = bool(
        contractor
        and not is_placeholder_email
        and (contractor.password_hash is not None or contractor.email_verified_at is not None)
    )
    raw_name = (contractor.fullname or "").strip() if contractor else ""
    clean_name = raw_name if (raw_name and not raw_name.lower().startswith("cliente (")) else None

    return {
        "booking_id": str(booking.id),
        "event_type": booking.event_type,
        "event_date": booking.event_date.isoformat() if booking.event_date else None,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "musician_name": booking.musician.stage_name if booking.musician else "Músico",
        "status": booking.status.value if hasattr(booking.status, "value") else str(booking.status),
        "has_account": has_account,
        "prefill_email": None if is_placeholder_email else raw_email,
        "prefill_name": clean_name,
    }


@router.post("/contractor-access/{token}/claim")
def claim_contractor_booking_access(
    token: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Valida que el usuario autenticado es contratista y vincula la reserva si pertenecía
    a un cliente invitado/genérico o al mismo correo."""
    from app.core.jwt import decode_signed_state

    payload = decode_signed_state(token, "contractor_booking_access")
    if not payload or not payload.get("bid"):
        raise HTTPException(status_code=404, detail="El enlace de acceso es inválido o expiró.")

    if current_user.role != UserRole.contractor:
        raise HTTPException(
            status_code=403,
            detail="Esta reserva solo puede abrirse con una cuenta de cliente.",
        )

    booking = (
        db.query(Booking)
        .filter(Booking.id == payload["bid"])
        .with_for_update()
        .first()
    )
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada.")
    if booking.status == BookingStatus.cancelled:
        raise HTTPException(status_code=410, detail="Esta reserva fue cancelada.")

    claiming_profile = get_or_create_contractor_profile(db, current_user)
    if booking.contractor_id == claiming_profile.id:
        return {
            "booking_id": str(booking.id),
            "claimed": False,
            "needs_onboarding": not bool(current_user.is_verified),
        }

    existing_profile = (
        db.get(ContractorProfile, booking.contractor_id)
        if booking.contractor_id
        else None
    )
    existing_contractor = (
        db.get(User, existing_profile.user_id)
        if existing_profile and existing_profile.user_id
        else None
    )
    existing_email = (
        (existing_contractor.email or "").strip().lower() if existing_contractor else ""
    )
    current_email = (current_user.email or "").strip().lower()

    same_email = bool(existing_email and existing_email == current_email)

    if not (same_email or owner_can_be_replaced(db, booking, existing_contractor)):
        raise HTTPException(
            status_code=403,
            detail="Esta reserva ya está vinculada a otra cuenta de cliente. Inicia sesión con el correo registrado en la reserva.",
        )

    booking.contractor_id = claiming_profile.id

    # Actualizar datos del contratista en el contrato para reemplazar el placeholder @guest.local.
    contract = db.query(Contract).filter(Contract.booking_id == booking.id).first()
    if contract:
        musician = db.get(MusicianProfile, booking.musician_id)
        musician_user = _load_musician_user(db, musician) if musician else None
        if musician and musician_user:
            from app.services.contract_pdf import build_booking_contract_snapshot

            prev_ctx = dict(contract.context or {})
            new_title, new_body, new_ctx = build_booking_contract_snapshot(
                booking,
                musician,
                musician_user,
                claiming_profile,
                current_user,
            )
            for meta_key in ("__already_paid_external__", "__signed_body_sha256__"):
                if meta_key in prev_ctx:
                    new_ctx[meta_key] = prev_ctx[meta_key]
            contract.title = new_title
            contract.body = new_body
            contract.context = new_ctx

    db.commit()
    return {
        "booking_id": str(booking.id),
        "claimed": True,
        "needs_onboarding": not bool(current_user.is_verified),
    }






