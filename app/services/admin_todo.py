"""«Por hacer» del administrador: lo pendiente en un solo sitio, con el dinero primero."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session, joinedload

from app.models.admin_audit_log import AdminAuditLog
from app.models.booking import Booking, BookingStatus
from app.models.booking_complaint import (
    REFUND_STATUS_AWAITING_TRANSFER,
    REFUND_STATUS_NEEDS_ATTENTION,
    REFUND_STATUS_NONE,
    REFUND_STATUS_REJECTED,
    BookingComplaint,
    BookingComplaintStatus,
)
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.payment import Payment, PaymentStatus
from app.models.payout_request import PayoutRequest
from app.models.profile_status import ProfileStatus
from app.models.support_ticket import SupportTicket, SupportTicketStatus
from app.schemas.admin_treasury import AdminTodoItemOut, AdminTodoOut, RefundTaskOut
from app.services.cancellation_policy import (
    REFUND_FAILED,
    REFUND_PENDING_APPROVAL,
    REFUND_PROCESSING,
)
from app.services.musician_payouts import PayoutRow, build_payout_queue, payout_destination
from app.services.profile_identity import identity_queue_filters

UNPAID_STATUSES = (
    BookingStatus.accepted,
    BookingStatus.contract_pending,
    BookingStatus.contract_signed,
)
# Un pago ya consultado a Mercado Pago sin resultado vuelve a la lista al día siguiente.
VERIFY_SNOOZE = timedelta(hours=24)

# Orden de la lista: el dinero primero.
KIND_ORDER = (
    "payment_verify",
    "refund_transfer",
    "refund_approval",
    "musician_payout",
    "payout_request",
    "complaint",
    "document_review",
    "support_ticket",
)

NEEDS_REFUND_REASONS = {
    "invalid_amount_or_currency": "El monto cobrado no coincide con lo acordado",
    "event_passed": "El pago llegó cuando el evento ya había pasado",
    "schedule_overlap": "Otro cliente confirmó antes ese horario",
    "duplicate_or_unpayable": "Pago duplicado o de una reserva ya cancelada",
}


def musician_display_name(musician: MusicianProfile | None) -> str | None:
    if musician is None:
        return None
    return musician.stage_name or (musician.user.fullname if musician.user else None)


def _contractor_user(booking: Booking):
    return booking.contractor.user if booking.contractor else None


def _with_parties(query):
    return query.options(
        joinedload(Booking.musician).joinedload(MusicianProfile.user),
        joinedload(Booking.contractor).joinedload(ContractorProfile.user),
    )


def _bookings_by_id(db: Session, ids) -> dict:
    ids = set(ids)
    if not ids:
        return {}
    return {b.id: b for b in _with_parties(db.query(Booking)).filter(Booking.id.in_(ids)).all()}


def list_refund_tasks(db: Session) -> list[RefundTaskOut]:
    """Reembolsos sin cerrar: por aprobar y por transferir. Salen al registrar el envío."""
    tasks: list[RefundTaskOut] = []

    def add(kind, key, booking, amount, since, *, payment_id=None, detail=None):
        user = _contractor_user(booking)
        tasks.append(
            RefundTaskOut(
                id=f"{kind}:{key}",
                kind=kind,
                booking_id=booking.id,
                payment_id=payment_id,
                event_type=booking.event_type or "Evento",
                event_date=booking.event_date,
                contractor_name=user.fullname if user else None,
                contractor_email=user.email if user else None,
                contractor_phone=user.phone if user else None,
                musician_name=musician_display_name(booking.musician),
                amount=float(amount or 0),
                detail=detail,
                since=since or booking.created_at or datetime.utcnow(),
            )
        )

    cancelled = (
        _with_parties(db.query(Booking))
        .filter(
            Booking.status == BookingStatus.cancelled,
            Booking.cancellation_refund_status.in_(
                [REFUND_PENDING_APPROVAL, REFUND_PROCESSING, REFUND_FAILED]
            ),
        )
        .all()
    )
    for booking in cancelled:
        approval = booking.cancellation_refund_status == REFUND_PENDING_APPROVAL
        add(
            "cancellation_approval" if approval else "cancellation_transfer",
            booking.id,
            booking,
            booking.cancellation_refund_amount,
            booking.cancelled_at or booking.updated_at,
        )

    complaints = (
        db.query(BookingComplaint)
        .filter(
            BookingComplaint.status == BookingComplaintStatus.settled,
            BookingComplaint.admin_contractor_refund > 0,
            BookingComplaint.refund_status.in_(
                [REFUND_STATUS_AWAITING_TRANSFER, REFUND_STATUS_REJECTED, REFUND_STATUS_NONE]
            ),
        )
        .all()
    )
    flagged = (
        db.query(Payment)
        .filter(
            Payment.gateway_metadata["needs_refund"].astext == "true",
            Payment.status != PaymentStatus.refunded,
        )
        .all()
    )
    bookings = _bookings_by_id(
        db, [c.booking_id for c in complaints] + [p.booking_id for p in flagged]
    )
    for complaint in complaints:
        booking = bookings.get(complaint.booking_id)
        if booking is None:
            continue
        rejected = complaint.refund_status == REFUND_STATUS_REJECTED
        add(
            "complaint_transfer",
            complaint.id,
            booking,
            complaint.admin_contractor_refund,
            complaint.settled_at,
            detail=(
                f"El cliente rechazó el comprobante: {complaint.refund_rejection_reason or 'sin motivo'}"
                if rejected
                else None
            ),
        )
    for payment in flagged:
        booking = bookings.get(payment.booking_id)
        if booking is None:
            continue
        code = str((payment.gateway_metadata or {}).get("needs_refund_reason") or "")
        add(
            "payment_return",
            payment.id,
            booking,
            payment.amount,
            payment.created_at,
            payment_id=payment.id,
            detail=NEEDS_REFUND_REASONS.get(code, "Pago que no corresponde a una reserva activa"),
        )
    return sorted(tasks, key=lambda t: t.since)


def pending_document_reviews(db: Session) -> list[AdminTodoItemOut]:
    """Documentos por revisar. Aislado a propósito: es el único punto que decide qué cuenta aquí."""
    musicians = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(*identity_queue_filters())
        .all()
    )
    contractors = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .filter(ContractorProfile.status == ProfileStatus.pending_review)
        .all()
    )
    rows = [
        (p, "Músico", musician_display_name(p), p.identity_submitted_at, "musicians")
        for p in musicians
    ] + [
        (p, "Cliente", p.user.fullname if p.user else None, p.submitted_at, "contractors")
        for p in contractors
    ]
    return [
        AdminTodoItemOut(
            id=f"document_review:{profile.id}",
            kind="document_review",
            title="Documento por revisar",
            subtitle=f"{label} · {name or 'Sin nombre'}",
            since=submitted_at or profile.submitted_at or profile.created_at or datetime.utcnow(),
            href=f"/admin/{path}?status=pending_review",
        )
        for profile, label, name, submitted_at, path in rows
    ]


def _payments_to_verify(db: Session) -> list[AdminTodoItemOut]:
    rows = (
        db.query(Payment)
        .join(Booking, Booking.id == Payment.booking_id)
        .filter(
            Booking.status.in_(UNPAID_STATUSES),
            Payment.payment_type.is_distinct_from("refund"),
            Payment.status == PaymentStatus.initiated,
        )
        .order_by(Payment.created_at.asc())
        .all()
    )
    rows = [
        p
        for p in rows
        if not (isinstance(p.gateway_metadata, dict) and p.gateway_metadata.get("needs_refund"))
    ]
    if not rows:
        return []
    checked = {
        (target_id, created_at)
        for target_id, created_at in db.query(AdminAuditLog.target_id, AdminAuditLog.created_at)
        .filter(
            AdminAuditLog.action == "payment.verify",
            AdminAuditLog.target_id.in_({str(p.booking_id) for p in rows}),
            AdminAuditLog.created_at >= datetime.utcnow() - VERIFY_SNOOZE,
        )
        .all()
    }
    bookings = _bookings_by_id(db, [p.booking_id for p in rows])
    latest: dict = {}
    for payment in rows:  # una fila por reserva: el intento más reciente
        latest[payment.booking_id] = payment
    items = []
    for booking_id, payment in latest.items():
        if any(t == str(booking_id) and at >= payment.created_at for t, at in checked):
            continue
        booking = bookings[booking_id]
        user = _contractor_user(booking)
        items.append(
            AdminTodoItemOut(
                id=f"payment_verify:{booking_id}",
                kind="payment_verify",
                title="Pago por verificar",
                subtitle=f"{booking.event_type or 'Evento'} · {user.fullname if user else 'Cliente'}",
                amount=float(payment.amount or 0),
                since=payment.created_at,
                href=f"/admin/bookings/{booking_id}",
                booking_id=booking_id,
                payment_id=payment.id,
            )
        )
    return items


def _musician_payouts(rows: list[PayoutRow]) -> list[AdminTodoItemOut]:
    items = []
    for row in rows:
        if not row.shows:
            continue
        count = len(row.shows)
        shows = "1 show" if count == 1 else f"{count} shows"
        destination = payout_destination(row.musician)
        requested = row.pending_request
        items.append(
            AdminTodoItemOut(
                id=f"musician_payout:{row.musician.id}",
                kind="musician_payout",
                title="Retiro por pagar" if requested else "Músico por pagar",
                subtitle=(
                    f"{musician_display_name(row.musician) or 'Músico'} · {shows} · "
                    f"{destination or 'Sin cuenta de cobro'}"
                ),
                amount=float(row.net),
                since=(
                    requested.created_at
                    if requested
                    else min(
                        (s.booking.updated_at or s.booking.created_at for s in row.shows)
                    )
                ),
                href=f"/admin/payments?tab=payables&musician={row.musician.id}",
                musician_id=row.musician.id,
                has_destination=destination is not None,
                account_requested_at=row.account_requested_at,
            )
        )
    return items


def _orphan_payout_requests(db: Session, rows: list[PayoutRow]) -> list[AdminTodoItemOut]:
    """Retiros pedidos cuyo músico ya no tiene nada por pagar: hay que cerrarlos con un motivo."""
    ready = {r.musician.id for r in rows if r.shows}
    pending = db.query(PayoutRequest).filter(PayoutRequest.status == "pending").all()
    pending = [r for r in pending if r.musician_id not in ready]
    if not pending:
        return []
    musicians = {
        m.id: m
        for m in db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id.in_({r.musician_id for r in pending}))
        .all()
    }
    return [
        AdminTodoItemOut(
            id=f"payout_request:{r.id}",
            kind="payout_request",
            title="Retiro por revisar",
            subtitle=(
                f"{musician_display_name(musicians.get(r.musician_id)) or 'Músico'} · "
                "no tiene shows listos para pagar"
            ),
            amount=float(r.amount or 0),
            since=r.created_at,
            href="/admin/payments?tab=payouts",
            musician_id=r.musician_id,
        )
        for r in pending
    ]


def _complaints(db: Session) -> list[AdminTodoItemOut]:
    rows = (
        db.query(BookingComplaint)
        .filter(
            (BookingComplaint.status != BookingComplaintStatus.settled)
            | (BookingComplaint.refund_status == REFUND_STATUS_NEEDS_ATTENTION)
        )
        .all()
    )
    bookings = _bookings_by_id(db, [c.booking_id for c in rows])
    items = []
    for complaint in rows:
        booking = bookings.get(complaint.booking_id)
        if booking is None:
            continue
        answered = complaint.status != BookingComplaintStatus.open
        items.append(
            AdminTodoItemOut(
                id=f"complaint:{complaint.id}",
                kind="complaint",
                title="Reclamo abierto",
                subtitle=(
                    f"{booking.event_type or 'Evento'} · "
                    f"{musician_display_name(booking.musician) or 'Músico'} · "
                    f"{'el músico ya respondió' if answered else 'el músico aún no responde'}"
                ),
                since=complaint.created_at,
                href=f"/admin/payments?tab=settlements&booking={booking.id}",
                booking_id=booking.id,
            )
        )
    return items


def _support_tickets(db: Session) -> list[AdminTodoItemOut]:
    rows = (
        db.query(SupportTicket)
        .options(joinedload(SupportTicket.user))
        .filter(SupportTicket.status != SupportTicketStatus.resolved)
        .all()
    )
    items = []
    for ticket in rows:
        text = " ".join((ticket.message or "").split())
        name = ticket.user.fullname if ticket.user else ticket.guest_name
        items.append(
            AdminTodoItemOut(
                id=f"support_ticket:{ticket.id}",
                kind="support_ticket",
                title=(
                    "Mensaje de soporte"
                    if ticket.status == SupportTicketStatus.open
                    else "Soporte en revisión"
                ),
                subtitle=f"{name or 'Sin nombre'} · «{text[:90]}{'…' if len(text) > 90 else ''}»",
                since=ticket.created_at,
                href=f"/admin/support?ticket={ticket.id}",
            )
        )
    return items


def build_admin_todo(db: Session) -> AdminTodoOut:
    rows = build_payout_queue(db)
    items = [
        *_payments_to_verify(db),
        *_musician_payouts(rows),
        *_orphan_payout_requests(db, rows),
        *_complaints(db),
        *pending_document_reviews(db),
        *_support_tickets(db),
    ]
    for task in list_refund_tasks(db):
        approval = task.kind == "cancellation_approval"
        items.append(
            AdminTodoItemOut(
                id=task.id,
                kind="refund_approval" if approval else "refund_transfer",
                title="Reembolso por aprobar" if approval else "Reembolso por transferir",
                subtitle=f"{task.event_type} · {task.contractor_name or 'Cliente'}",
                amount=task.amount,
                since=task.since,
                href=(
                    f"/admin/bookings/{task.booking_id}"
                    if approval
                    else "/admin/payments?tab=refunds"
                ),
                booking_id=task.booking_id,
                payment_id=task.payment_id,
                refund_kind=task.kind,
            )
        )
    order = {kind: i for i, kind in enumerate(KIND_ORDER)}
    items.sort(key=lambda i: (order[i.kind], i.since))
    counts: dict[str, int] = {}
    for item in items:
        counts[item.kind] = counts.get(item.kind, 0) + 1
    return AdminTodoOut(total=len(items), counts=counts, items=items)
