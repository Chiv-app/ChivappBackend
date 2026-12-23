"""La migración de identidad no deja a nadie oculto ni regala la etiqueta «Verificado»."""

import uuid
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.identity_migration import IDENTITY_STATEMENTS
from app.models.musician_profile import AvailabilityType, MusicianProfile
from app.models.profile_status import ProfileStatus
from app.models.user import User, UserRole

pytestmark = pytest.mark.db


def _profile(db: Session, *, status: ProfileStatus, document: str | None, published_at=None, **extra) -> MusicianProfile:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"mig_{suffix}@test.com",
        username=f"mig_{suffix}",
        fullname="Músico Antiguo",
        role=UserRole.musician,
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    db.flush()
    values = {"genres": ["Salsa"], "location_city": "Lima", "price_per_event": 500, **extra}
    profile = MusicianProfile(
        user_id=user.id,
        stage_name=f"Grupo {suffix}",
        slug=f"grupo-{suffix}",
        availability_type=AvailabilityType.both,
        status=status,
        published_at=published_at,
        id_document_url=document,
        **values,
    )
    db.add(profile)
    db.flush()
    return profile


def test_identity_backfill(db_session: Session):
    old = datetime(2026, 11, 1)
    new = datetime(2026, 12, 15)
    cases = {
        "revisado_antes": _profile(db_session, status=ProfileStatus.published, document="/dni.jpg", published_at=old),
        "activado_solo": _profile(db_session, status=ProfileStatus.published, document="/dni.jpg", published_at=new),
        "sin_documento": _profile(db_session, status=ProfileStatus.published, document=None, published_at=old),
        "en_revision": _profile(db_session, status=ProfileStatus.pending_review, document="/dni.jpg"),
        "rechazado": _profile(
            db_session, status=ProfileStatus.rejected, document="/dni.jpg", rejection_reason="Foto borrosa"
        ),
        "sin_tarifa": _profile(
            db_session, status=ProfileStatus.pending_review, document="/dni.jpg", price_per_event=None
        ),
        "criolla": _profile(db_session, status=ProfileStatus.draft, document=None, genres=["Criolla", "Salsa"]),
        "criolla_doble": _profile(
            db_session, status=ProfileStatus.draft, document=None, genres=["Criolla", "Música criolla"]
        ),
    }
    db_session.execute(text("ALTER TABLE musician_profile ALTER COLUMN identity_status DROP NOT NULL"))
    db_session.execute(text("UPDATE musician_profile SET identity_status = NULL"))
    # Dos pasadas: la migración corre en Alembic y también al arrancar la app.
    for _ in range(2):
        for statement in IDENTITY_STATEMENTS:
            db_session.execute(text(statement))
    db_session.expire_all()

    result = {name: (p.status.value, p.identity_status) for name, p in cases.items()}
    assert result == {
        "revisado_antes": ("published", "approved"),
        "activado_solo": ("published", "pending"),
        "sin_documento": ("published", "none"),
        "en_revision": ("published", "pending"),
        "rechazado": ("published", "rejected"),
        "sin_tarifa": ("draft", "pending"),
        "criolla": ("draft", "none"),
        "criolla_doble": ("draft", "none"),
    }
    assert cases["rechazado"].identity_rejection_reason == "Foto borrosa"
    assert cases["criolla"].genres == ["Música criolla", "Salsa"]
    assert cases["criolla_doble"].genres == ["Música criolla"]
