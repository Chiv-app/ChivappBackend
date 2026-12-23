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


def test_submit_publishes_and_leaves_the_document_in_the_review_queue(client: TestClient, db_session: Session):
    user, profile = _create_complete_musician(db_session, status=ProfileStatus.draft, is_verified=False)
    profile.identity_status = "pending"
    db_session.commit()
    _login(client, user)

    # GET /musician/me no debe autopublicar un borrador completo.
    me_res = client.get("/api/v1/profiles/musician/me")
    assert me_res.status_code == 200
    assert me_res.json()["status"] == "draft"

    sub_res = client.post("/api/v1/profiles/musician/submit")
    assert sub_res.status_code == 200, sub_res.text
    assert sub_res.json()["status"] == "published"
    assert sub_res.json()["identity_status"] == "pending"

    db_session.expire_all()
    assert db_session.get(User, user.id).is_verified is True
    # Publicado no es verificado: el público no ve la etiqueta hasta que se apruebe el documento.
    public = client.get(f"/api/v1/profiles/musicians/{profile.id}")
    assert public.status_code == 200, public.text
    assert public.json()["is_verified"] is False


def test_submit_without_basics_says_what_is_missing(client: TestClient, db_session: Session):
    user, profile = _create_complete_musician(db_session)
    profile.price_per_event = None
    db_session.commit()
    _login(client, user)

    res = client.post("/api/v1/profiles/musician/submit")
    assert res.status_code == 400
    assert "tarifa" in res.json()["detail"].lower()


def test_changing_the_legal_name_asks_for_review_again_without_unpublishing(client: TestClient, db_session: Session):
    user, profile = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    profile.identity_status = "approved"
    db_session.commit()
    _login(client, user)

    res_bio = client.put(
        "/api/v1/profiles/musician",
        json={"bio": "Nueva biografía comercial con más de cuarenta caracteres para eventos en todo el Perú."},
    )
    assert res_bio.status_code == 200, res_bio.text
    assert res_bio.json()["identity_status"] == "approved"

    res_name = client.put("/api/v1/profiles/musician", json={"fullname": "Carlos Alberto Quispe"})
    assert res_name.status_code == 200, res_name.text
    assert res_name.json()["status"] == "published"
    assert res_name.json()["identity_status"] == "pending"


def test_rejecting_the_document_keeps_the_profile_published(client: TestClient, db_session: Session):
    admin = _create_user(db_session, role=UserRole.admin, verified=True)
    user, profile = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    profile.identity_status = "pending"
    db_session.commit()
    _login(client, admin)

    queue = client.get("/api/v1/admin/musicians", params={"status": "pending_review"})
    assert str(profile.id) in [item["id"] for item in queue.json()]

    res = client.post(
        f"/api/v1/admin/musicians/{profile.id}/reject", json={"rejection_reason": "La foto está borrosa."}
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "published"
    assert res.json()["identity_status"] == "rejected"
    assert res.json()["identity_rejection_reason"] == "La foto está borrosa."

    db_session.expire_all()
    assert db_session.get(User, user.id).is_verified is True
    queue = client.get("/api/v1/admin/musicians", params={"status": "pending_review"})
    assert str(profile.id) not in [item["id"] for item in queue.json()]


def test_a_suspended_musician_cannot_be_booked(db_session: Session):
    """D10: suspender la cuenta corta las reservas, aunque el perfil siga publicado."""
    from app.services.profile_visibility import is_profile_public

    user, profile = _create_complete_musician(db_session, status=ProfileStatus.published, is_verified=True)
    assert is_profile_public(profile) is True
    user.is_active = False
    db_session.commit()
    assert is_profile_public(profile) is False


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


def test_a_client_can_edit_their_profile(client: TestClient, db_session: Session):
    from app.models.contractor_profile import ContractorProfile

    user = _create_user(db_session, role=UserRole.contractor, verified=True)
    db_session.add(ContractorProfile(user_id=user.id, status=ProfileStatus.published, city="Lima"))
    db_session.commit()
    _login(client, user)

    res = client.put("/api/v1/profiles/contractor", json={"city": "Cusco", "fullname": "Ana Rojas Vega"})
    assert res.status_code == 200, res.text
    assert res.json()["city"] == "Cusco"
    assert res.json()["status"] == "published"
