from __future__ import annotations

from sqlalchemy.orm import Session

from app.models.notification import Notification
from app.models.user import User, UserRole


def notify_user(
    db: Session,
    *,
    user: User,
    type: str,
    title: str,
    message: str,
    booking_id: str | None = None,
    meta: dict | None = None,
) -> None:
    payload: dict = dict(meta or {})
    if booking_id:
        payload["booking_id"] = booking_id

    db.add(
        Notification(
            user_id=user.id,
            type=type,
            title=title,
            message=message,
            meta=payload or None,
        )
    )


def notify_admins(
    db: Session,
    *,
    type: str,
    title: str,
    message: str,
    meta: dict | None = None,
) -> None:
    admins = db.query(User).filter(User.role == UserRole.admin).all()
    for admin in admins:
        notify_user(
            db,
            user=admin,
            type=type,
            title=title,
            message=message,
            meta=meta,
        )


def mark_booking_notifications_read(
    db: Session,
    *,
    user_id,
    booking_id,
    types: tuple[str, ...] | None = None,
) -> int:
    """Marca como leídas las notificaciones no leídas de una reserva para un usuario."""
    if not user_id or not booking_id:
        return 0
    query = db.query(Notification).filter(
        Notification.user_id == user_id,
        Notification.is_read == False,  # noqa: E712
        Notification.meta["booking_id"].astext == str(booking_id),
    )
    if types:
        query = query.filter(Notification.type.in_(types))
    return int(query.update({Notification.is_read: True}, synchronize_session=False) or 0)


def mark_admin_notifications_read(
    db: Session,
    *,
    types: tuple[str, ...] | None = None,
    meta_key: str | None = None,
    meta_value=None,
) -> int:
    """Marca como leídas las notificaciones administrativas de un registro ya validado/resuelto."""
    admin_ids = [
        row[0] for row in db.query(User.id).filter(User.role == UserRole.admin).all()
    ]
    if not admin_ids:
        return 0
    query = db.query(Notification).filter(
        Notification.user_id.in_(admin_ids),
        Notification.is_read == False,  # noqa: E712
    )
    if types:
        query = query.filter(Notification.type.in_(types))
    if meta_key and meta_value is not None:
        query = query.filter(Notification.meta[meta_key].astext == str(meta_value))
    return int(query.update({Notification.is_read: True}, synchronize_session=False) or 0)


def notify_quote_expired(db: Session, booking) -> None:
    """Avisa a ambas partes que la cotización venció (se llama al detectarlo, no hay tareas programadas)."""
    parties = (
        (
            booking.contractor.user if booking.contractor else None,
            "La cotización venció sin confirmarse. Si todavía quieres contratar, pide que te vuelvan a cotizar.",
        ),
        (
            booking.musician.user if booking.musician else None,
            "Tu cotización venció sin que el cliente la confirme. Si sigue en pie, puedes volver a cotizar.",
        ),
    )
    for user, message in parties:
        if user is None:
            continue
        notify_user(
            db,
            user=user,
            type="booking_quote_expired",
            title="Cotización vencida",
            message=message,
            booking_id=str(booking.id),
        )


def notify_booking_created(db: Session, musician_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=musician_user,
        type="booking_requested",
        title="Nueva solicitud de cotización",
        message="Un contratista te envió una solicitud de cotización. Revísala y responde con tu cotización.",
        booking_id=booking_id,
    )

    # Envío de correo transaccional enriquecido al músico
    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.contractor_profile import ContractorProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and musician_user.email and not musician_user.email.endswith("@guest.local"):
            contractor_name = "Cliente"
            if booking.contractor_id:
                contractor = (
                    db.query(ContractorProfile)
                    .filter(ContractorProfile.id == booking.contractor_id)
                    .first()
                )
                if contractor and contractor.user and contractor.user.fullname:
                    contractor_name = contractor.user.fullname

            event_date_str = (
                booking.event_date.strftime("%d/%m/%Y")
                if booking.event_date
                else "Por coordinar"
            )
            event_time_str = (
                booking.start_time.strftime("%H:%M")
                if booking.start_time
                else "Por coordinar"
            )
            location_str = booking.location_address or "Por definir"
            if booking.location_city:
                location_str = f"{location_str}, {booking.location_city}"

            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/musician/bookings/{booking_id}"

            send_templated_email(
                db,
                slug="booking_new_request",
                to=musician_user.email,
                context={
                    "musician_name": musician_user.fullname or "Músico",
                    "contractor_name": contractor_name,
                    "event_type": booking.event_type or "Presentación musical",
                    "event_date": event_date_str,
                    "event_time": event_time_str,
                    "event_location": location_str,
                    "event_description": booking.event_description or "Sin detalles adicionales",
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=musician_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Error enviando correo de nueva solicitud de cotización: %s", exc
        )




def notify_booking_requested_contractor(db: Session, contractor_user: User, booking_id: str) -> None:
    # Envío de correo transaccional al cliente confirmando la recepcion
    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.musician_profile import MusicianProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            musician_name = "El músico"
            if booking.musician_id:
                musician = (
                    db.query(MusicianProfile)
                    .filter(MusicianProfile.id == booking.musician_id)
                    .first()
                )
                if musician and musician.stage_name:
                    musician_name = musician.stage_name

            event_date_str = (
                booking.event_date.strftime("%d/%m/%Y")
                if booking.event_date
                else "Fecha por definir"
            )

            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            
            # Link magico para guests
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(
                    subject=str(contractor_user.id),
                    redirect_to=f"/contractor/bookings/{booking_id}",
                    version=contractor_user.token_version or 0,
                )
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"

            send_templated_email(
                db,
                slug="booking_request_received",
                to=contractor_user.email,
                context={
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "musician_name": musician_name,
                    "event_type": booking.event_type or "Presentación musical",
                    "event_date": event_date_str,
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=contractor_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Error enviando correo de confirmacion de solicitud al cliente: %s", exc
        )

def notify_booking_updated(db: Session, musician_user: User, booking_id: str) -> None:

    notify_user(
        db,
        user=musician_user,
        type="booking_updated",
        title="Solicitud actualizada",
        message="El contratista actualizó los detalles de la solicitud. Revísala antes de cotizar.",
        booking_id=booking_id,
    )


def notify_booking_quoted(db: Session, contractor_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_quoted",
        title="Cotización recibida",
        message="El músico respondió tu solicitud con un precio. Revisa la cotización y confirma o rechaza.",
        booking_id=booking_id,
    )

    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.musician_profile import MusicianProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            musician_name = "El músico"
            if booking.musician_id:
                musician = (
                    db.query(MusicianProfile)
                    .filter(MusicianProfile.id == booking.musician_id)
                    .first()
                )
                if musician and (musician.stage_name or (musician.user and musician.user.fullname)):
                    musician_name = musician.stage_name or musician.user.fullname

            price_str = f"{booking.price_agreed:.2f}" if booking.price_agreed else "0.00"
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(
                    subject=str(contractor_user.id),
                    redirect_to=f"/contractor/bookings/{booking_id}",
                    version=contractor_user.token_version or 0,
                )
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"
            send_templated_email(
                db,
                slug="booking_quoted",
                to=contractor_user.email,
                context={
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "musician_name": musician_name,
                    "event_type": booking.event_type or "Presentación musical",
                    "price": price_str,
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=contractor_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Error enviando correo de cotización recibida: %s", exc
        )


def notify_booking_quote_updated(db: Session, contractor_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_quote_updated",
        title="Cotización actualizada",
        message="El músico modificó su cotización. Revisa los cambios y confirma o rechaza.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.musician_profile import MusicianProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            musician_name = "El músico"
            if booking.musician_id:
                musician = db.query(MusicianProfile).filter(MusicianProfile.id == booking.musician_id).first()
                if musician and musician.stage_name:
                    musician_name = musician.stage_name
            
            price_str = f"{booking.price_agreed:.2f}" if booking.price_agreed else "0.00"
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(subject=str(contractor_user.id), redirect_to=f"/contractor/bookings/{booking_id}", version=contractor_user.token_version or 0)
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"

            send_templated_email(
                db,
                slug="booking_quote_updated",
                to=contractor_user.email,
                context={
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "musician_name": musician_name,
                    "event_type": booking.event_type or "Presentación",
                    "price": price_str,
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=contractor_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email quote_updated: {exc}")

def notify_booking_quote_accepted(db: Session, musician_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=musician_user,
        type="booking_quote_accepted",
        title="Cotización aceptada",
        message="El contratista aceptó tu cotización. El contrato está listo para su revisión.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.contractor_profile import ContractorProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and musician_user.email and not musician_user.email.endswith("@guest.local"):
            contractor_name = "Cliente"
            if booking.contractor_id:
                contractor = db.query(ContractorProfile).filter(ContractorProfile.id == booking.contractor_id).first()
                if contractor and contractor.user and contractor.user.fullname:
                    contractor_name = contractor.user.fullname
            
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/musician/bookings/{booking_id}"
            
            send_templated_email(
                db,
                slug="booking_quote_accepted",
                to=musician_user.email,
                context={
                    "musician_name": musician_user.fullname or "Músico",
                    "contractor_name": contractor_name,
                    "event_type": booking.event_type or "Presentación",
                    "price": f"{booking.price_agreed:.2f}" if booking.price_agreed else "0.00",
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=musician_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email quote_accepted: {exc}")

def notify_booking_confirmed(db: Session, musician_user: User, booking_id: str, contractor_user: User = None) -> None:
    notify_user(
        db,
        user=musician_user,
        type="booking_confirmed",
        title="¡Reserva confirmada!",
        message="El pago fue aprobado exitosamente y la reserva está confirmada.",
        booking_id=booking_id,
    )
    if contractor_user:
        notify_user(
            db,
            user=contractor_user,
            type="booking_confirmed",
            title="¡Reserva confirmada!",
            message="Tu pago fue aprobado exitosamente y la reserva está confirmada.",
            booking_id=booking_id,
        )

    try:
        from app.models.booking import Booking
        from app.services.email.defaults import APP_NAME
        from app.core.config import settings
        from app.services.email.service import send_templated_email

        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if not booking:
            return

        # Musician Email
        if musician_user.email and not musician_user.email.endswith("@guest.local"):
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/musician/bookings/{booking_id}"
            send_templated_email(
                db,
                slug="booking_confirmed_musician",
                to=musician_user.email,
                context={
                    "musician_name": musician_user.fullname or "Músico",
                    "event_type": booking.event_type or "Evento",
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=musician_user.id,
                meta={"booking_id": booking_id},
            )

        # Contractor Email
        if contractor_user and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(
                    subject=str(contractor_user.id),
                    redirect_to=f"/contractor/bookings/{booking_id}",
                    version=contractor_user.token_version or 0,
                )
                action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"
            send_templated_email(
                db,
                slug="booking_confirmed_contractor",
                to=contractor_user.email,
                context={
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "event_type": booking.event_type or "Evento",
                    "app_name": APP_NAME,
                    "action_url": action_url_cont,
                },
                user_id=contractor_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Error enviando correos de confirmacion: %s", exc)

def notify_payment_validated(
    db: Session, contractor_user: User, musician_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="payment_validated",
        title="Reserva confirmada",
        message="Tu pago fue confirmado. Ya puedes coordinar detalles del evento.",
        booking_id=booking_id,
    )
    notify_user(
        db,
        user=musician_user,
        type="payment_validated",
        title="Reserva confirmada",
        message="El pago del contratista fue confirmado. La reserva quedó confirmada.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.models.musician_profile import MusicianProfile
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if not booking: return
        
        musician_name = "El músico"
        if booking.musician_id:
            musician = db.query(MusicianProfile).filter(MusicianProfile.id == booking.musician_id).first()
            if musician and musician.stage_name: musician_name = musician.stage_name
        
        if contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(subject=str(contractor_user.id), redirect_to=f"/contractor/bookings/{booking_id}", version=contractor_user.token_version or 0)
                action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"
            send_templated_email(
                db, slug="payment_validated_contractor", to=contractor_user.email,
                context={
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "musician_name": musician_name,
                    "event_type": booking.event_type or "Presentación",
                    "action_url": action_url_cont, "app_name": APP_NAME,
                }, user_id=contractor_user.id, meta={"booking_id": booking_id}
            )
            
        if musician_user.email and not musician_user.email.endswith("@guest.local"):
            action_url_mus = f"{settings.FRONTEND_URL.rstrip('/')}/musician/bookings/{booking_id}"
            send_templated_email(
                db, slug="payment_validated_musician", to=musician_user.email,
                context={
                    "musician_name": musician_user.fullname or "Músico",
                    "contractor_name": contractor_user.fullname or "Cliente",
                    "event_type": booking.event_type or "Presentación",
                    "action_url": action_url_mus, "app_name": APP_NAME,
                }, user_id=musician_user.id, meta={"booking_id": booking_id}
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email payment_validated: {exc}")

def notify_payment_rejected(
    db: Session,
    contractor_user: User,
    musician_user: User,
    booking_id: str,
    *,
    reason: str,
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="payment_rejected",
        title="Pago rechazado",
        message=f"Tu pago no pudo completarse: {reason}. Vuelve a intentarlo con Mercado Pago.",
        booking_id=booking_id,
    )
    notify_user(
        db,
        user=musician_user,
        type="payment_rejected",
        title="Pago rechazado",
        message="El pago de tu contratista no pudo completarse.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if not booking: return
        
        if contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(subject=str(contractor_user.id), redirect_to=f"/contractor/bookings/{booking_id}", version=contractor_user.token_version or 0)
                action_url_cont = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"
            send_templated_email(
                db, slug="payment_rejected", to=contractor_user.email,
                context={
                    "user_name": contractor_user.fullname or "Cliente",
                    "event_type": booking.event_type or "Presentación",
                    "reason": reason, "action_url": action_url_cont, "app_name": APP_NAME,
                }, user_id=contractor_user.id, meta={"booking_id": booking_id}
            )
            
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email payment_rejected: {exc}")

def notify_payment_released(db: Session, musician_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=musician_user,
        type="payment_released",
        title="Pago enviado",
        message="El pago de esta reserva ya fue enviado. Ya puedes verlo en tus ingresos.",
        booking_id=booking_id,
    )


def notify_booking_commitment_updated(
    db: Session,
    contractor_user: User,
    booking_id: str,
    *,
    notes: str | None = None,
) -> None:
    """Músico actualiza el compromiso: solo notifica al contratista (sin validación)."""
    base = (
        "El músico actualizó detalles del compromiso (ubicación u otros). "
        "Revisa la reserva."
    )
    if notes and notes.strip():
        base = f"{base} Nota: {notes.strip()[:120]}"
    notify_user(
        db,
        user=contractor_user,
        type="booking_commitment_updated",
        title="Compromiso actualizado",
        message=base,
        booking_id=booking_id,
    )


def notify_booking_change_requested(
    db: Session, musician_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=musician_user,
        type="booking_change_requested",
        title="Cambio solicitado en la reserva",
        message="El contratista propuso cambios (ubicación u otros detalles). Revísalos y acepta o rechaza.",
        booking_id=booking_id,
    )


def notify_booking_change_accepted(
    db: Session, contractor_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_change_accepted",
        title="Cambio aceptado",
        message="El músico aceptó los cambios que propusiste. La reserva se actualizó sin volver a firmar.",
        booking_id=booking_id,
    )


def notify_booking_change_rejected(
    db: Session, contractor_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_change_rejected",
        title="Cambio rechazado",
        message="El músico rechazó los cambios propuestos. La reserva continúa con los datos anteriores.",
        booking_id=booking_id,
    )


def notify_booking_requoted(
    db: Session, contractor_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_quoted",
        title="Nueva cotización por cambios",
        message="El músico actualizó el precio tras tus cambios. Revisa la nueva cotización.",
        booking_id=booking_id,
    )


def notify_booking_message(
    db: Session, target_user: User, booking_id: str, preview: str
) -> None:
    notify_user(
        db,
        user=target_user,
        type="booking_message",
        title="Nuevo mensaje en tu reserva",
        message=preview[:140],
        booking_id=booking_id,
    )


def notify_booking_event_started(
    db: Session, target_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=target_user,
        type="booking_event_started",
        title="Evento habilitado",
        message="La fase de evento quedó activa. Ya pueden compartir fotos y reacciones.",
        booking_id=booking_id,
    )


def notify_live_location_requested(
    db: Session,
    target_user: User,
    booking_id: str,
    from_party: str,
) -> None:
    who = {
        "leader": "El músico líder",
        "member": "Un integrante",
        "musician": "El músico",
        "contractor": "El contratista",
    }.get(from_party, "Un participante")
    notify_user(
        db,
        user=target_user,
        type="live_location_requested",
        title="Solicitud de ubicación",
        message=f"{who} te pide compartir tu ubicación en vivo durante el evento.",
        booking_id=booking_id,
    )


def notify_live_location_sharing(
    db: Session,
    target_user: User,
    booking_id: str,
    from_party: str,
) -> None:
    who = {
        "leader": "El músico líder",
        "member": "Un integrante",
        "musician": "El músico",
        "contractor": "El contratista",
    }.get(from_party, "Un participante")
    notify_user(
        db,
        user=target_user,
        type="live_location_sharing",
        title="Ubicación compartida",
        message=f"{who} empezó a compartir su ubicación. Ya puedes verla en el mapa.",
        booking_id=booking_id,
    )


def notify_booking_completed(
    db: Session, target_user: User, booking_id: str
) -> None:
    notify_user(
        db,
        user=target_user,
        type="booking_completed",
        title="Reserva finalizada",
        message="La contratación quedó cerrada. Gracias por usar la plataforma.",
        booking_id=booking_id,
    )


def notify_booking_review(
    db: Session, target_user: User, booking_id: str, preview: str
) -> None:
    notify_user(
        db,
        user=target_user,
        type="booking_review",
        title="Nueva reacción del evento",
        message=preview[:140],
        booking_id=booking_id,
    )


def notify_booking_rejected(
    db: Session,
    target_user: User,
    booking_id: str,
    *,
    by_role: str,
) -> None:
    role_label = "músico" if by_role == "musician" else ("administrador" if by_role == "admin" else "contratista")
    notify_user(
        db,
        user=target_user,
        type="booking_rejected",
        title="Solicitud rechazada",
        message=f"La solicitud fue rechazada por el {role_label}.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and target_user.email and not target_user.email.endswith("@guest.local"):
            path = "musician" if target_user.role.value == "musician" else "contractor"
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/{path}/bookings/{booking_id}"
            
            if target_user.role.value == "contractor" and not target_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(subject=str(target_user.id), redirect_to=f"/contractor/bookings/{booking_id}", version=target_user.token_version or 0)
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"

            send_templated_email(
                db,
                slug="booking_rejected",
                to=target_user.email,
                context={
                    "user_name": target_user.fullname or "Usuario",
                    "other_party_name": role_label,
                    "event_type": booking.event_type or "Presentación",
                    "price": f"{booking.price_agreed:.2f}" if booking.price_agreed else "0.00",
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=target_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email booking_rejected: {exc}")

def notify_booking_cancelled(
    db: Session,
    target_user: User,
    booking_id: str,
    *,
    by_role: str,
) -> None:
    role_label = "músico" if by_role == "musician" else ("administrador" if by_role == "admin" else "contratista")
    notify_user(
        db,
        user=target_user,
        type="booking_cancelled",
        title="Reserva cancelada",
        message=f"La reserva fue cancelada por el {role_label}.",
        booking_id=booking_id,
    )



    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email
        
        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and target_user.email and not target_user.email.endswith("@guest.local"):
            path = "musician" if target_user.role.value == "musician" else "contractor"
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/{path}/bookings/{booking_id}"
            
            if target_user.role.value == "contractor" and not target_user.password_hash:
                from app.core.jwt import create_magic_token
                magic_token = create_magic_token(subject=str(target_user.id), redirect_to=f"/contractor/bookings/{booking_id}", version=target_user.token_version or 0)
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"

            send_templated_email(
                db,
                slug="booking_cancelled",
                to=target_user.email,
                context={
                    "user_name": target_user.fullname or "Usuario",
                    "other_party_name": role_label,
                    "event_type": booking.event_type or "Presentación",
                    "price": f"{booking.price_agreed:.2f}" if booking.price_agreed else "0.00",
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=target_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(f"Error email booking_cancelled: {exc}")

def notify_profile_submitted(
    db: Session,
    *,
    user: User,
    profile_role: str,
    profile_id: str,
    display_name: str,
) -> None:
    role_label = "músico" if profile_role == "musician" else "contratista"
    notify_user(
        db,
        user=user,
        type="profile_submitted",
        title="Documento en revisión" if profile_role == "musician" else "Perfil enviado a revisión",
        message=(
            "Recibimos tu documento. Mientras lo revisamos, tu perfil sigue publicado y puedes recibir reservas."
            if profile_role == "musician"
            else "Recibimos tu solicitud de verificación. Te avisaremos cuando un administrador la revise."
        ),
        meta={"profile_id": profile_id, "profile_role": profile_role},
    )
    notify_admins(
        db,
        type="profile_review_requested",
        title=f"Nueva verificación de {role_label}",
        message=(
            f"{display_name} subió su documento de identidad para revisión."
            if profile_role == "musician"
            else f"{display_name} envió su perfil de {role_label} para revisión."
        ),
        meta={"profile_id": profile_id, "profile_role": profile_role},
    )


def notify_profile_approved(
    db: Session,
    *,
    user: User,
    profile_role: str,
    profile_id: str,
) -> None:
    role_label = "músico" if profile_role == "musician" else "contratista"
    notify_user(
        db,
        user=user,
        type="profile_approved",
        title="Identidad verificada" if profile_role == "musician" else "Perfil verificado",
        message=(
            "Aprobamos tu documento. Tu perfil ya muestra la etiqueta «Verificado»."
            if profile_role == "musician"
            else f"Tu perfil de {role_label} fue aprobado. Ya puedes usar todas las funciones de la plataforma."
        ),
        meta={"profile_id": profile_id, "profile_role": profile_role},
    )

    try:
        from app.core.config import settings
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        if user.email and not user.email.endswith("@guest.local"):
            dashboard_path = (
                "/musician/profile" if profile_role == "musician" else "/contractor/profile"
            )
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}{dashboard_path}"
            send_templated_email(
                db,
                slug="profile_approved",
                to=user.email,
                context={
                    "user_name": user.fullname or "Usuario",
                    "role_label": role_label.capitalize(),
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=user.id,
                meta={"profile_id": profile_id, "profile_role": profile_role},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Error enviando correo de perfil aprobado: %s", exc
        )


def notify_profile_rejected(
    db: Session,
    *,
    user: User,
    profile_role: str,
    profile_id: str,
    reason: str,
) -> None:
    role_label = "músico" if profile_role == "musician" else "contratista"
    notify_user(
        db,
        user=user,
        type="profile_rejected",
        title="No pudimos verificar tu documento" if profile_role == "musician" else "Perfil rechazado",
        message=(
            f"Motivo: {reason} Sube tu documento otra vez. Tu perfil sigue publicado."
            if profile_role == "musician"
            else f"Tu perfil necesita correcciones: {reason}"
        ),
        meta={
            "profile_id": profile_id,
            "profile_role": profile_role,
            "rejection_reason": reason,
        },
    )

    try:
        from app.core.config import settings
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        if user.email and not user.email.endswith("@guest.local"):
            dashboard_path = (
                "/musician/profile" if profile_role == "musician" else "/contractor/profile"
            )
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}{dashboard_path}"
            send_templated_email(
                db,
                slug="profile_rejected",
                to=user.email,
                context={
                    "user_name": user.fullname or "Usuario",
                    "role_label": role_label.capitalize(),
                    "reason": reason,
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=user.id,
                meta={
                    "profile_id": profile_id,
                    "profile_role": profile_role,
                    "rejection_reason": reason,
                },
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Error enviando correo de perfil rechazado: %s", exc
        )


def notify_profile_needs_resubmit(
    db: Session,
    *,
    user: User,
    profile_role: str,
    profile_id: str,
    reason: str | None = None,
) -> None:
    role_label = "músico" if profile_role == "musician" else "contratista"
    message = (
        f"Tu perfil requiere correcciones y una nueva revisión: {reason}"
        if reason
        else "Actualizaste tu perfil publicado. Vuelve a enviarlo para revisión para recuperar la verificación."
    )
    notify_user(
        db,
        user=user,
        type="profile_needs_resubmit",
        title="Verificación pendiente otra vez",
        message=message,
        meta={
            "profile_id": profile_id,
            "profile_role": profile_role,
            **({"rejection_reason": reason} if reason else {}),
        },
    )
    if reason:
        try:
            from app.core.config import settings
            from app.services.email.defaults import APP_NAME
            from app.services.email.service import send_templated_email

            if user.email and not user.email.endswith("@guest.local"):
                dashboard_path = (
                    "/musician/profile" if profile_role == "musician" else "/contractor/profile"
                )
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}{dashboard_path}"
                send_templated_email(
                    db,
                    slug="profile_rejected",
                    to=user.email,
                    context={
                        "user_name": user.fullname or "Usuario",
                        "role_label": role_label.capitalize(),
                        "reason": reason,
                        "app_name": APP_NAME,
                        "action_url": action_url,
                    },
                    user_id=user.id,
                    meta={"profile_id": profile_id, "profile_role": profile_role, "rejection_reason": reason},
                )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Error enviando correo de reenvío requerido: %s", exc)


def notify_profile_unpublished(
    db: Session,
    *,
    user: User,
    profile_role: str,
    profile_id: str,
    reason: str,
) -> None:
    role_label = "músico" if profile_role == "musician" else "contratista"
    notify_user(
        db,
        user=user,
        type="profile_unpublished",
        title="Perfil despublicado",
        message=f"Tu perfil de {role_label} dejó de estar visible en el directorio. Motivo: {reason}",
        meta={
            "profile_id": profile_id,
            "profile_role": profile_role,
            "rejection_reason": reason,
        },
    )
    try:
        from app.core.config import settings
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        if user.email and not user.email.endswith("@guest.local"):
            dashboard_path = (
                "/musician/profile" if profile_role == "musician" else "/contractor/profile"
            )
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}{dashboard_path}"
            send_templated_email(
                db,
                slug="profile_unpublished",
                to=user.email,
                context={
                    "user_name": user.fullname or "Usuario",
                    "role_label": role_label.capitalize(),
                    "reason": reason,
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=user.id,
                meta={"profile_id": profile_id, "profile_role": profile_role, "rejection_reason": reason},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Error enviando correo de perfil despublicado: %s", exc)


def notify_user_unverified(
    db: Session,
    *,
    user: User,
    reason: str,
) -> None:
    profile_role = "musician" if getattr(user, "role", None) and getattr(user.role, "value", user.role) == "musician" else "contractor"
    notify_user(
        db,
        user=user,
        type="account_unverified",
        title="Verificación de cuenta removida",
        message=f"Tu cuenta dejó de estar verificada y tu perfil no es visible públicamente. Motivo: {reason}",
        meta={"profile_role": profile_role, "reason": reason},
    )
    try:
        from app.core.config import settings
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        if user.email and not user.email.endswith("@guest.local"):
            dashboard_path = (
                "/musician/profile" if profile_role == "musician" else "/contractor/profile"
            )
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}{dashboard_path}"
            send_templated_email(
                db,
                slug="account_unverified",
                to=user.email,
                context={
                    "user_name": user.fullname or "Usuario",
                    "reason": reason,
                    "app_name": APP_NAME,
                    "action_url": action_url,
                },
                user_id=user.id,
                meta={"profile_role": profile_role, "reason": reason},
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Error enviando correo de cuenta desverificada: %s", exc)


def notify_complaint_opened(db: Session, musician_user: User, booking_id: str) -> None:
    notify_user(
        db,
        user=musician_user,
        type="booking_complaint_opened",
        title="Queja sobre un show finalizado",
        message="El contratista registró una queja. Revisa el detalle y acepta o presenta tu descargo.",
        booking_id=booking_id,
    )
    notify_admins(
        db,
        type="booking_complaint_opened",
        title="Nueva queja de reserva",
        message="Un contratista abrió una queja. Espera las respuestas antes de liquidar.",
        meta={"booking_id": booking_id},
    )


def notify_complaint_musician_update(
    db: Session,
    *,
    contractor_user: User,
    booking_id: str,
    accepted: bool,
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_complaint_musician_update",
        title="El músico respondió la queja" if not accepted else "El músico aceptó la queja",
        message=(
            "El músico aceptó la queja. El admin definirá los montos al liquidar."
            if accepted
            else "El músico presentó su descargo. El admin revisará y liquidará."
        ),
        booking_id=booking_id,
    )
    notify_admins(
        db,
        type="booking_complaint_musician_update",
        title="Queja lista para liquidar",
        message="Ambas partes ya respondieron. Define montos y liquida desde Tesorería.",
        meta={"booking_id": booking_id, "accepted": accepted},
    )


def notify_settlement_completed(
    db: Session,
    *,
    musician_user: User,
    contractor_user: User,
    booking_id: str,
    musician_amount: float,
    contractor_refund: float,
) -> None:
    from datetime import datetime
    from app.core.timezone import now_peru_naive

    paid_date_str = now_peru_naive().strftime("%d/%m/%Y")
    notify_user(
        db,
        user=musician_user,
        type="booking_settled",
        title="Pago autorizado",
        message=f"Te pagamos el {paid_date_str}. Monto pagado: S/ {musician_amount:.2f}.",
        booking_id=booking_id,
    )
    try:
        from app.core.config import settings
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        if musician_user.email and not musician_user.email.endswith("@guest.local") and musician_amount > 0:
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/musician/earnings"
            send_templated_email(
                db,
                slug="musician_payout_completed",
                to=musician_user.email,
                context={
                    "user_name": musician_user.fullname or "Músico",
                    "amount": f"{musician_amount:.2f}",
                    "paid_date": paid_date_str,
                    "booking_id": booking_id[:8],
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=musician_user.id,
                meta={"booking_id": booking_id, "musician_amount": musician_amount},
            )
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("Error enviando correo de desembolso al músico: %s", exc)
    if contractor_refund > 0:
        notify_user(
            db,
            user=contractor_user,
            type="booking_settled_refund",
            title="Devolución pendiente de transferencia",
            message=(
                f"El admin liquidó la disputa con una devolución de "
                f"S/ {contractor_refund:.2f}. Cuando envíen el comprobante "
                f"deberás validarlo."
            ),
            booking_id=booking_id,
        )


def notify_cancellation_refund_decision(
    db: Session,
    *,
    contractor_user: User,
    booking_id: str,
    amount: float,
) -> None:
    """Avisa al contratante la decisión del admin sobre el reembolso de su cancelación."""
    if amount > 0:
        notify_user(
            db,
            user=contractor_user,
            type="booking_refund_decision",
            title="Reembolso aprobado",
            message=(
                f"Aprobamos tu reembolso de S/ {amount:.2f}. Te lo transferiremos "
                f"y te avisaremos cuando salga."
            ),
            booking_id=booking_id,
        )
    else:
        notify_user(
            db,
            user=contractor_user,
            type="booking_refund_decision",
            title="Sin reembolso",
            message="Revisamos tu cancelación y no corresponde un reembolso.",
            booking_id=booking_id,
        )


def notify_cancellation_refund_sent(
    db: Session,
    *,
    contractor_user: User,
    booking_id: str,
    amount: float,
    reference: str,
) -> None:
    """Avisa (en la app y por correo) que el reembolso de la cancelación ya fue transferido."""
    notify_user(
        db,
        user=contractor_user,
        type="booking_refund_sent",
        title="Reembolso enviado",
        message=f"Te transferimos S/ {amount:.2f}. Referencia de la operación: {reference}.",
        booking_id=booking_id,
    )
    try:
        from app.core.config import settings
        from app.models.booking import Booking
        from app.services.email.defaults import APP_NAME
        from app.services.email.service import send_templated_email

        booking = db.query(Booking).filter(Booking.id == booking_id).first()
        if booking and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
            action_url = f"{settings.FRONTEND_URL.rstrip('/')}/contractor/bookings/{booking_id}"
            if not contractor_user.password_hash:
                from app.core.jwt import create_magic_token

                magic_token = create_magic_token(
                    subject=str(contractor_user.id),
                    redirect_to=f"/contractor/bookings/{booking_id}",
                    version=contractor_user.token_version or 0,
                )
                action_url = f"{settings.FRONTEND_URL.rstrip('/')}/api/v1/auth/magic-link/login?token={magic_token}"
            send_templated_email(
                db,
                slug="booking_refund_sent",
                to=contractor_user.email,
                context={
                    "user_name": contractor_user.fullname or "Usuario",
                    "amount": f"{amount:.2f}",
                    "reference": reference,
                    "event_type": booking.event_type or "Presentación",
                    "action_url": action_url,
                    "app_name": APP_NAME,
                },
                user_id=contractor_user.id,
                meta={"booking_id": booking_id},
            )
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("Error email booking_refund_sent: %s", exc)


def notify_refund_transfer_sent(
    db: Session,
    *,
    contractor_user: User,
    booking_id: str,
    amount: float,
) -> None:
    notify_user(
        db,
        user=contractor_user,
        type="booking_refund_transfer",
        title="Comprobante de devolución",
        message=(
            f"El admin registró la devolución de S/ {amount:.2f}. "
            f"Revisa el comprobante y valida para completar."
        ),
        booking_id=booking_id,
    )


def notify_refund_validated(
    db: Session,
    *,
    booking_id: str,
    amount: float,
    accepted: bool,
    reason: str | None = None,
) -> None:
    if accepted:
        notify_admins(
            db,
            type="booking_refund_validated",
            title="Devolución confirmada",
            message=(
                f"El contratista validó la devolución de S/ {amount:.2f}."
            ),
            meta={"booking_id": booking_id, "amount": amount},
        )
    else:
        detail = f" Motivo: {reason}" if reason else ""
        notify_admins(
            db,
            type="booking_refund_rejected",
            title="Devolución rechazada",
            message=(
                f"El contratista rechazó el comprobante de S/ {amount:.2f}."
                f"{detail} Debes volver a transferir."
            ),
            meta={"booking_id": booking_id, "amount": amount, "reason": reason},
        )





