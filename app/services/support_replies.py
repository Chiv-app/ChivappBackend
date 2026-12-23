"""Entrega de respuestas de soporte: correo siempre que haya dirección y aviso en la app si hay cuenta."""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.email_log import EmailLog
from app.models.support_ticket import SupportTicket
from app.services.booking_notifications import mark_admin_notifications_read, notify_admins, notify_user
from app.services.email.defaults import APP_NAME
from app.services.email.service import send_templated_email

logger = logging.getLogger(__name__)

EMAIL_SLUG = "support_reply"
NEW_TICKET_TYPE = "support_ticket_created"


def notify_admins_new_ticket(db: Session, ticket: SupportTicket) -> None:
    name = ticket.user.fullname if ticket.user else ticket.guest_name
    text = " ".join((ticket.message or "").split())
    notify_admins(
        db,
        type=NEW_TICKET_TYPE,
        title="Nuevo mensaje de soporte",
        message=f"{name or 'Alguien'}: {text[:140]}{'…' if len(text) > 140 else ''}",
        meta={"ticket_id": str(ticket.id)},
    )


def deliver_support_reply(db: Session, ticket: SupportTicket) -> dict:
    """Envía la respuesta ya guardada. Devuelve qué salió de verdad (`email_status`)."""
    mark_admin_notifications_read(
        db, types=(NEW_TICKET_TYPE,), meta_key="ticket_id", meta_value=ticket.id
    )
    if ticket.user:
        text = " ".join((ticket.admin_response or "").split())
        notify_user(
            db,
            user=ticket.user,
            type="support_reply",
            title="Respondimos tu mensaje",
            message=f"{text[:200]}{'…' if len(text) > 200 else ''}",
            meta={"ticket_id": str(ticket.id)},
        )
    db.commit()

    recipient = (ticket.user.email if ticket.user else ticket.guest_email) or ""
    email_status = "skipped"
    if recipient:
        try:
            log = send_templated_email(
                db,
                slug=EMAIL_SLUG,
                to=recipient,
                context={
                    "user_name": (ticket.user.fullname if ticket.user else ticket.guest_name)
                    or "Usuario",
                    "message": ticket.message or "",
                    "response": ticket.admin_response or "",
                    "action_url": settings.FRONTEND_URL.rstrip("/"),
                    "app_name": APP_NAME,
                },
                user_id=ticket.user_id,
                meta={"ticket_id": str(ticket.id)},
            )
            email_status = log.status
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning("Error enviando respuesta de soporte %s: %s", ticket.id, exc)
            email_status = "failed"
    return {"email_status": email_status, "notified_in_app": ticket.user_id is not None}


def support_reply_delivery(db: Session, tickets: list[SupportTicket]) -> dict:
    """Último envío de cada ticket ya respondido, para que la lista diga la verdad al recargar."""
    answered = {str(t.id): t for t in tickets if t.admin_response}
    if not answered:
        return {}
    ticket_id = EmailLog.meta["ticket_id"].astext
    statuses = {
        tid: status
        for tid, status in db.query(ticket_id, EmailLog.status)
        .filter(EmailLog.template_slug == EMAIL_SLUG, ticket_id.in_(answered.keys()))
        .order_by(EmailLog.created_at.asc())
        .all()
    }
    return {
        t.id: {
            "email_status": statuses.get(tid),
            # Las respuestas anteriores a este cambio no enviaron nada.
            "notified_in_app": t.user_id is not None and tid in statuses,
        }
        for tid, t in answered.items()
    }
