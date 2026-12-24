import uuid
from datetime import datetime
from sqlalchemy import Column, String, Boolean, Enum, Integer
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.db.session import Base
from app.db.types import UTCDateTime
import enum


class UserRole(str, enum.Enum):
    contractor = "contractor"
    musician = "musician"
    admin = "admin"


class User(Base):
    __tablename__ = "user"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, index=True, nullable=False)
    username = Column(String, unique=True, index=True, nullable=True)
    password_hash = Column(String, nullable=True)
    fullname = Column(String, nullable=True)

    role = Column(Enum(UserRole), nullable=False)

    phone = Column(String, nullable=True)
    profile_picture_url = Column(String, nullable=True)
    is_verified = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True, nullable=False)
    # Un administrador retiró el acceso: completar o publicar un perfil no lo devuelve.
    access_revoked_at = Column(UTCDateTime, nullable=True)

    email_verified_at = Column(UTCDateTime, nullable=True)
    email_verification_token = Column(String, nullable=True, unique=True, index=True)
    email_verification_expires_at = Column(UTCDateTime, nullable=True)
    password_reset_token = Column(String, nullable=True, unique=True, index=True)
    password_reset_expires_at = Column(UTCDateTime, nullable=True)

    login_otp_hash = Column(String, nullable=True)
    login_otp_expires_at = Column(UTCDateTime, nullable=True)
    login_otp_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    login_otp_last_sent_at = Column(UTCDateTime, nullable=True)
    login_otp_sent_count = Column(Integer, nullable=False, default=0, server_default="0")
    login_otp_window_started_at = Column(UTCDateTime, nullable=True)
    email_verification_sent_at = Column(UTCDateTime, nullable=True)
    email_verification_sent_count = Column(Integer, nullable=False, default=0, server_default="0")
    email_verification_window_started_at = Column(UTCDateTime, nullable=True)
    created_by_musician_id = Column(UUID(as_uuid=True), nullable=True)

    terms_accepted_at = Column(UTCDateTime, nullable=True)
    terms_accepted_ip = Column(String, nullable=True)

    created_at = Column(UTCDateTime, default=datetime.utcnow)
    updated_at = Column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_login_at = Column(UTCDateTime, nullable=True)
    # Se incrementa para invalidar todas las sesiones (cambio/reset de contraseña,
    # vinculación de cuenta social por email, "cerrar sesión en todos lados").
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    
    google_calendar_refresh_token = Column(String, nullable=True)

    def enable_account(self) -> None:
        """Habilita la cuenta para operar, salvo que un administrador le haya retirado el acceso."""
        if self.access_revoked_at is None:
            self.is_verified = True

    # Todos los perfiles artísticos de la persona (hasta el límite), el principal primero.
    musician_profiles = relationship(
        "MusicianProfile",
        back_populates="user",
        order_by="(MusicianProfile.is_primary.desc(), MusicianProfile.created_at.asc())",
    )

    # El perfil principal: el que usa el código que aún piensa en «el perfil de la persona».
    musician_profile = relationship(
        "MusicianProfile",
        primaryjoin="and_(User.id == MusicianProfile.user_id, MusicianProfile.is_primary.is_(True))",
        foreign_keys="MusicianProfile.user_id",
        uselist=False,
        viewonly=True,
    )

    contractor_profile = relationship(
        "ContractorProfile", back_populates="user", uselist=False
    )

    oauth_accounts = relationship(
        "OAuthAccount",
        back_populates="user",
        cascade="all, delete-orphan",
    )

    @property
    def registration_type(self) -> str:
        if self.oauth_accounts:
            provider = self.oauth_accounts[0].provider
            return str(getattr(provider, "value", provider))
        if self.email and self.email.endswith("@guest.local"):
            return "guest"
        return "chivapp"

