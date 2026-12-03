"""Pruebas de integración: revisión manual obligatoria, despublicación y desverificación con motivo."""

import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.jwt import create_access_token
from app.models.musician_profile import AvailabilityType, MusicianProfile
from app.models.notification import Notification
from app.models.profile_status import ProfileStatus
from app.models.user import User, UserRole

pytestmark = pytest.mark.db


def _create_user(db: Session, *, role: UserRole, verified: bool = False, email_verified: bool = True) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"{role.value}_{suffix}@test.com",
        username=f"user_{suffix}",
        fullname=f"Usuario {suffix}",
        role=role,
        is_active=True,
        is_verified=verified,
        email_verified_at=datetime.utcnow() if email_verified else None,
    )
    db.add(user)
    db.flush()
    return user


def _create_complete_musician(
    db: Session,
    *,
    status: ProfileStatus = ProfileStatus.draft,
    is_verified: bool = False,
    email_verified: bool = True,
) -> tuple[User, MusicianProfile]:
    user = _create_user(db, role=UserRole.musician, verified=is_verified, email_verified=email_verified)
    suffix = uuid.uuid4().hex[:8]
    profile = MusicianProfile(
        user_id=user.id,
        stage_name=f"Mariachi {suffix}",
        slug=f"mariachi-{suffix}",
        bio="Agrupación musical con más de diez años animando bodas, cumpleaños y eventos corporativos.",
        profile_image_url="https://example.com/foto.jpg",
        genres=["Mariachi"],
        instruments=["Voz", "Trompeta"],
        availability_type=AvailabilityType.both,
        location_city="Lima",
        price_per_event=500,
        id_document_url="/api/v1/uploads/private/dni-test.jpg",
        signature_image_url="/api/v1/uploads/private/firma-test.png",
        contract_template_body="<p>" + ("Cláusula de servicios musicales en Chivapp. " * 4) + "</p>",
        status=status,
        published_at=datetime.utcnow() if status == ProfileStatus.published else None,
    )
    db.add(profile)
    db.commit()
    return user, profile


def _login(client: TestClient, user: User) -> None:
    client.cookies.clear()
    client.cookies.set(
        "access_token",
        create_access_token(subject=str(user.id), role=user.role.value, version=user.token_version or 0),
    )


def test_submit_goes_to_pending_review_and_get_me_does_not_auto_publish(client: TestClient, db_session: Session):
    user, profile = _create_complete_musician(db_session, status=ProfileStatus.draft, is_verified=False)
    _login(client, user)

    # GET /musician/me no debe autopublicar un borrador completo.
    me_res = client.get("/api/v1/profiles/musician/me")
    assert me_res.status_code == 200
    assert me_res.json()["status"] == "draft"

    # POST /musician/submit lo deja en pending_review (revisión manual obligatoria).
    sub_res = client.post("/api/v1/profiles/musician/submit")
    assert sub_res.status_code == 200, sub_res.text
    assert sub_res.json()["status"] == "pending_review"

    db_session.expire_all()
    assert db_session.get(MusicianProfile, profile.id).status == ProfileStatus.pending_review
    assert db_session.get(User, user.id).is_verified is False


def test_submit_requires_verified_email(client: TestClient, db_session: Session):
    user, _ = _create_complete_musician(db_session, status=ProfileStatus.draft, is_verified=False, email_verified=False)
    _login(client, user)

    res = client.post("/api/v1/profiles/musician/submit")
    assert res.status_code == 400
    assert "correo electrónico" in res.json()["detail"].lower()


def test_published_profile_commercial_edit_stays_published_but_fullname_demotes(client: TestClient, db_session: Session):
    user, profile = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    _login(client, user)

    # Cambio comercial (bio / tarifa): sigue publicado.
    res_bio = client.put(
        "/api/v1/profiles/musician",
        json={"bio": "Nueva biografía comercial con más de cuarenta caracteres para eventos en todo el Perú."},
    )
    assert res_bio.status_code == 200, res_bio.text
    assert res_bio.json()["status"] == "published"

    # Cambio de nombre legal (fullname): vuelve a pending_review.
    res_name = client.put("/api/v1/profiles/musician", json={"fullname": "Carlos Alberto Quispe"})
    assert res_name.status_code == 200, res_name.text
    assert res_name.json()["status"] == "pending_review"


def test_admin_unpublish_requires_reason_notifies_and_stays_unpublished_on_reload(client: TestClient, db_session: Session):
    admin = _create_user(db_session, role=UserRole.admin, verified=True)
    musician_user, profile = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    db_session.commit()

    _login(client, admin)
    # Sin motivo -> 400.
    bad_res = client.post(f"/api/v1/admin/musicians/{profile.id}/moderate", json={"action": "unpublish", "reason": "   "})
    assert bad_res.status_code == 400

    # Con motivo -> 200 + notificación in-app.
    ok_res = client.post(
        f"/api/v1/admin/musicians/{profile.id}/moderate",
        json={"action": "unpublish", "reason": "La foto del DNI está borrosa y no se puede validar."},
    )
    assert ok_res.status_code == 200, ok_res.text
    assert ok_res.json()["status"] == "draft"
    assert ok_res.json()["rejection_reason"] == "La foto del DNI está borrosa y no se puede validar."

    notifs = db_session.query(Notification).filter(Notification.user_id == musician_user.id, Notification.type == "profile_unpublished").all()
    assert len(notifs) == 1
    assert "borrosa" in notifs[0].message

    # Al recargar el músico, NO se autopublica.
    _login(client, musician_user)
    me_res = client.get("/api/v1/profiles/musician/me")
    assert me_res.status_code == 200
    assert me_res.json()["status"] == "draft"
    assert me_res.json()["rejection_reason"] == "La foto del DNI está borrosa y no se puede validar."


def test_admin_unverify_user_requires_reason_and_notifies(client: TestClient, db_session: Session):
    admin = _create_user(db_session, role=UserRole.admin, verified=True)
    musician_user, _ = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    db_session.commit()

    _login(client, admin)
    bad_res = client.patch(f"/api/v1/admin/users/{musician_user.id}", json={"is_verified": False})
    assert bad_res.status_code == 400

    ok_res = client.patch(
        f"/api/v1/admin/users/{musician_user.id}",
        json={"is_verified": False, "reason": "Se requiere revalidación de identidad por reporte."},
    )
    assert ok_res.status_code == 200, ok_res.text
    assert ok_res.json()["is_verified"] is False

    notifs = db_session.query(Notification).filter(Notification.user_id == musician_user.id, Notification.type == "account_unverified").all()
    assert len(notifs) == 1
    assert "revalidación" in notifs[0].message
