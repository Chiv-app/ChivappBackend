from datetime import date, datetime, time
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api import deps
from app.api.booking_helpers import (
    assert_booking_collaborator,
    assert_booking_contractor_owner,
    assert_booking_musician_owner,
    assert_booking_participant,
    assert_booking_viewer,
    get_booking_or_404,
)
from app.models.booking import Booking, BookingMessage, BookingReview, BookingStatus
from app.models.musician_profile import MusicianProfile
from app.models.payment import Payment, PaymentStatus
from app.models.user import User, UserRole
from app.services.booking_state_machine import assert_can_execute_action, BookingAction
from app.models.contractor_recommendation import ContractorRecommendation
from app.schemas.booking import (
    BookingChangeDecision,
    BookingCloseShow,
    BookingEventChangeRequest,
    BookingFinalReviewCreate,
    BookingMessageCreate,
    BookingMessageOut,
    BookingOut,
    BookingRescheduleCheckOut,
    BookingRescheduleRequest,
    BookingReviewCreate,
    BookingReviewOut,
    BookingShowProblem,
    ContractorRecommendationCreate,
    ContractorRecommendationOut,
)
from app.schemas.settlement import BookingComplaintRespond, BookingRefundReject
from app.services.booking_lifecycle import (
    apply_commitment_fields,
    apply_pending_changes,
    assert_can_open_claim,
    assert_event_finished,
    assert_event_started,
    claim_deadline,
    clear_pending_changes,
    format_peru_deadline,
    is_claim_window_open,
    is_event_finished,
    is_pre_event,
    is_review_grace_period_expired,
)
from app.services.booking_notifications import (
    notify_booking_change_accepted,
    notify_booking_change_rejected,
    notify_booking_change_requested,
    notify_booking_commitment_updated,
    notify_booking_completed,
    notify_booking_event_started,
    notify_booking_message,
    notify_booking_review,
    notify_complaint_musician_update,
    notify_complaint_opened,
    notify_admins,
    notify_user,
)
from app.services.booking_share import (
    disable_booking_share,
    serialize_review,
)
from app.services import booking_reschedule
from app.services.calendar_service import update_booking_calendar_event
from app.services.ratings import (
    recompute_contractor_rating,
    recompute_musician_rating,
)
from app.services.payment_evidence import (
    apply_evidence_urls,
    assert_evidence_uploads,
    normalize_evidence_urls,
)

router = APIRouter(prefix="/bookings", tags=["Booking lifecycle"])


def _musician_user(db: Session, booking: Booking) -> User:
    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    if not musician:
        raise HTTPException(404, "Músico no encontrado")
    user = db.query(User).filter(User.id == musician.user_id).first()
    if not user:
        raise HTTPException(404, "Usuario del músico no encontrado")
    return user


def _contractor_user_from_booking(db: Session, booking: Booking) -> User:
    from app.models.contractor_profile import ContractorProfile

    contractor = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.id == booking.contractor_id)
        .first()
    )
    if not contractor:
        raise HTTPException(404, "Contratista no encontrado")
    user = db.query(User).filter(User.id == contractor.user_id).first()
    if not user:
        raise HTTPException(404, "Usuario contratista no encontrado")
    return user


def _assert_price_unchanged(booking: Booking, price_agreed: Decimal | None) -> None:
    """Con pago único (100%) el precio pagado no puede cambiar tras confirmar."""
    if price_agreed is None:
        return
    current = Decimal(str(booking.price_agreed)) if booking.price_agreed is not None else None
    if current is None or Decimal(str(price_agreed)) != current:
        raise HTTPException(
            400,
            "El precio no puede modificarse después del pago",
        )


def _register_client_claim(
    db: Session,
    booking: Booking,
    current_user: User,
    *,
    reason: str,
    evidence_url: str | None,
):
    """Registra el reclamo del cliente (dentro del plazo) y cierra la reserva con el dinero en revisión.

    Si el músico ya había reportado un problema, se conserva su versión y se suma la del cliente.
    """
    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus

    db.refresh(booking, with_for_update=True)
    complaint = (
        db.query(BookingComplaint).filter(BookingComplaint.booking_id == booking.id).first()
    )
    if complaint is not None and complaint.opened_by_user_id == current_user.id:
        if booking.status != BookingStatus.completed:
            booking.status = BookingStatus.completed
            disable_booking_share(booking)
        return complaint
    if complaint is not None and complaint.status == BookingComplaintStatus.settled:
        raise HTTPException(400, "El reclamo de esta reserva ya fue liquidado")

    assert_can_open_claim(booking)
    if evidence_url:
        from app.services.uploads import assert_private_upload_owned

        assert_private_upload_owned(
            db, evidence_url, current_user.id, label="comprobante de evidencia"
        )
    if complaint is None:
        complaint = BookingComplaint(booking_id=booking.id)
        db.add(complaint)
    # La versión del músico, si reportó antes, sigue en musician_response.
    complaint.opened_by_user_id = current_user.id
    complaint.reason = reason
    complaint.evidence_url = evidence_url
    complaint.status = BookingComplaintStatus.open

    if booking.status == BookingStatus.change_pending:
        clear_pending_changes(booking)
    booking.status = BookingStatus.completed
    disable_booking_share(booking)
    db.flush()
    notify_complaint_opened(db, _musician_user(db, booking), str(booking.id))
    return complaint


def _message_out(message: BookingMessage, sender_name: str | None = None) -> BookingMessageOut:
    return BookingMessageOut(
        id=message.id,
        booking_id=message.booking_id,
        sender_user_id=message.sender_user_id,
        sender_name=sender_name,
        body=message.body,
        created_at=message.created_at,
    )


@router.get("/{booking_id}/messages", response_model=list[BookingMessageOut])
def list_booking_messages(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_collaborator(db, booking, current_user)

    rows = (
        db.query(BookingMessage)
        .filter(BookingMessage.booking_id == booking.id)
        .order_by(BookingMessage.created_at.asc())
        .all()
    )
    result: list[BookingMessageOut] = []
    for row in rows:
        sender = db.query(User).filter(User.id == row.sender_user_id).first()
        result.append(_message_out(row, sender.fullname if sender else None))
    return result


@router.post("/{booking_id}/messages", response_model=BookingMessageOut, status_code=201)
def post_booking_message(
    booking_id: str,
    payload: BookingMessageCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_collaborator(db, booking, current_user)

    assert_can_execute_action(booking, BookingAction.CHAT_MESSAGE, current_user)

    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        # Legacy (unreachable) statuses, treated as confirmed.
        BookingStatus.in_progress,
        BookingStatus.payment_released,
    }:
        raise HTTPException(400, "El chat se abre cuando la reserva está pagada y confirmada.")

    body = payload.body.strip()
    if not body:
        raise HTTPException(400, "El mensaje no puede estar vacío")

    message = BookingMessage(
        booking_id=booking.id,
        sender_user_id=current_user.id,
        body=body,
    )
    db.add(message)

    if current_user.role == UserRole.contractor:
        target = _musician_user(db, booking)
    else:
        target = _contractor_user_from_booking(db, booking)
    notify_booking_message(db, target, str(booking.id), body)

    db.commit()
    db.refresh(message)
    return _message_out(message, current_user.fullname)


@router.get("/{booking_id}/reschedule-check", response_model=BookingRescheduleCheckOut)
def check_booking_reschedule(
    booking_id: str,
    event_date: date,
    start_time: time,
    end_time: time | None = None,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Si esa fecha está libre, antes de proponerla o de aceptarla."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    return booking_reschedule.check_schedule(db, booking, current_user, event_date, start_time, end_time)


@router.post("/{booking_id}/reschedule", response_model=BookingOut)
def propose_booking_reschedule(
    booking_id: str,
    payload: BookingRescheduleRequest,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Cliente o artista proponen otra fecha u hora de una reserva pagada. La responde la otra parte."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    if current_user.role not in {UserRole.contractor, UserRole.musician}:
        raise HTTPException(403, "No autorizado")
    return booking_reschedule.propose(
        db,
        booking,
        current_user,
        event_date=payload.event_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        notes=payload.notes,
    )


@router.post("/{booking_id}/request-change", response_model=BookingOut)
def request_booking_change(
    booking_id: str,
    payload: BookingEventChangeRequest,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """
    Músico: aplica cambios de inmediato y solo notifica al contratista.
    Contratista: deja cambios pendientes de validación del músico.
    """
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)

    if current_user.role not in {UserRole.contractor, UserRole.musician}:
        raise HTTPException(403, "No autorizado")

    booking_reschedule.expire_date_proposals(db, [booking])
    db.refresh(booking, with_for_update=True)
    if booking.status == BookingStatus.change_pending:
        raise HTTPException(400, "Ya hay un cambio por responder en esta reserva. Resuélvanlo antes de pedir otro.")
    assert_can_execute_action(booking, BookingAction.REQUEST_CHANGE, current_user)
    if not is_pre_event(booking):
        raise HTTPException(400, "Ya no se pueden editar detalles: el evento ya comenzó")

    # --- Músico: aplica al instante (sin validación) ---
    if current_user.role == UserRole.musician:
        has_change = any(
            [
                payload.location_address is not None,
                payload.location_city is not None,
                payload.location_reference is not None,
                payload.event_description is not None,
            ]
        )
        _assert_price_unchanged(booking, payload.price_agreed)
        if not has_change:
            raise HTTPException(400, "Indica al menos un cambio")

        # Pago único (100%): el precio ya pagado no se modifica aquí.
        apply_commitment_fields(
            booking,
            db,
            location_address=payload.location_address,
            location_city=payload.location_city,
            location_reference=payload.location_reference,
            event_description=payload.event_description,
        )

        notify_booking_commitment_updated(
            db,
            _contractor_user_from_booking(db, booking),
            str(booking.id),
            notes=payload.change_notes,
        )
        db.commit()
        db.refresh(booking)
        update_booking_calendar_event(db, booking)
        return booking

    # --- Contratista: requiere validación del músico ---
    if payload.price_agreed is not None:
        raise HTTPException(
            400,
            "El contratista no puede modificar el precio",
        )

    has_change = any(
        [
            payload.location_address is not None,
            payload.location_city is not None,
            payload.location_reference is not None,
            payload.event_description is not None,
            bool(payload.change_notes and payload.change_notes.strip()),
        ]
    )
    if not has_change:
        raise HTTPException(400, "Indica al menos un cambio")

    booking.pending_location_address = (
        payload.location_address
        if payload.location_address is not None
        else booking.location_address
    )
    booking.pending_location_city = (
        payload.location_city
        if payload.location_city is not None
        else booking.location_city
    )
    booking.pending_location_reference = (
        payload.location_reference
        if payload.location_reference is not None
        else booking.location_reference
    )
    booking.pending_event_description = (
        payload.event_description
        if payload.event_description is not None
        else booking.event_description
    )
    booking.pending_price_agreed = None
    booking.pending_change_notes = payload.change_notes
    booking.change_requested_by = UserRole.contractor.value
    booking.change_requested_at = datetime.utcnow()
    booking.status = BookingStatus.change_pending

    notify_booking_change_requested(
        db, _musician_user(db, booking), str(booking.id)
    )
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/decide-change", response_model=BookingOut)
def decide_booking_change(
    booking_id: str,
    payload: BookingChangeDecision,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)

    if payload.change_requested_at is not None or booking.pending_event_date is not None:
        if current_user.role not in {UserRole.contractor, UserRole.musician}:
            raise HTTPException(403, "No autorizado")
        return booking_reschedule.decide(
            db, booking, current_user, accept=payload.accept, requested_at=payload.change_requested_at
        )

    db.refresh(booking, with_for_update=True)
    if booking.pending_event_date is not None:
        raise HTTPException(409, "La propuesta cambió. Actualiza la página para ver la vigente.")
    if payload.accept:
        assert_can_execute_action(booking, BookingAction.ACCEPT_CHANGE, current_user)
    else:
        assert_can_execute_action(booking, BookingAction.REJECT_CHANGE, current_user)

    if current_user.role != UserRole.musician:
        raise HTTPException(403, "Solo el músico puede validar estos cambios")

    requester = booking.change_requested_by
    if requester != UserRole.contractor.value:
        raise HTTPException(400, "No hay una solicitud de cambio del contratista")

    notify_target = _contractor_user_from_booking(db, booking)

    # Solo aceptar/rechazar: no reabre cotización ni requiere re-firma.
    if payload.accept:
        _assert_price_unchanged(booking, payload.price_agreed)
        # Pago único (100%): el precio ya pagado no cambia al aceptar.
        booking.pending_price_agreed = None

        apply_pending_changes(booking)
        booking.status = BookingStatus.payment_retained
        notify_booking_change_accepted(db, notify_target, str(booking.id))
    else:
        clear_pending_changes(booking)
        booking.status = BookingStatus.payment_retained
        notify_booking_change_rejected(db, notify_target, str(booking.id))

    db.commit()
    db.refresh(booking)
    if payload.accept:
        update_booking_calendar_event(db, booking)
    return booking


@router.post("/{booking_id}/cancel-change", response_model=BookingOut)
def cancel_booking_change(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Quien pidió un cambio pendiente (lugar y detalles, o fecha) puede retirarlo."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    is_place_change = booking.status == BookingStatus.change_pending and booking.pending_event_date is None
    if booking.pending_event_date is not None or (booking.date_changes and not is_place_change):
        if current_user.role not in {UserRole.contractor, UserRole.musician}:
            raise HTTPException(403, "No autorizado")
        return booking_reschedule.withdraw(db, booking, current_user)

    assert_booking_contractor_owner(db, booking, current_user)
    db.refresh(booking, with_for_update=True)
    if booking.pending_event_date is not None:
        raise HTTPException(409, "La propuesta cambió. Actualiza la página para ver la vigente.")
    if booking.status != BookingStatus.change_pending:
        raise HTTPException(400, "No hay una solicitud de cambio pendiente por retirar")

    clear_pending_changes(booking)
    booking.status = BookingStatus.payment_retained
    try:
        musician_user = _musician_user(db, booking)
        notify_user(
            db,
            user=musician_user,
            type="booking_change_withdrawn",
            title="Solicitud de cambio retirada",
            message="El contratista retiró su solicitud de cambio de la reserva.",
            booking_id=str(booking.id),
        )
    except HTTPException:
        pass
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/start-event", response_model=BookingOut)
def start_event_phase(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Habilita fotos/reseña una vez que la reserva está pagada (pago único)."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)

    assert_can_execute_action(booking, BookingAction.MARK_IN_PROGRESS, current_user)
    assert_event_started(
        booking,
        tolerance_minutes=120,
        detail="Solo puedes iniciar el evento dentro de las 2 horas previas a la hora pactada.",
    )

    if booking.status == BookingStatus.change_pending:
        clear_pending_changes(booking)
    booking.status = BookingStatus.in_progress
    other = (
        _musician_user(db, booking)
        if current_user.role == UserRole.contractor
        else _contractor_user_from_booking(db, booking)
    )
    notify_booking_event_started(db, other, str(booking.id))
    db.commit()
    db.refresh(booking)
    return booking


@router.get("/{booking_id}/reviews", response_model=list[BookingReviewOut])
def list_booking_reviews(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_viewer(db, booking, current_user)
    reviews = (
        db.query(BookingReview)
        .filter(BookingReview.booking_id == booking.id)
        .order_by(BookingReview.created_at.asc())
        .all()
    )
    return [serialize_review(review) for review in reviews]


@router.get("/{booking_id}/review", response_model=BookingReviewOut | None)
def get_booking_review(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Legacy: returns the latest review if any."""
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)
    review = (
        db.query(BookingReview)
        .filter(BookingReview.booking_id == booking.id)
        .order_by(BookingReview.created_at.desc())
        .first()
    )
    return serialize_review(review) if review else None


@router.post("/{booking_id}/review", response_model=BookingReviewOut)
def create_booking_review(
    booking_id: str,
    payload: BookingReviewCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    is_final = bool(payload.is_final)
    if booking.status == BookingStatus.completed and not is_final:
        raise HTTPException(400, "Esta reserva finalizada es solo de lectura")
    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
        BookingStatus.completed,
    }:
        raise HTTPException(
            400,
            "Las reseñas se habilitan después de confirmar el pago e iniciar el evento",
        )
    assert_event_started(
        booking,
        detail="Las reseñas se habilitan una vez llegada la fecha y hora del evento.",
    )
    if booking.status in {BookingStatus.payment_retained, BookingStatus.change_pending}:
        clear_pending_changes(booking)
        booking.status = BookingStatus.in_progress

    comment = (payload.comment or "").strip()
    if is_final:
        assert_event_finished(
            booking,
            detail="La reseña final solo está disponible cuando haya finalizado el evento.",
        )
        existing_final = (
            db.query(BookingReview)
            .filter(
                BookingReview.booking_id == booking.id,
                BookingReview.is_final.is_(True),
            )
            .first()
        )
        if existing_final:
            raise HTTPException(400, "Ya existe una reseña final para esta reserva")

    review = BookingReview(
        booking_id=booking.id,
        author_user_id=current_user.id,
        guest_name=None,
        rating=payload.rating,
        emoji=payload.emoji if not is_final else None,
        comment=comment or None,
        photo_urls=payload.photo_urls or [],
        video_urls=payload.video_urls or [],
        is_final=is_final,
    )
    db.add(review)
    db.flush()

    if is_final:
        recompute_musician_rating(db, booking.musician_id)
        from app.services.public_cache import invalidate_public_catalog_cache

        invalidate_public_catalog_cache()

    has_musician_rec = (
        db.query(ContractorRecommendation)
        .filter(ContractorRecommendation.booking_id == booking.id)
        .first()
        is not None
    )
    is_post_event_review = is_event_finished(booking) and (is_final or not payload.emoji)
    if (
        is_post_event_review
        and (has_musician_rec or is_review_grace_period_expired(booking))
        and booking.status
        in {
            BookingStatus.payment_retained,
            BookingStatus.in_progress,
            BookingStatus.payment_released,
        }
    ):
        from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus

        open_complaint = (
            db.query(BookingComplaint)
            .filter(
                BookingComplaint.booking_id == booking.id,
                BookingComplaint.status != BookingComplaintStatus.settled,
            )
            .first()
        )
        if not open_complaint:
            booking.status = BookingStatus.completed
            disable_booking_share(booking)

    musician_user = _musician_user(db, booking)
    preview = comment or payload.emoji or f"{payload.rating}★"
    notify_booking_review(db, musician_user, str(booking.id), preview)

    db.commit()
    db.refresh(review)
    review.author = current_user
    return serialize_review(review)


@router.post("/{booking_id}/final-review")
def create_final_booking_review(
    booking_id: str,
    payload: BookingFinalReviewCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from app.services.settlement import serialize_complaint

    reason = (payload.complaint_reason or "").strip()

    # Complaint-only path: no public review; create complaint and finalize in one step.
    if reason:
        booking = get_booking_or_404(db, booking_id)
        assert_booking_contractor_owner(db, booking, current_user)

        complaint = _register_client_claim(
            db,
            booking,
            current_user,
            reason=reason,
            evidence_url=payload.complaint_evidence_url,
        )

        musician_user = _musician_user(db, booking)
        contractor_user = _contractor_user_from_booking(db, booking)
        other = (
            musician_user
            if current_user.role == UserRole.contractor
            else contractor_user
        )
        from app.services.booking_notifications import mark_booking_notifications_read

        mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
        notify_booking_completed(db, other, str(booking.id))

        db.commit()
        db.refresh(complaint)
        out = serialize_complaint(complaint)
        return {
            "mode": "complaint",
            "completed": True,
            "complaint": out.model_dump(mode="json") if out else None,
        }

    # Review path — idempotent if a previous attempt already saved the final review.
    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)
    assert_event_finished(
        booking,
        detail="La reseña final solo está disponible una vez finalizado el horario del evento.",
    )
    existing_final = (
        db.query(BookingReview)
        .filter(
            BookingReview.booking_id == booking.id,
            BookingReview.is_final.is_(True),
        )
        .first()
    )
    # «Calificar y cerrar»: terminado el show, la calificación del cliente cierra la reserva.
    # El músico conserva su derecho a calificar después.
    if existing_final:
        if booking.status != BookingStatus.completed:
            booking.status = BookingStatus.completed
            disable_booking_share(booking)
            db.commit()
            db.refresh(booking)
        review_out = serialize_review(existing_final)
        return {
            "mode": "review",
            "completed": booking.status == BookingStatus.completed,
            "review": review_out.model_dump(mode="json"),
        }

    review_out = create_booking_review(
        booking_id,
        BookingReviewCreate(
            rating=payload.rating or 5,
            comment=payload.comment or "",
            is_final=True,
        ),
        current_user,
        db,
    )
    booking = get_booking_or_404(db, booking_id)
    if booking.status != BookingStatus.completed:
        booking.status = BookingStatus.completed
        disable_booking_share(booking)
        musician_user = _musician_user(db, booking)
        contractor_user = _contractor_user_from_booking(db, booking)
        other = (
            musician_user
            if current_user.role == UserRole.contractor
            else contractor_user
        )
        from app.services.booking_notifications import mark_booking_notifications_read

        mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
        notify_booking_completed(db, other, str(booking.id))
        db.commit()
        db.refresh(booking)

    return {
        "mode": "review",
        "completed": booking.status == BookingStatus.completed,
        "review": (
            review_out.model_dump(mode="json")
            if hasattr(review_out, "model_dump")
            else review_out
        ),
    }


@router.post("/{booking_id}/report-no-show")
def report_musician_no_show(
    booking_id: str,
    payload: dict | None = None,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """
    WP-04 (Paso 5): Permite al contratista reportar que el músico no se presentó
    una vez llegada la hora de inicio del evento, abriendo una queja que congela
    la liquidación y habilita el reembolso de hasta el 100 % de la tarifa.
    """
    from app.services.settlement import serialize_complaint

    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    extra_detail = ""
    evidence_url = None
    if isinstance(payload, dict):
        extra_detail = str(payload.get("reason") or payload.get("details") or "").strip()
        evidence_url = payload.get("evidence_url")

    reason_text = (
        f"[NO-SHOW] El músico no se presentó al evento. {extra_detail}".strip()
        if extra_detail
        else "[NO-SHOW] El músico no se presentó al evento en el horario pactado."
    )

    if evidence_url:
        from app.schemas.settlement import _validate_private_evidence_url

        try:
            evidence_url = _validate_private_evidence_url(str(evidence_url))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    complaint = _register_client_claim(
        db, booking, current_user, reason=reason_text, evidence_url=evidence_url
    )

    db.commit()
    db.refresh(complaint)
    out = serialize_complaint(complaint)
    return {
        "mode": "no_show_complaint",
        "completed": True,
        "complaint": out.model_dump(mode="json") if out else None,
    }


@router.get("/{booking_id}/complaint")
def get_booking_complaint(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from app.services.settlement import serialize_complaint

    booking = get_booking_or_404(db, booking_id)
    assert_booking_viewer(db, booking, current_user)
    complaint = getattr(booking, "complaint", None)
    if complaint is None:
        from app.models.booking_complaint import BookingComplaint

        complaint = (
            db.query(BookingComplaint)
            .filter(BookingComplaint.booking_id == booking.id)
            .first()
        )
    return serialize_complaint(complaint)


@router.post("/{booking_id}/complaint/accept")
def accept_booking_complaint(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from datetime import datetime

    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
    from app.services.settlement import serialize_complaint

    if current_user.role != UserRole.musician:
        raise HTTPException(403, "Solo el músico puede aceptar la queja")

    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )
    if not complaint:
        raise HTTPException(404, "No hay queja en esta reserva")
    if complaint.status != BookingComplaintStatus.open:
        raise HTTPException(400, "La queja ya fue respondida o liquidada")

    complaint.status = BookingComplaintStatus.musician_accepted
    complaint.musician_responded_at = datetime.utcnow()
    complaint.musician_response = "\n\n".join(
        part for part in (complaint.musician_response, "Queja aceptada por el músico.") if part
    )

    contractor_user = _contractor_user_from_booking(db, booking)
    notify_complaint_musician_update(
        db,
        contractor_user=contractor_user,
        booking_id=str(booking.id),
        accepted=True,
    )
    db.commit()
    db.refresh(complaint)
    return serialize_complaint(complaint)


@router.post("/{booking_id}/complaint/respond")
def respond_booking_complaint(
    booking_id: str,
    payload: BookingComplaintRespond,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from datetime import datetime

    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
    from app.services.settlement import serialize_complaint

    if current_user.role != UserRole.musician:
        raise HTTPException(403, "Solo el músico puede presentar descargo")

    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )
    if not complaint:
        raise HTTPException(404, "No hay queja en esta reserva")
    if complaint.status != BookingComplaintStatus.open:
        raise HTTPException(400, "La queja ya fue respondida o liquidada")

    if payload.evidence_url:
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(
            db,
            payload.evidence_url,
            current_user.id,
            label="comprobante de descargo",
        )
    complaint.status = BookingComplaintStatus.musician_responded
    # Si el músico ya había reportado un problema al cerrar, su primera versión se conserva.
    complaint.musician_response = "\n\n".join(
        part for part in (complaint.musician_response, payload.response.strip()) if part
    )
    complaint.musician_response_evidence_url = payload.evidence_url
    complaint.musician_responded_at = datetime.utcnow()

    contractor_user = _contractor_user_from_booking(db, booking)
    notify_complaint_musician_update(
        db,
        contractor_user=contractor_user,
        booking_id=str(booking.id),
        accepted=False,
    )
    db.commit()
    db.refresh(complaint)
    return serialize_complaint(complaint)


@router.post("/{booking_id}/complaint/validate-refund")
def validate_booking_refund(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from datetime import datetime

    from app.models.booking_complaint import (
        REFUND_STATUS_AWAITING_VALIDATION,
        REFUND_STATUS_COMPLETED,
        BookingComplaint,
        BookingComplaintStatus,
    )
    from app.services.booking_notifications import notify_refund_validated
    from app.services.settlement import complaint_refund_amount, serialize_complaint

    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    # Bloqueo de fila: validar dos veces no duplica el asiento de reembolso en el ledger.
    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .with_for_update()
        .first()
    )
    if not complaint or complaint.status != BookingComplaintStatus.settled:
        raise HTTPException(400, "No hay una liquidación con devolución pendiente")
    if complaint.refund_status != REFUND_STATUS_AWAITING_VALIDATION:
        raise HTTPException(400, "No hay un comprobante de devolución por validar")

    amount = complaint_refund_amount(complaint)
    if complaint.refund_payment_id:
        payment = db.get(Payment, complaint.refund_payment_id)
        if payment:
            payment.status = PaymentStatus.refunded
            payment.released_at = datetime.utcnow()
            from app.services.ledger import record_ledger_entry

            record_ledger_entry(
                db,
                entry_type="refund",
                amount=amount,
                booking_id=booking.id,
                payment_id=payment.id,
                description=f"Reembolso manual por queja #{complaint.id}",
                meta={"complaint_id": str(complaint.id), "source": "complaint_settlement"},
            )

    complaint.refund_status = REFUND_STATUS_COMPLETED
    complaint.refund_validated_at = datetime.utcnow()
    complaint.refund_rejection_reason = None

    notify_refund_validated(
        db,
        booking_id=str(booking.id),
        amount=amount,
        accepted=True,
    )
    db.commit()
    db.refresh(complaint)
    return serialize_complaint(complaint)


@router.post("/{booking_id}/complaint/reject-refund")
def reject_booking_refund(
    booking_id: str,
    payload: BookingRefundReject,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    from app.models.booking_complaint import (
        REFUND_STATUS_AWAITING_VALIDATION,
        REFUND_STATUS_REJECTED,
        BookingComplaint,
        BookingComplaintStatus,
    )
    from app.services.booking_notifications import notify_refund_validated
    from app.services.settlement import complaint_refund_amount, serialize_complaint

    booking = get_booking_or_404(db, booking_id)
    assert_booking_contractor_owner(db, booking, current_user)

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )
    if not complaint or complaint.status != BookingComplaintStatus.settled:
        raise HTTPException(400, "No hay una liquidación con devolución pendiente")
    if complaint.refund_status != REFUND_STATUS_AWAITING_VALIDATION:
        raise HTTPException(400, "No hay un comprobante de devolución por rechazar")

    reason = payload.reason.strip()
    amount = complaint_refund_amount(complaint)
    if complaint.refund_payment_id:
        payment = db.get(Payment, complaint.refund_payment_id)
        if payment:
            payment.status = PaymentStatus.failed

    complaint.refund_status = REFUND_STATUS_REJECTED
    complaint.refund_rejection_reason = reason

    notify_refund_validated(
        db,
        booking_id=str(booking.id),
        amount=amount,
        accepted=False,
        reason=reason,
    )
    db.commit()
    db.refresh(complaint)
    return serialize_complaint(complaint)


@router.get(
    "/{booking_id}/recommend-contractor",
    response_model=ContractorRecommendationOut | None,
)
def get_contractor_recommendation(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_participant(db, booking, current_user)

    recommendation = (
        db.query(ContractorRecommendation)
        .filter(ContractorRecommendation.booking_id == booking.id)
        .first()
    )
    if not recommendation:
        return None

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    return ContractorRecommendationOut(
        id=recommendation.id,
        booking_id=recommendation.booking_id,
        musician_id=recommendation.musician_id,
        contractor_id=recommendation.contractor_id,
        rating=recommendation.rating,
        comment=recommendation.comment,
        musician_name=musician.stage_name if musician else None,
        created_at=recommendation.created_at,
    )


@router.post(
    "/{booking_id}/recommend-contractor",
    response_model=ContractorRecommendationOut,
)
def recommend_contractor(
    booking_id: str,
    payload: ContractorRecommendationCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    assert_booking_musician_owner(db, booking, current_user)

    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
        BookingStatus.completed,
    }:
        raise HTTPException(
            400,
            "Solo puedes recomendar al cliente después de la fase de evento.",
        )
    assert_event_started(
        booking,
        detail="Solo puedes recomendar al cliente una vez llegada la fecha y hora del evento.",
    )
    if booking.status == BookingStatus.change_pending:
        clear_pending_changes(booking)
        booking.status = BookingStatus.in_progress

    existing = (
        db.query(ContractorRecommendation)
        .filter(ContractorRecommendation.booking_id == booking.id)
        .first()
    )
    if existing:
        raise HTTPException(400, "Ya recomendaste a este cliente para esta reserva")

    comment = payload.comment.strip()
    if len(comment) < 10:
        raise HTTPException(400, "El comentario debe tener al menos 10 caracteres")

    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    recommendation = ContractorRecommendation(
        booking_id=booking.id,
        musician_id=booking.musician_id,
        contractor_id=booking.contractor_id,
        rating=payload.rating,
        comment=comment,
    )
    db.add(recommendation)
    db.flush()
    recompute_contractor_rating(db, booking.contractor_id)

    contractor_reviews = (
        db.query(BookingReview)
        .filter(
            BookingReview.booking_id == booking.id,
            BookingReview.author_user_id.isnot(None),
        )
        .all()
    )
    from datetime import timezone as _tz

    has_contractor_review = any(
        r.is_final
        or (
            r.emoji is None
            and is_event_finished(
                booking,
                now=(
                    r.created_at.replace(tzinfo=_tz.utc)
                    if r.created_at and r.created_at.tzinfo is None
                    else r.created_at
                ),
            )
        )
        for r in contractor_reviews
    )
    if (
        is_event_finished(booking)
        and (has_contractor_review or is_review_grace_period_expired(booking))
        and booking.status
        in {
            BookingStatus.payment_retained,
            BookingStatus.in_progress,
            BookingStatus.payment_released,
        }
    ):
        from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus

        open_complaint = (
            db.query(BookingComplaint)
            .filter(
                BookingComplaint.booking_id == booking.id,
                BookingComplaint.status != BookingComplaintStatus.settled,
            )
            .first()
        )
        if not open_complaint:
            booking.status = BookingStatus.completed
            disable_booking_share(booking)

    db.commit()
    db.refresh(recommendation)

    return ContractorRecommendationOut(
        id=recommendation.id,
        booking_id=recommendation.booking_id,
        musician_id=recommendation.musician_id,
        contractor_id=recommendation.contractor_id,
        rating=recommendation.rating,
        comment=recommendation.comment,
        musician_name=musician.stage_name if musician else None,
        created_at=recommendation.created_at,
    )


def _lock_finished_show(db: Session, booking_id: str, current_user: User) -> Booking:
    """Reserva del músico, bloqueada, cuyo show ya terminó (para cerrarla en una sola operación)."""
    booking = get_booking_or_404(db, booking_id)
    db.refresh(booking, with_for_update=True)
    assert_booking_musician_owner(db, booking, current_user)
    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
        BookingStatus.completed,
    }:
        raise HTTPException(400, "Solo puedes cerrar una reserva confirmada.")
    assert_event_finished(booking, detail="Podrás cerrar el show cuando termine su horario.")
    return booking


def _finish_show(db: Session, booking: Booking) -> None:
    if booking.status == BookingStatus.change_pending:
        clear_pending_changes(booking)
    booking.status = BookingStatus.completed
    disable_booking_share(booking)


@router.post("/{booking_id}/close-show", response_model=BookingOut)
def close_show(
    booking_id: str,
    payload: BookingCloseShow,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """«Cerrar y calificar»: inicia, finaliza y recomienda al cliente en una sola transacción.

    El cliente conserva sus 24 horas para calificar o reclamar; el dinero espera ese plazo.
    """
    from app.services.booking_notifications import mark_booking_notifications_read

    booking = _lock_finished_show(db, booking_id, current_user)
    was_open = booking.status != BookingStatus.completed
    existing = (
        db.query(ContractorRecommendation)
        .filter(ContractorRecommendation.booking_id == booking.id)
        .first()
    )
    if existing is None:
        db.add(
            ContractorRecommendation(
                booking_id=booking.id,
                musician_id=booking.musician_id,
                contractor_id=booking.contractor_id,
                rating=payload.rating,
                comment=(payload.comment or "").strip(),
            )
        )
        db.flush()
        recompute_contractor_rating(db, booking.contractor_id)
    if was_open:
        _finish_show(db, booking)
        mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
        message = "El artista cerró el show. Cuéntanos cómo te fue."
        if is_claim_window_open(booking):
            message += (
                " Si hubo un problema, puedes reclamar hasta el "
                f"{format_peru_deadline(claim_deadline(booking))}."
            )
        notify_user(
            db,
            user=_contractor_user_from_booking(db, booking),
            type="booking_completed",
            title="Califica tu show",
            message=message,
            booking_id=str(booking.id),
        )
    db.commit()
    db.refresh(booking)
    return booking


SHOW_PROBLEM_LABELS = {
    "not_performed": "El show no se realizó",
    "client_changed": "El cliente cambió lo acordado",
    "other": "Otro problema",
}


@router.post("/{booking_id}/report-problem", response_model=BookingOut)
def report_show_problem(
    booking_id: str,
    payload: BookingShowProblem,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """«Tuve un problema»: cierra el show y deja el dinero en revisión del equipo de Chivapp."""
    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus

    booking = _lock_finished_show(db, booking_id, current_user)
    if (
        db.query(BookingComplaint.id).filter(BookingComplaint.booking_id == booking.id).first()
        is not None
    ):
        raise HTTPException(400, "Esta reserva ya tiene un reporte en revisión.")
    from app.services.booking_lifecycle import booking_facts

    if booking_facts(booking).released > 0:
        raise HTTPException(400, "El pago de esta reserva ya se liquidó.")

    label = SHOW_PROBLEM_LABELS[payload.kind]
    db.add(
        BookingComplaint(
            booking_id=booking.id,
            opened_by_user_id=current_user.id,
            reason=f"Reporte del músico: {label}. {payload.details}",
            musician_response=f"{label}. {payload.details}",
            musician_responded_at=datetime.utcnow(),
            # El músico ya dio su versión: falta la revisión del equipo (y la del cliente, si reclama a tiempo).
            status=BookingComplaintStatus.musician_responded,
        )
    )
    _finish_show(db, booking)
    message = "El artista reportó un problema con el show y nuestro equipo lo está revisando."
    if is_claim_window_open(booking):
        message += (
            " Puedes contarnos tu versión hasta el "
            f"{format_peru_deadline(claim_deadline(booking))}."
        )
    notify_user(
        db,
        user=_contractor_user_from_booking(db, booking),
        type="booking_completed",
        title="El show está en revisión",
        message=message,
        booking_id=str(booking.id),
    )
    notify_admins(
        db,
        type="booking_complaint_opened",
        title="Un músico reportó un problema",
        message=f"{label}. Revisa la reserva y define la liquidación.",
        meta={"booking_id": str(booking.id)},
    )
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/complete", response_model=BookingOut)
def complete_booking(
    booking_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    booking = get_booking_or_404(db, booking_id)
    db.refresh(booking, with_for_update=True)
    assert_booking_participant(db, booking, current_user)

    if booking.status == BookingStatus.completed:
        return booking

    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
    }:
        raise HTTPException(
            400,
            "Aún no puedes finalizar: falta completar la fase de evento. "
            "Revisa el timeline para ver el paso pendiente.",
        )
    if booking.status == BookingStatus.change_pending:
        clear_pending_changes(booking)
    assert_event_finished(
        booking,
        detail="No puedes finalizar la reserva antes de que termine el horario del evento.",
    )

    from datetime import timezone as _tz

    contractor_reviews = (
        db.query(BookingReview)
        .filter(
            BookingReview.booking_id == booking.id,
            BookingReview.author_user_id.isnot(None),
        )
        .all()
    )
    has_valid_contractor_review = any(
        r.is_final
        or (
            r.emoji is None
            and is_event_finished(
                booking,
                now=(
                    r.created_at.replace(tzinfo=_tz.utc)
                    if r.created_at and r.created_at.tzinfo is None
                    else r.created_at
                ),
            )
        )
        for r in contractor_reviews
    )
    musician_rec = (
        db.query(ContractorRecommendation)
        .filter(ContractorRecommendation.booking_id == booking.id)
        .first()
    )
    from app.models.booking_complaint import BookingComplaint
    from app.models.contract import Contract
    from app.models.payment import Payment, PaymentStatus

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )
    has_custody_payment = (
        db.query(Payment.id)
        .filter(
            Payment.booking_id == booking.id,
            Payment.status.in_([PaymentStatus.retained, PaymentStatus.released]),
        )
        .first()
        is not None
    )
    contract_row = (
        db.query(Contract).filter(Contract.booking_id == booking.id).first()
    )
    is_external_musician_booking = bool(
        not has_custody_payment
        and (
            getattr(booking, "payment_mode", "platform") == "direct"
            or (
                booking.platform_fee_amount is not None
                and Decimal(str(booking.platform_fee_amount)) == Decimal("0.00")
                and contract_row is not None
                and isinstance(contract_row.context, dict)
                and contract_row.context.get("__already_paid_external__") is True
            )
        )
        and current_user.role == UserRole.musician
    )
    grace_expired = is_review_grace_period_expired(booking)
    if (
        not (has_valid_contractor_review and musician_rec)
        and not grace_expired
        and not complaint
        and not is_external_musician_booking
    ):
        raise HTTPException(
            400,
            "Para cerrar la reserva antes de las 24h de finalizado el show es necesario que tanto el contratista como el músico hayan registrado su reseña final (o exista una queja registrada).",
        )

    # Funds stay retained in the platform as app debt until an admin settles.
    booking.status = BookingStatus.completed
    disable_booking_share(booking)

    musician_user = _musician_user(db, booking)
    contractor_user = _contractor_user_from_booking(db, booking)
    other = (
        musician_user
        if current_user.role == UserRole.contractor
        else contractor_user
    )
    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(db, user_id=current_user.id, booking_id=booking.id)
    notify_booking_completed(db, other, str(booking.id))

    db.commit()
    db.refresh(booking)
    return booking
