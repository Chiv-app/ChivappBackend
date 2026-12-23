"""Publicación y verificación de identidad son dos cosas distintas.

- Publicar: lo hace el propio músico con sus datos básicos. Revisar su documento nunca oculta su perfil,
  ni pausa sus enlaces o reservas.
- Verificar: la etiqueta «Verificado» solo la da un administrador al aprobar el documento. La identidad es de
  la persona, así que vale para todos sus perfiles.

Para retirar a alguien (por fraude, por ejemplo) se suspende su cuenta: `user.is_active = False`.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.models.musician_profile import MusicianProfile
from app.models.profile_status import ProfileStatus
from app.models.user import User
from app.services.booking_notifications import notify_profile_submitted

IDENTITY_NONE = "none"
IDENTITY_PENDING = "pending"
IDENTITY_APPROVED = "approved"
IDENTITY_REJECTED = "rejected"

IDENTITY_FIELDS = (
    "identity_status",
    "identity_rejection_reason",
    "identity_submitted_at",
    "identity_reviewed_at",
)


def is_identity_verified(profile: MusicianProfile) -> bool:
    return profile.identity_status == IDENTITY_APPROVED


def identity_queue_filters() -> list:
    """Documentos por revisar: uno por persona (su perfil principal), sin borradores."""
    return [
        MusicianProfile.identity_status == IDENTITY_PENDING,
        MusicianProfile.is_primary.is_(True),
        MusicianProfile.status != ProfileStatus.draft,
        MusicianProfile.is_ensemble_only.is_(False),
    ]


def _person_profiles(db: Session, profile: MusicianProfile) -> list[MusicianProfile]:
    others = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.user_id == profile.user_id, MusicianProfile.id != profile.id)
        .all()
    )
    return [profile, *others]


def _set_identity(
    db: Session,
    profile: MusicianProfile,
    status: str,
    *,
    reason: str | None = None,
    submitted_at: datetime | None = None,
    reviewed_at: datetime | None = None,
) -> None:
    for item in _person_profiles(db, profile):
        item.identity_status = status
        item.identity_rejection_reason = reason
        item.identity_reviewed_at = reviewed_at
        if submitted_at is not None:
            item.identity_submitted_at = submitted_at


def request_identity_review(db: Session, profile: MusicianProfile, user: User) -> None:
    """Pone el documento en la cola del administrador (o la vacía si ya no hay documento)."""
    if not profile.id_document_url:
        _set_identity(db, profile, IDENTITY_NONE)
        return
    _set_identity(db, profile, IDENTITY_PENDING, submitted_at=datetime.utcnow())
    if profile.status != ProfileStatus.draft:
        _notify_review(db, profile, user)


def _notify_review(db: Session, profile: MusicianProfile, user: User) -> None:
    notify_profile_submitted(
        db,
        user=user,
        profile_role="musician",
        profile_id=str(profile.id),
        display_name=profile.stage_name or user.fullname or user.email,
    )


def approve_identity(db: Session, profile: MusicianProfile) -> None:
    _set_identity(db, profile, IDENTITY_APPROVED, reviewed_at=datetime.utcnow())


def reject_identity(db: Session, profile: MusicianProfile, reason: str) -> None:
    _set_identity(db, profile, IDENTITY_REJECTED, reason=reason, reviewed_at=datetime.utcnow())


def publish_profile(db: Session, profile: MusicianProfile, user: User) -> None:
    """Publica un perfil con los datos básicos ya validados. No cambia su verificación."""
    now = datetime.utcnow()
    was_published = profile.status == ProfileStatus.published
    profile.status = ProfileStatus.published
    profile.submitted_at = profile.submitted_at or now
    profile.published_at = profile.published_at or now
    profile.rejection_reason = None
    if user.is_active and not was_published:
        # Si un administrador quitó el acceso a la cuenta con el perfil ya publicado, solo él lo devuelve.
        # `is_verified` es la cuenta habilitada para operar, no la etiqueta pública de identidad.
        user.is_verified = True
    if not was_published and profile.identity_status == IDENTITY_PENDING:
        _notify_review(db, profile, user)
