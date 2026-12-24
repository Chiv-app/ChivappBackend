from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, object_session

from app.core.config import settings
from app.models.ensemble_member import (
    BookingMemberInvite,
    BookingMemberInviteStatus,
    BookingMemberPayout,
    EnsembleMember,
    EnsembleMemberStatus,
)
from app.models.musician_profile import AvailabilityType, MusicianProfile
from app.services.musician_profiles import resolve_active_profile
from app.models.oauth_account import OAuthAccount
from app.models.profile_status import ProfileStatus
from app.models.user import User, UserRole
from app.services.booking_notifications import notify_user
from app.services.uniqueness import (
    assert_phone_unique,
    next_available_musician_slug,
    next_available_stage_name,
)

PASSWORD_SETUP_TTL_DAYS = 14


def new_token() -> str:
    return secrets.token_urlsafe(32)


def password_setup_url(token: str) -> str:
    base = settings.FRONTEND_URL.rstrip("/")
    return f"{base}/set-password?token={token}"


def booking_respond_url(token: str) -> str:
    base = settings.FRONTEND_URL.rstrip("/")
    return f"{base}/invite/member/{token}"


def _hash_setup_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_password_setup_token(member: EnsembleMember) -> str:
    token = new_token()
    member.password_setup_token = _hash_setup_token(token)
    member.password_setup_expires_at = datetime.utcnow() + timedelta(
        days=PASSWORD_SETUP_TTL_DAYS
    )
    return token


def get_leader_musician_or_403(db: Session, user: User, *, require_group: bool = False) -> MusicianProfile:
    """El perfil activo del líder. Con `require_group`, además debe ser un grupo (los solistas no tienen equipo)."""
    if user.role != UserRole.musician:
        raise HTTPException(403, "Solo músicos pueden gestionar integrantes")
    profile = resolve_active_profile(db, user)
    if not profile:
        raise HTTPException(400, "Completa tu perfil de músico primero")
    if profile.status != ProfileStatus.published or not user.is_verified:
        raise HTTPException(
            403,
            "Tu perfil de músico debe estar verificado para gestionar integrantes",
        )
    if require_group and (profile.profile_type or "solo") != "group":
        raise HTTPException(
            400,
            "Solo los perfiles de grupo tienen integrantes. Cambia tu perfil a grupo en «Detalles de tu perfil».",
        )
    return profile


def is_ensemble_member_account(db, user: User) -> bool:
    """True si la cuenta es de una persona que solo existe como integrante de una agrupación.

    Un músico real (con su propio perfil) invitado por un líder no cuenta: sigue siendo músico y debe
    completar su propia guía. Quien fue dado de baja tampoco cuenta.
    """
    has_membership = (
        db.query(EnsembleMember.id)
        .filter(
            EnsembleMember.member_user_id == user.id,
            EnsembleMember.status != EnsembleMemberStatus.inactive,
        )
        .first()
        is not None
    )
    if not has_membership:
        return False
    profile = db.query(MusicianProfile.is_ensemble_only).filter(MusicianProfile.user_id == user.id).first()
    return bool(profile and profile[0])


def is_leader_managed_account(user: User | None) -> bool:
    """True solo si la cuenta es una cuenta sombra creada por la invitación del
    líder (sin contraseña, sin OAuth y con perfil solo de agrupación). Para
    cualquier cuenta real, el líder nunca debe ver enlaces con tokens: con ellos
    podría fijar la contraseña y tomar la cuenta."""
    if user is None or user.password_hash:
        return False
    db = object_session(user)
    if db is None:
        return False
    if db.query(OAuthAccount.id).filter(OAuthAccount.user_id == user.id).first():
        return False
    profile = db.query(MusicianProfile).filter(MusicianProfile.user_id == user.id).first()
    return bool(profile and profile.is_ensemble_only)


def serialize_member(member: EnsembleMember, *, include_invite_url: bool = False) -> dict:
    linked = member.member_user
    has_password = bool(linked and linked.password_hash)
    invite_url = None
    invite_expires_at = None
    invite_expired = False
    # Mientras no cree contraseña, la invitación sigue pendiente y el enlace
    # debe poder copiarse (aunque esté vencido: la UI pedirá regenerarlo).
    if member.password_setup_token and not has_password:
        invite_expires_at = member.password_setup_expires_at
        invite_expired = bool(
            invite_expires_at and invite_expires_at < datetime.utcnow()
        )
    leader = member.leader
    profile = getattr(member, "profile", None)
    group_name = (profile.stage_name if profile and profile.stage_name else None) or (
        leader.fullname if leader else None
    )
    solo_slug: str | None = None
    db = object_session(member)
    if db is not None and member.member_user_id and linked and linked.is_verified:
        solo_profile = (
            db.query(MusicianProfile.slug)
            .filter(
                MusicianProfile.user_id == member.member_user_id,
                MusicianProfile.profile_type == "solo",
                MusicianProfile.is_ensemble_only.is_(False),
                MusicianProfile.status == ProfileStatus.published,
                MusicianProfile.slug.isnot(None),
            )
            .order_by(MusicianProfile.is_primary.desc(), MusicianProfile.created_at.asc())
            .first()
        )
        if solo_profile and solo_profile[0]:
            solo_slug = solo_profile[0]
    return {
        "id": member.id,
        "email": member.email,
        "fullname": member.fullname,
        "phone": member.phone,
        "specialties": list(member.specialties or []),
        "notes": member.notes,
        "status": member.status.value if hasattr(member.status, "value") else member.status,
        # No se expone: revelaría al líder si el correo ya tiene una cuenta en Chivapp.
        "has_password": False,
        "invite_url": invite_url,
        "invite_expires_at": invite_expires_at,
        "invite_expired": invite_expired,
        "member_user_id": None,
        "leader_name": group_name,
        "profile_slug": solo_slug,
        "invited_at": member.invited_at,
        "joined_at": member.joined_at,
        "ended_by": member.ended_by,
        "ended_at": member.ended_at,
        "created_at": member.created_at,
        "updated_at": member.updated_at,
    }


def create_or_link_member_user(
    db: Session,
    *,
    leader: User,
    email: str,
    fullname: str,
    phone: str | None,
    specialties: list[str],
) -> User | None:
    from app.services.uniqueness import normalize_email

    email_norm = normalize_email(email)
    if not email_norm:
        raise HTTPException(400, "El correo electrónico es obligatorio")

    existing = (
        db.query(User)
        .filter(func.lower(User.email) == email_norm)
        .first()
    )
    if existing:
        if existing.id == leader.id:
            raise HTTPException(400, "No puedes agregarte a ti mismo como integrante")
        if existing.role != UserRole.musician:
            # Cuenta de contratante o admin: no se vincula ni se avisa a nadie, y el líder ve lo mismo que
            # con cualquier otro correo (así no puede averiguar qué correos existen).
            return None
        return existing

    phone_norm = assert_phone_unique(db, phone)
    user = User(
        email=email_norm,
        fullname=fullname,
        password_hash=None,
        role=UserRole.musician,
        phone=phone_norm,
        # Profile stays draft (not marketplace-listed); admin verification required to publish.
        is_verified=False,
        is_active=True,
    )
    db.add(user)
    db.flush()
    stage_name = next_available_stage_name(db, fullname)
    profile = MusicianProfile(
        user_id=user.id,
        stage_name=stage_name,
        slug=next_available_musician_slug(db, stage_name),
        genres=[],
        instruments=specialties,
        songs=[],
        repertoire=[],
        status=ProfileStatus.draft,
        is_ensemble_only=True,
    )
    db.add(profile)
    db.flush()
    return user


def find_password_setup_member(db: Session, token: str) -> EnsembleMember:
    token_hash = _hash_setup_token(token)
    member = (
        db.query(EnsembleMember)
        .filter(EnsembleMember.password_setup_token == token_hash)
        .first()
    )
    if not member:
        raise HTTPException(404, "Enlace de invitación no válido")
    if (
        member.password_setup_expires_at
        and member.password_setup_expires_at < datetime.utcnow()
    ):
        raise HTTPException(410, "El enlace expiró. Pide al líder que reenvíe la invitación")
    if not member.member_user_id and member.email:
        existing_user = (
            db.query(User)
            .filter(func.lower(User.email) == member.email.lower().strip())
            .first()
        )
        if existing_user:
            member.member_user_id = existing_user.id
            db.flush()
    if not member.member_user_id:
        raise HTTPException(400, "La invitación no está vinculada a una cuenta")
    invited = db.get(User, member.member_user_id)
    if invited is not None and invited.role != UserRole.musician:
        raise HTTPException(
            409,
            "Este correo ya se usa con otro tipo de cuenta y no puede ser integrante. "
            "Pide al líder que te invite con otro correo.",
        )
    return member


def activate_member_after_password(db: Session, member: EnsembleMember) -> None:
    member.status = EnsembleMemberStatus.active
    member.joined_at = member.joined_at or datetime.utcnow()
    member.password_setup_token = None
    member.password_setup_expires_at = None
    notify_leader_member_joined(db, member)


def notify_leader_member_joined(db: Session, member: EnsembleMember) -> None:
    leader = db.get(User, member.leader_user_id)
    if not leader:
        return
    notify_user(
        db,
        user=leader,
        type="ensemble_member_joined",
        title="Integrante aceptó unirse",
        message=f"{member.fullname} aceptó tu invitación y forma parte de tu agrupación.",
        meta={"ensemble_member_id": str(member.id)},
    )


def serialize_booking_invite(invite: BookingMemberInvite) -> dict:
    member = invite.ensemble_member
    booking = invite.booking
    profile = getattr(member, "profile", None) if member else None
    leader_name = (profile.stage_name if profile and profile.stage_name else None) or (
        member.leader.fullname if member and member.leader else None
    )
    return {
        "id": invite.id,
        "booking_id": invite.booking_id,
        "ensemble_member_id": invite.ensemble_member_id,
        "member_fullname": member.fullname if member else "",
        "member_email": member.email if member else "",
        "specialties": list(member.specialties or []) if member else [],
        "status": invite.status.value if hasattr(invite.status, "value") else invite.status,
        "respond_url": None,
        "invited_at": invite.invited_at,
        "responded_at": invite.responded_at,
        "event_type": booking.event_type if booking else None,
        "event_date": booking.event_date if booking else None,
        "start_time": booking.start_time if booking else None,
        "location_city": booking.location_city if booking else None,
        "location_address": booking.location_address if booking else None,
        "leader_name": leader_name,
    }


def serialize_payout(payout: BookingMemberPayout) -> dict:
    member = payout.ensemble_member
    return {
        "id": payout.id,
        "booking_id": invite_booking_id(payout),
        "ensemble_member_id": payout.ensemble_member_id,
        "member_fullname": member.fullname if member else "",
        "member_email": member.email if member else "",
        "amount": payout.amount,
        "currency": payout.currency,
        "status": payout.status.value if hasattr(payout.status, "value") else payout.status,
        "note": payout.note,
        "set_by_leader_at": payout.set_by_leader_at,
        "paid_at": payout.paid_at,
    }


def invite_booking_id(payout: BookingMemberPayout) -> UUID:
    return payout.booking_id


def get_member_for_leader(
    db: Session, *, leader_id: UUID, member_id: UUID
) -> EnsembleMember:
    member = (
        db.query(EnsembleMember)
        .filter(
            EnsembleMember.id == member_id,
            EnsembleMember.leader_user_id == leader_id,
        )
        .first()
    )
    if not member:
        raise HTTPException(404, "Integrante no encontrado")
    return member
