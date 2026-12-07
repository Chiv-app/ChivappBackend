import hashlib
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api import deps
from app.api.booking_helpers import parse_uuid
from app.models.user import User
from app.models.notification import Notification
from app.schemas.notification import NotificationOut
from app.services.booking_notifications import mark_booking_notifications_read

router = APIRouter(prefix="/notifications", tags=["Notifications"])


class MarkReadByReferenceIn(BaseModel):
    booking_id: str | None = None
    types: list[str] | None = None


@router.get("/me", response_model=list[NotificationOut])
def list_my_notifications(
    request: Request,
    response: Response,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    unread_count = (
        db.query(Notification)
        .filter(
            Notification.user_id == current_user.id,
            Notification.is_read == False,  # noqa: E712
        )
        .count()
    )
    response.headers["X-Unread-Count"] = str(int(unread_count or 0))
    notifs = (
        db.query(Notification)
        .filter(Notification.user_id == current_user.id)
        .order_by(Notification.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    latest_marker = (
        f"{notifs[0].id}:{notifs[0].created_at.isoformat() if notifs[0].created_at else ''}"
        if notifs
        else "empty"
    )
    etag_raw = f"{current_user.id}:{unread_count}:{len(notifs)}:{latest_marker}:{skip}:{limit}"
    etag = f'W/"{hashlib.sha256(etag_raw.encode("utf-8")).hexdigest()[:16]}"'
    response.headers["ETag"] = etag
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "X-Unread-Count": str(int(unread_count or 0)),
            },
        )
    return notifs


@router.post("/read-all")
def mark_all_notifications_as_read(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    updated = (
        db.query(Notification)
        .filter(
            Notification.user_id == current_user.id,
            Notification.is_read == False,  # noqa: E712
        )
        .update({Notification.is_read: True}, synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "updated": int(updated or 0)}


@router.post("/read-by-reference")
def mark_notifications_read_by_reference(
    payload: MarkReadByReferenceIn,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Marca como leídas las notificaciones asociadas a una reserva o tipo al abrirla."""
    updated = 0
    types_tuple = tuple(t.strip() for t in (payload.types or []) if t and t.strip()) or None
    if payload.booking_id:
        booking_uuid = parse_uuid(payload.booking_id, "booking_id")
        updated = mark_booking_notifications_read(
            db,
            user_id=current_user.id,
            booking_id=booking_uuid,
            types=types_tuple,
        )
    elif types_tuple:
        updated = int(
            db.query(Notification)
            .filter(
                Notification.user_id == current_user.id,
                Notification.is_read == False,  # noqa: E712
                Notification.type.in_(types_tuple),
            )
            .update({Notification.is_read: True}, synchronize_session=False)
            or 0
        )
    db.commit()
    return {"ok": True, "updated": updated}


@router.post("/{notification_id}/read", response_model=NotificationOut)
def mark_notification_as_read(
    notification_id: str,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    notif = db.get(Notification, parse_uuid(notification_id, "notification_id"))
    if not notif:
        raise HTTPException(404, "Notificación no encontrada")

    if notif.user_id != current_user.id:
        raise HTTPException(403, "No puedes modificar esta notificación")

    notif.is_read = True
    db.commit()
    db.refresh(notif)
    return notif
