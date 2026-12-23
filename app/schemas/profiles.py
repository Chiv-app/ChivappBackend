from datetime import datetime
from typing import Any
from uuid import UUID
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.musician_profile import AvailabilityType
from app.models.profile_status import ProfileStatus
from app.services.profile_details import GroupSize, ProfileDetails, ProfileType


class PlatformStatsOut(BaseModel):
    musicians_count: int
    completed_bookings_count: int
    average_rating: float | None = None


class ValidationStepOut(BaseModel):
    id: int
    key: str
    label: str
    completed: bool
    missing: list[str] = Field(default_factory=list)
    required: bool = True


class ProfileValidationOut(BaseModel):
    status: ProfileStatus
    current_step: int
    steps: list[ValidationStepOut]
    can_submit: bool
    is_public: bool
    is_ensemble_only: bool = False
    is_listed: bool = True
    # Solo músicos: none, pending, approved o rejected.
    identity_status: str | None = None


class ProfileReviewAction(BaseModel):
    rejection_reason: str | None = None


class RepertoireItem(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: str | None = None

    @field_validator("youtube_url", mode="before")
    @classmethod
    def _validate_youtube_url(cls, value):
        return validate_safe_public_url(value)


def normalize_safe_public_url_for_output(value: str | None) -> str | None:
    if value is None or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if not lower.startswith(("https://", "http://", "/")) and "." in lower.split("/")[0] and ":" not in lower.split("/")[0]:
        cleaned = f"https://{cleaned}"
    try:
        return validate_safe_public_url(cleaned)
    except ValueError:
        return None


class RepertoireItemOut(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: str | None = None

    @field_validator("youtube_url", mode="before")
    @classmethod
    def _normalize_youtube_url(cls, value):
        return normalize_safe_public_url_for_output(value)


def validate_safe_public_url(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("URL inválida")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 500:
        raise ValueError("La URL supera la longitud máxima permitida (500 caracteres)")
    lower = cleaned.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "file:", "blob:")):
        raise ValueError("Esquema de URL no permitido")
    if lower.startswith("/uploads/private/"):
        raise ValueError("No se permite publicar archivos privados en campos públicos")
    if not (lower.startswith("https://") or lower.startswith("http://") or lower.startswith("/uploads/")):
        raise ValueError("La URL debe comenzar con https:// o /uploads/")
    return cleaned


def _validate_safe_public_url_list(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    out: list[str] = []
    for item in values:
        checked = validate_safe_public_url(item)
        if checked:
            out.append(checked)
    return out


def validate_private_upload_url(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("URL de archivo privado inválida")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 500 or ".." in cleaned:
        raise ValueError("URL de archivo privado inválida")
    if not cleaned.startswith("/uploads/private/"):
        raise ValueError("Los documentos de identidad y firmas deben subirse como archivos privados (/uploads/private/)")
    return cleaned


# ---------- MUSICIAN PROFILE ----------

class MusicianProfileBase(BaseModel):
    is_ensemble_only: bool = False
    profile_type: ProfileType = "solo"
    group_size: GroupSize | None = None
    details: ProfileDetails = Field(default_factory=ProfileDetails)
    stage_name: str | None = None
    bio: str | None = None
    genres: list[str] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    songs: list[str] = Field(default_factory=list)
    repertoire: list[RepertoireItem] = Field(default_factory=list)
    price_per_hour: float | None = Field(default=None, gt=0, le=1_000_000)
    price_per_event: float | None = Field(default=None, gt=0, le=1_000_000)
    portfolio_description: str | None = None
    location_city: str | None = None
    location_zone: str | None = None
    coverage_center_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    coverage_center_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    coverage_rings: list[dict[str, Any]] = Field(default_factory=list)
    availability_type: AvailabilityType | None = None
    profile_image_url: str | None = None
    gallery_images: list[str] = Field(default_factory=list)
    videos: list[str] = Field(default_factory=list)
    showreel_video_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    tiktok_url: str | None = None
    youtube_channel_url: str | None = None
    spotify_url: str | None = None
    website_url: str | None = None
    id_document_url: str | None = None
    contract_template_title: str | None = None
    contract_template_body: str | None = None
    contract_pdf_url: str | None = None
    signature_image_url: str | None = None
    # Payout fields
    payout_method: str | None = None
    payout_bank_name: str | None = None
    payout_account_number: str | None = None
    payout_cci: str | None = None
    payout_phone: str | None = None
    payout_beneficiary_name: str | None = None
    payout_beneficiary_document: str | None = None
    payout_mp_email: str | None = None


def _validate_bounded_str_list(
    values: list[str] | None,
    *,
    max_items: int = 100,
    max_item_length: int = 200,
) -> list[str] | None:
    if values is None:
        return None
    if len(values) > max_items:
        raise ValueError(f"La lista no puede superar los {max_items} elementos.")
    out: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError("Elemento de lista inválido.")
        if len(item) > max_item_length:
            raise ValueError(
                f"Cada elemento no puede superar los {max_item_length} caracteres."
            )
        out.append(item)
    return out


class MusicianProfileCreate(MusicianProfileBase):
    stage_name: str = Field(max_length=150)
    bio: str | None = Field(default=None, max_length=5000)
    portfolio_description: str | None = Field(default=None, max_length=5000)
    contract_template_title: str | None = Field(default=None, max_length=255)
    contract_template_body: str | None = Field(default=None, max_length=100_000)

    @field_validator("genres", "instruments", "songs", mode="after")
    @classmethod
    def _validate_create_bounded_lists(cls, value):
        return _validate_bounded_str_list(value) or []

    @field_validator("repertoire", mode="after")
    @classmethod
    def _validate_create_repertoire_len(cls, value):
        if value and len(value) > 200:
            raise ValueError("El repertorio no puede superar las 200 canciones.")
        return value

    @field_validator("id_document_url", "signature_image_url", mode="before")
    @classmethod
    def _validate_create_private_urls(cls, value):
        return validate_private_upload_url(value)

    @field_validator(
        "profile_image_url",
        "showreel_video_url",
        "instagram_url",
        "facebook_url",
        "tiktok_url",
        "youtube_channel_url",
        "spotify_url",
        "website_url",
        mode="before",
    )
    @classmethod
    def _validate_create_urls(cls, value):
        return validate_safe_public_url(value)

    @field_validator("gallery_images", "videos", mode="before")
    @classmethod
    def _validate_create_url_lists(cls, value):
        return _validate_safe_public_url_list(value) or []


class MusicianProfileUpdate(BaseModel):
    @field_validator(
        "profile_image_url",
        "showreel_video_url",
        "instagram_url",
        "facebook_url",
        "tiktok_url",
        "youtube_channel_url",
        "spotify_url",
        "website_url",
        mode="before",
    )
    @classmethod
    def _validate_update_urls(cls, value):
        return validate_safe_public_url(value)

    @field_validator("gallery_images", "videos", mode="before")
    @classmethod
    def _validate_update_url_lists(cls, value):
        return _validate_safe_public_url_list(value)
    is_ensemble_only: bool | None = None
    profile_type: ProfileType | None = None
    group_size: GroupSize | None = None
    details: ProfileDetails | None = None

    @field_validator("id_document_url", "signature_image_url", mode="before")
    @classmethod
    def _validate_update_private_urls(cls, value):
        return validate_private_upload_url(value)
    stage_name: str | None = Field(default=None, max_length=150)
    username: str | None = Field(default=None, max_length=80)
    fullname: str | None = Field(default=None, max_length=150)
    phone: str | None = Field(default=None, max_length=30)
    bio: str | None = Field(default=None, max_length=5000)
    genres: list[str] | None = None
    instruments: list[str] | None = None
    songs: list[str] | None = None
    repertoire: list[RepertoireItem] | None = None
    price_per_hour: float | None = Field(default=None, gt=0, le=1_000_000)
    price_per_event: float | None = Field(default=None, gt=0, le=1_000_000)
    portfolio_description: str | None = Field(default=None, max_length=5000)
    location_city: str | None = Field(default=None, max_length=120)
    location_zone: str | None = Field(default=None, max_length=120)
    coverage_center_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    coverage_center_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    coverage_rings: list[dict[str, Any]] | None = None
    availability_type: AvailabilityType | None = None
    profile_image_url: str | None = None
    gallery_images: list[str] | None = None
    videos: list[str] | None = None
    showreel_video_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    tiktok_url: str | None = None
    youtube_channel_url: str | None = None
    spotify_url: str | None = None
    website_url: str | None = None
    id_document_url: str | None = None
    contract_template_title: str | None = Field(default=None, max_length=255)
    contract_template_body: str | None = Field(default=None, max_length=100_000)
    signature_image_url: str | None = None
    payout_method: str | None = None
    payout_bank_name: str | None = None
    payout_account_number: str | None = None
    payout_cci: str | None = None
    payout_phone: str | None = None
    payout_beneficiary_name: str | None = None
    payout_beneficiary_document: str | None = None
    payout_mp_email: str | None = None

    @field_validator("genres", "instruments", "songs", mode="after")
    @classmethod
    def _validate_update_bounded_lists(cls, value):
        return _validate_bounded_str_list(value)

    @field_validator("repertoire", mode="after")
    @classmethod
    def _validate_update_repertoire_len(cls, value):
        if value is not None and len(value) > 200:
            raise ValueError("El repertorio no puede superar las 200 canciones.")
        return value

    @field_validator("contract_template_body", mode="after")
    @classmethod
    def _sanitize_contract_body(cls, value: str | None) -> str | None:
        from app.services.html_sanitizer import sanitize_contract_html

        return sanitize_contract_html(value)



def _sync_songs_and_repertoire(
    songs: list[str],
    repertoire: list,
) -> tuple[list[str], list]:
    if repertoire:
        titles = [item.title for item in repertoire]
        return titles, repertoire
    if songs:
        items = [RepertoireItemOut(title=title) for title in songs if title]
        return songs, items
    return [], []


class PublicTeamMemberOut(BaseModel):
    """Integrante activo de un grupo, tal como se muestra en su perfil público."""

    name: str
    specialties: list[str] = Field(default_factory=list)
    # Perfil de solista publicado de ese integrante, si lo tiene.
    profile_slug: str | None = None


class PublicGroupLinkOut(BaseModel):
    """Grupo publicado en el que toca esta persona."""

    name: str
    slug: str


class MusicianProfileOut(MusicianProfileBase):
    id: UUID
    user_id: UUID
    # Salida tolerante: un dato antiguo que ya no encaje con el esquema no debe romper el perfil.
    details: dict[str, Any] = Field(default_factory=dict)
    members: list[PublicTeamMemberOut] = Field(default_factory=list)
    plays_with: list[PublicGroupLinkOut] = Field(default_factory=list)
    is_primary: bool = True
    repertoire: list[RepertoireItemOut] = Field(default_factory=list)
    stage_name: str | None = None
    slug: str | None = None
    username: str | None = None
    fullname: str | None = None
    email: str | None = None
    status: ProfileStatus
    submitted_at: datetime | None = None
    published_at: datetime | None = None
    rejection_reason: str | None = None
    # Verificación del documento, independiente de la publicación: none, pending, approved o rejected.
    identity_status: str = "none"
    identity_rejection_reason: str | None = None
    identity_submitted_at: datetime | None = None
    price_per_hour: Decimal | None = None
    price_per_event: Decimal | None = None
    rating_avg: float | None = None
    rating_count: int | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @field_validator(
        "showreel_video_url",
        "instagram_url",
        "facebook_url",
        "tiktok_url",
        "youtube_channel_url",
        "spotify_url",
        "website_url",
        mode="before",
    )
    @classmethod
    def _normalize_output_urls(cls, value):
        return normalize_safe_public_url_for_output(value)

    @field_validator(
        "genres",
        "instruments",
        "songs",
        "repertoire",
        "gallery_images",
        "videos",
        mode="before",
    )
    @classmethod
    def normalize_list_fields(cls, value):
        return value or []

    @field_validator("details", mode="before")
    @classmethod
    def _normalize_details(cls, value):
        return value or {}

    @model_validator(mode="after")
    def sync_repertoire(self):
        songs, repertoire = _sync_songs_and_repertoire(self.songs, self.repertoire)
        self.songs = songs
        self.repertoire = repertoire
        return self


class MusicianProfileSummaryOut(BaseModel):
    """Una fila del selector de perfiles de la persona."""

    id: UUID
    stage_name: str | None = None
    slug: str | None = None
    profile_type: str = "solo"
    group_size: str | None = None
    status: ProfileStatus
    identity_status: str = "none"
    is_primary: bool = False
    profile_image_url: str | None = None


class MusicianProfileListOut(BaseModel):
    id: UUID
    stage_name: str | None = None
    slug: str | None = None
    profile_type: str = "solo"
    group_size: str | None = None
    bio: str | None = None
    genres: list[str]
    instruments: list[str]
    songs: list[str]
    repertoire: list[RepertoireItemOut] = Field(default_factory=list)
    price_per_hour: float | None
    price_per_event: float | None
    availability_type: AvailabilityType | None = None
    location_city: str | None
    location_zone: str | None
    rating_avg: float | None
    rating_count: int | None
    profile_image_url: str | None
    gallery_images: list[str]
    videos: list[str]
    showreel_video_url: str | None = None
    is_verified: bool = True

    model_config = {"from_attributes": True}

    @field_validator("showreel_video_url", mode="before")
    @classmethod
    def _normalize_list_showreel_url(cls, value):
        return normalize_safe_public_url_for_output(value)

    @field_validator(
        "genres",
        "instruments",
        "songs",
        "repertoire",
        "gallery_images",
        "videos",
        mode="before",
    )
    @classmethod
    def normalize_list_fields(cls, value):
        return value or []

    @model_validator(mode="after")
    def sync_repertoire(self):
        songs, repertoire = _sync_songs_and_repertoire(self.songs, self.repertoire)
        self.songs = songs
        self.repertoire = repertoire
        return self


class MusicianPublicReviewOut(BaseModel):
    id: UUID
    rating: int
    comment: str
    author_label: str
    event_type: str | None = None
    created_at: datetime


class MusicianProfilePublicOut(BaseModel):
    id: UUID
    stage_name: str | None = None
    slug: str | None = None
    profile_type: str = "solo"
    group_size: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    # Integrantes activos (solo en grupos) y grupos en los que toca (solo en perfiles de solista).
    members: list[PublicTeamMemberOut] = Field(default_factory=list)
    plays_with: list[PublicGroupLinkOut] = Field(default_factory=list)
    bio: str | None
    genres: list[str]
    instruments: list[str]
    songs: list[str]
    repertoire: list[RepertoireItemOut] = Field(default_factory=list)
    price_per_hour: float | None
    price_per_event: float | None
    portfolio_description: str | None
    location_city: str | None
    location_zone: str | None
    availability_type: AvailabilityType | None
    rating_avg: float | None
    rating_count: int | None
    profile_image_url: str | None
    gallery_images: list[str]
    videos: list[str]
    showreel_video_url: str | None = None
    is_verified: bool = True
    instagram_url: str | None = None
    facebook_url: str | None = None
    tiktok_url: str | None = None
    youtube_channel_url: str | None = None
    spotify_url: str | None = None
    website_url: str | None = None
    reviews: list[MusicianPublicReviewOut] = Field(default_factory=list)

    model_config = {"from_attributes": True}

    @field_validator(
        "showreel_video_url",
        "instagram_url",
        "facebook_url",
        "tiktok_url",
        "youtube_channel_url",
        "spotify_url",
        "website_url",
        mode="before",
    )
    @classmethod
    def _normalize_public_urls(cls, value):
        return normalize_safe_public_url_for_output(value)

    @field_validator(
        "genres",
        "instruments",
        "songs",
        "repertoire",
        "gallery_images",
        "videos",
        mode="before",
    )
    @classmethod
    def normalize_list_fields(cls, value):
        return value or []

    @model_validator(mode="after")
    def sync_repertoire(self):
        songs, repertoire = _sync_songs_and_repertoire(self.songs, self.repertoire)
        self.songs = songs
        self.repertoire = repertoire
        return self


class ContractorPublicRecommendationOut(BaseModel):
    id: UUID
    rating: int
    comment: str
    musician_name: str
    created_at: datetime


class ContractorProfilePublicOut(BaseModel):
    id: UUID
    fullname: str
    bio: str | None = None
    city: str | None = None
    rating_avg: float | None = None
    rating_count: int | None = None
    is_verified: bool = True
    recommendations: list[ContractorPublicRecommendationOut] = Field(
        default_factory=list
    )


class MusicianProfileAdminOut(MusicianProfileOut):
    user_email: str | None = None
    user_fullname: str | None = None
    user_phone: str | None = None
    # Los demás perfiles de la misma persona: la identidad se verifica una sola vez, el contenido por perfil.
    other_profiles: list[MusicianProfileSummaryOut] = Field(default_factory=list)
    identity_already_verified: bool = False


class MusicianContractGenerateOut(BaseModel):
    contract_pdf_url: str


class ContractorContractGenerateOut(BaseModel):
    contract_pdf_url: str


# ---------- CONTRACTOR PROFILE ----------

class ContractorProfileBase(BaseModel):
    bio: str | None = None
    preferences: list[str] = Field(default_factory=list)
    document_type: str | None = None
    document_number: str | None = None
    address: str | None = None
    city: str | None = None
    id_document_url: str | None = None
    contract_template_title: str | None = None
    contract_template_body: str | None = None
    contract_pdf_url: str | None = None


class ContractorProfileCreate(ContractorProfileBase):
    @field_validator("id_document_url", mode="before")
    @classmethod
    def _validate_contractor_create_private_url(cls, value):
        return validate_private_upload_url(value)
    pass


class ContractorProfileUpdate(BaseModel):
    @field_validator("id_document_url", mode="before")
    @classmethod
    def _validate_contractor_update_private_url(cls, value):
        return validate_private_upload_url(value)
    username: str | None = None
    fullname: str | None = None
    phone: str | None = None
    bio: str | None = None
    preferences: list[str] | None = None
    document_type: str | None = None
    document_number: str | None = None
    address: str | None = None
    city: str | None = None
    id_document_url: str | None = None
    contract_template_title: str | None = None
    contract_template_body: str | None = None

    @field_validator("contract_template_body", mode="after")
    @classmethod
    def _sanitize_contract_body(cls, value: str | None) -> str | None:
        from app.services.html_sanitizer import sanitize_contract_html

        return sanitize_contract_html(value)


class ContractorProfileOut(ContractorProfileBase):
    id: UUID
    user_id: UUID
    username: str | None = None
    fullname: str | None = None
    email: str | None = None
    phone: str | None = None
    status: ProfileStatus
    submitted_at: datetime | None = None
    published_at: datetime | None = None
    rejection_reason: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("preferences", mode="before")
    @classmethod
    def normalize_preferences(cls, value):
        return value or []


class ContractorProfileAdminOut(ContractorProfileOut):
    user_email: str | None = None
    user_fullname: str | None = None
    user_phone: str | None = None

