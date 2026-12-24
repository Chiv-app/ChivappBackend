from datetime import date, time, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from decimal import Decimal

from app.models.booking import BookingStatus


class BookingCreate(BaseModel):
    """Solicitud inicial del contratista (sin precio)."""
    musician_id: UUID
    event_date: date
    start_time: time
    end_time: time | None = None
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_type: str = Field(max_length=120)
    event_description: str | None = Field(default=None, max_length=2000)
    # WP-21: Campos opcionales para enriquecer la solicitud y hacer opcional el pin exacto
    guests_count: int | None = Field(default=None, ge=1, le=50000)
    duration_hours: Decimal | None = Field(default=None, gt=0, le=24)
    estimated_budget: Decimal | None = Field(default=None, gt=0, le=1000000)

    @model_validator(mode="after")
    def validate_time_and_location(self):
        addr = (self.location_address or "").strip()
        city = (self.location_city or "").strip()
        if not addr and not city:
            raise ValueError("Indica al menos la ciudad/distrito o la dirección del evento")
        if not addr:
            self.location_address = f"Por definir en {city}"
        if self.end_time is not None and self.start_time is not None:
            if self.end_time == self.start_time:
                raise ValueError("La hora de fin no puede ser igual a la hora de inicio")
            if self.end_time < self.start_time:
                start_min = self.start_time.hour * 60 + self.start_time.minute
                end_min = self.end_time.hour * 60 + self.end_time.minute
                overnight_duration = (24 * 60 - start_min) + end_min
                if overnight_duration > 12 * 60 or end_min > 8 * 60:
                    raise ValueError("La hora de fin debe ser posterior a la hora de inicio")
        return self


class BookingBatchCreate(BaseModel):
    """WP-21 (D9): Solicitud de cotización a múltiples artistas en un solo envío."""
    musician_ids: list[UUID] = Field(min_length=1, max_length=5)
    event_date: date
    start_time: time
    end_time: time | None = None
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_type: str = Field(max_length=120)
    event_description: str | None = Field(default=None, max_length=2000)
    guests_count: int | None = Field(default=None, ge=1, le=50000)
    duration_hours: Decimal | None = Field(default=None, gt=0, le=24)
    estimated_budget: Decimal | None = Field(default=None, gt=0, le=1000000)


class MusicianBookingCreate(BaseModel):
    """Reserva/contrata creada por el músico.

    Obligatorios: teléfono o nombre del cliente, fecha, hora, tipo, ubicación y precio total.
    """

    contractor_fullname: str | None = Field(default=None, max_length=120)
    contractor_email: EmailStr | None = None
    contractor_phone: str | None = Field(default=None, max_length=40)
    document_type: str | None = Field(default=None, max_length=40)
    document_number: str | None = Field(default=None, max_length=60)
    contractor_address: str | None = Field(default=None, max_length=255)
    contractor_city: str | None = Field(default=None, max_length=120)

    event_date: date
    start_time: time
    end_time: time | None = None
    location_address: str = Field(min_length=3, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=120)
    event_type: str = Field(min_length=2, max_length=120)
    event_description: str | None = Field(default=None, max_length=2000)
    requested_repertoire: list[dict | str] | None = None

    price_agreed: Decimal = Field(ge=Decimal("10.00"), le=Decimal("50000.00"), decimal_places=2)
    musician_quote_notes: str | None = Field(default=None, max_length=2000)
    already_paid: bool = False
    ensemble_member_ids: list[UUID] | None = None

    @field_validator("contractor_email", mode="before")
    @classmethod
    def empty_email_to_none(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_time_order_and_client(self):
        clean_name = (self.contractor_fullname or "").strip()
        clean_phone = (self.contractor_phone or "").strip()
        if not clean_name and not clean_phone:
            raise ValueError("Debes indicar al menos el teléfono o el nombre del cliente")
        if clean_name and len(clean_name) < 2:
            raise ValueError("El nombre del cliente debe tener al menos 2 caracteres")
        if not clean_name:
            self.contractor_fullname = f"Cliente ({clean_phone})"
        else:
            self.contractor_fullname = clean_name
        if self.end_time is not None and self.start_time is not None:
            if self.end_time == self.start_time:
                raise ValueError("La hora de fin no puede ser igual a la hora de inicio")
            if self.end_time < self.start_time:
                start_min = self.start_time.hour * 60 + self.start_time.minute
                end_min = self.end_time.hour * 60 + self.end_time.minute
                overnight_duration = (24 * 60 - start_min) + end_min
                if overnight_duration > 12 * 60 or end_min > 8 * 60:
                    raise ValueError("La hora de fin debe ser posterior a la hora de inicio")
        return self


_NON_NULLABLE_BOOKING_UPDATE_FIELDS = (
    "event_date",
    "start_time",
    "location_address",
    "event_type",
)


def _validate_non_null_booking_fields(instance: BaseModel) -> BaseModel:
    for field_name in _NON_NULLABLE_BOOKING_UPDATE_FIELDS:
        if field_name in instance.model_fields_set and getattr(instance, field_name) is None:
            raise ValueError(f"El campo '{field_name}' no puede ser nulo")
        val = getattr(instance, field_name)
        if isinstance(val, str) and not val.strip():
            raise ValueError(f"El campo '{field_name}' no puede estar vacío")
    return instance


def _clean_review_media_urls(urls: list[str] | None) -> list[str]:
    if not urls:
        return []
    if len(urls) > 10:
        raise ValueError("No se permiten más de 10 archivos multimedia por lista")
    from app.core.config import settings

    r2_prefix = (getattr(settings, "R2_PUBLIC_URL", None) or "").rstrip("/")
    gcs_bucket = (getattr(settings, "GCP_BUCKET_NAME", None) or "").strip()
    gcs_prefix = f"https://storage.googleapis.com/{gcs_bucket}/" if gcs_bucket else ""
    cleaned: list[str] = []
    for raw in urls:
        url = (raw or "").strip()
        if not url:
            continue
        if len(url) > 500:
            raise ValueError("URL multimedia demasiado larga")
        is_local = (
            url.startswith("/uploads/")
            and not url.startswith("/uploads/private/")
            and ".." not in url
        )
        is_r2 = bool(r2_prefix and url.startswith(f"{r2_prefix}/"))
        is_gcs = bool(gcs_prefix and url.startswith(gcs_prefix) and ".." not in url)
        if not (is_local or is_r2 or is_gcs):
            raise ValueError("URL multimedia inválida")
        cleaned.append(url)
    return cleaned


class BookingUpdate(BaseModel):
    event_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_type: str | None = Field(default=None, max_length=120)
    event_description: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def reject_explicit_null_required_fields(self):
        _validate_non_null_booking_fields(self)
        if self.start_time is not None and self.end_time is not None and self.end_time == self.start_time:
            raise ValueError("La hora de fin no puede ser igual a la hora de inicio")
        return self


class BookingRequestedRepertoireUpdate(BaseModel):
    """Temas del repertorio que el contratista quiere para el show."""

    requested_repertoire: list[str] = Field(default_factory=list, max_length=80)

    @field_validator("requested_repertoire")
    @classmethod
    def clean_titles(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            title = (raw or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            cleaned.append(title[:160])
        return cleaned


class BookingReopenQuote(BaseModel):
    """Edita datos de la solicitud y vuelve al flujo de cotización."""

    event_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_type: str | None = Field(default=None, max_length=120)
    event_description: str | None = Field(default=None, max_length=2000)
    requested_repertoire: list[str] | None = None

    @field_validator("requested_repertoire")
    @classmethod
    def clean_titles(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            title = (raw or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            cleaned.append(title[:160])
        return cleaned

    @model_validator(mode="after")
    def reject_explicit_null_required_fields(self):
        _validate_non_null_booking_fields(self)
        if self.start_time is not None and self.end_time is not None and self.end_time == self.start_time:
            raise ValueError("La hora de fin no puede ser igual a la hora de inicio")
        return self


class BookingQuote(BaseModel):
    """Respuesta del músico con cotización y detalle solicitado."""
    price_agreed: Decimal = Field(ge=Decimal("10.00"), le=Decimal("50000.00"), decimal_places=2)
    musician_quote_notes: str | None = Field(default=None, max_length=2000)
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    payment_mode: str = Field(default="platform", pattern="^(platform|direct)$")


class BookingSwitchPaymentMode(BaseModel):
    payment_mode: str = Field(pattern="^(platform|direct)$")


class BookingDirectConfirm(BaseModel):
    """Confirmación directa del contratista (sin Mercado Pago) cuando el músico habilitó pago por otra vía."""
    accept_terms: bool = True
    signature_image_url: str | None = Field(default=None, max_length=1024)
    contract_body_sha256: str | None = Field(default=None, max_length=64)
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_description: str | None = Field(default=None, max_length=2000)


class BookingReject(BaseModel):
    rejection_reason: str | None = Field(default=None, max_length=2000)


class BookingAcceptQuote(BaseModel):
    accept_terms: bool | None = None
    contract_body_sha256: str | None = Field(default=None, max_length=64)


class CancellationQuoteOut(BaseModel):
    """Vista previa del reembolso si se cancela ahora."""

    can_cancel: bool
    cancelled_by: str
    days_before_event: int
    paid_total: Decimal
    refundable_base: Decimal
    refund_percent: int
    refund_amount: Decimal
    rule: str
    # Fecha con la que se cuentan los días de anticipación (la original si la reserva se reprogramó)
    reference_date: date | None = None
    rescheduled: bool = False


class BookingEventChangeRequest(BaseModel):
    location_address: str | None = Field(default=None, max_length=255)
    location_city: str | None = Field(default=None, max_length=120)
    location_reference: str | None = Field(default=None, max_length=255)
    event_description: str | None = Field(default=None, max_length=2000)
    change_notes: str | None = Field(default=None, max_length=2000)
    # Pago único (100%): tras el pago el precio no cambia; si se envía debe
    # coincidir con el actual.
    price_agreed: Decimal | None = Field(default=None, gt=0)


class BookingChangeDecision(BaseModel):
    """Aceptar o rechazar cambios pendientes (sin re-firma)."""
    accept: bool
    # Pago único (100%): si se envía, debe coincidir con el precio actual.
    price_agreed: Decimal | None = Field(default=None, gt=0)
    # Solo para una propuesta de fecha: a cuál se responde (el change_requested_at que vio la persona).
    change_requested_at: datetime | None = None


class BookingRescheduleRequest(BaseModel):
    event_date: date
    start_time: time
    # Sin hora de fin se conserva la duración actual.
    end_time: time | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("start_time", "end_time")
    @classmethod
    def whole_minutes(cls, value: time | None) -> time | None:
        return value.replace(second=0, microsecond=0, tzinfo=None) if value is not None else None


class BookingRescheduleCheckOut(BaseModel):
    available: bool
    reason: str | None = None
    event_date: date
    start_time: time
    end_time: time | None = None
    # Solo para el artista: tiene algo en su Google Calendar a esa hora (avisa, no impide).
    google_busy: bool = False
    # Solo para el artista: está fuera de su horario publicado (avisa, no impide).
    outside_hours: bool = False


class BookingDateChangeOut(BaseModel):
    """Una propuesta de fecha ya cerrada."""

    requested_by: str | None = None
    requested_at: datetime
    decided_at: datetime
    outcome: Literal["accepted", "rejected", "withdrawn", "expired", "cancelled"]
    notes: str | None = None
    from_date: date
    from_start: time
    from_end: time | None = None
    to_date: date
    to_start: time
    to_end: time | None = None


class BookingMessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


class BookingMessageOut(BaseModel):
    id: UUID
    booking_id: UUID
    sender_user_id: UUID
    sender_name: str | None = None
    body: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BookingReviewCreate(BaseModel):
    rating: int = Field(ge=1, le=5)
    emoji: str | None = Field(default=None, max_length=16)
    comment: str | None = Field(default=None, max_length=2000)
    photo_urls: list[str] = Field(default_factory=list, max_length=10)
    video_urls: list[str] = Field(default_factory=list, max_length=10)
    is_final: bool = False

    @field_validator("photo_urls", "video_urls")
    @classmethod
    def validate_media_urls(cls, value: list[str]) -> list[str]:
        return _clean_review_media_urls(value)


class BookingFinalReviewCreate(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)
    # If set, only the complaint is registered (no public review).
    complaint_reason: str | None = Field(default=None, max_length=2000)
    complaint_evidence_url: str | None = Field(default=None, max_length=500)

    @field_validator("complaint_evidence_url", mode="before")
    @classmethod
    def _validate_complaint_evidence_url(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("URL de evidencia inválida")
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > 500 or ".." in cleaned or not cleaned.startswith("/uploads/private/"):
            raise ValueError("Las evidencias de reclamo deben subirse como archivos privados (/uploads/private/)")
        return cleaned

    @model_validator(mode="after")
    def validate_review_or_complaint(self):
        reason = (self.complaint_reason or "").strip()
        if reason:
            if len(reason) < 10:
                raise ValueError(
                    "El reclamo requiere al menos 10 caracteres."
                )
            return self

        comment = (self.comment or "").strip()
        if self.rating is None:
            raise ValueError("La reseña final requiere una calificación.")
        self.comment = comment or None
        return self


class BookingGuestReviewCreate(BaseModel):
    rating: int = Field(ge=1, le=5)
    emoji: str | None = Field(default=None, max_length=16)
    comment: str | None = Field(default=None, max_length=2000)
    photo_urls: list[str] = Field(default_factory=list, max_length=10)
    video_urls: list[str] = Field(default_factory=list, max_length=10)
    guest_name: str = Field(min_length=2, max_length=80)

    @field_validator("photo_urls", "video_urls")
    @classmethod
    def validate_media_urls(cls, value: list[str]) -> list[str]:
        return _clean_review_media_urls(value)


class BookingReviewOut(BaseModel):
    id: UUID
    booking_id: UUID
    author_user_id: UUID | None = None
    guest_name: str | None = None
    author_label: str | None = None
    rating: int
    emoji: str | None
    comment: str | None
    photo_urls: list[str] | None
    video_urls: list[str] | None
    is_final: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ContractorRecommendationCreate(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str = Field(min_length=10, max_length=2000)


class BookingCloseShow(BaseModel):
    """«Cerrar y calificar» del músico: una sola acción cuando el show ya terminó."""

    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)


class BookingShowProblem(BaseModel):
    """«Tuve un problema» del músico al cerrar el show."""

    kind: Literal["not_performed", "client_changed", "other"]
    details: str = Field(min_length=10, max_length=2000)

    @field_validator("details")
    @classmethod
    def clean_details(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 10:
            raise ValueError("Cuéntanos qué pasó en al menos 10 caracteres.")
        return cleaned


class OtherProfilePendingOut(BaseModel):
    """Reservas por atender en otro perfil de la misma persona."""

    profile_id: UUID
    profile_name: str
    pending_count: int
    booking_id: UUID


class ContractorRecommendationOut(BaseModel):
    id: UUID
    booking_id: UUID
    musician_id: UUID
    contractor_id: UUID
    rating: int
    comment: str
    musician_name: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BookingShareOut(BaseModel):
    booking_id: UUID
    enabled: bool
    can_enable: bool
    token: str | None = None
    path: str | None = None
    reason: str | None = None
    share_enabled_at: datetime | None = None


class BookingSharePublicOut(BaseModel):
    token: str
    event_type: str
    event_date: date
    start_time: time
    end_time: time | None = None
    location_city: str | None = None
    musician_name: str | None = None
    status: BookingStatus
    reactions_open: bool
    message: str


class BookingOut(BaseModel):
    id: UUID
    contractor_id: UUID
    musician_id: UUID
    event_date: date
    start_time: time
    end_time: time | None = None
    location_address: str
    location_city: str | None
    location_reference: str | None
    event_type: str
    event_description: str | None
    requested_repertoire: list[str] | None = None
    price_agreed: Decimal | None
    platform_fee_percent: Decimal | None = None
    platform_fee_amount: Decimal | None = None
    first_booking_promo_applied: bool = False
    payment_mode: str = "platform"
    musician_quote_notes: str | None = None
    quoted_at: datetime | None = None
    rejection_reason: str | None = None
    cancelled_by: str | None = None
    cancelled_at: datetime | None = None
    cancellation_refund_percent: Decimal | None = None
    cancellation_refund_amount: Decimal | None = None
    cancellation_refund_status: str | None = None
    pending_location_address: str | None = None
    pending_location_city: str | None = None
    pending_location_reference: str | None = None
    pending_event_description: str | None = None
    pending_change_notes: str | None = None
    pending_price_agreed: Decimal | None = None
    change_requested_by: str | None = None
    change_requested_at: datetime | None = None
    # Reprogramación: propuesta abierta, fecha original e historial
    pending_event_date: date | None = None
    pending_start_time: time | None = None
    pending_end_time: time | None = None
    change_expires_at: datetime | None = None
    original_event_date: date | None = None
    original_start_time: time | None = None
    original_end_time: time | None = None
    date_changes: list[BookingDateChangeOut] = Field(default_factory=list)
    can_reschedule: bool = False
    status: BookingStatus
    calendar_event_id: str | None = None
    created_at: datetime
    updated_at: datetime
    # Counterparty preview (optional; filled by serializers)
    musician_name: str | None = None
    musician_image_url: str | None = None
    musician_phone: str | None = None
    contractor_name: str | None = None
    contractor_image_url: str | None = None
    contractor_phone: str | None = None
    contractor_is_guest: bool = False
    # "owner" = lead musician / contractor; "member" = integrante asociado
    viewer_role: str | None = None
    # Estado de convocatoria del integrante (pending/accepted/declined)
    member_invite_status: str | None = None
    # Complaint summary for list cards / action filters
    complaint_status: str | None = None
    complaint_reason: str | None = None
    # WP-15: Etapa visible unificada y lista de acciones permitidas desde el estado actual
    visible_stage: str | None = None
    allowed_actions: list[str] = Field(default_factory=list)
    # «Válida hasta» de la cotización y si, ya vencida, se puede volver a cotizar
    quote_expires_at: datetime | None = None
    can_requote: bool = False
    # Fin del show y hora límite del cliente para reclamar (24 h después)
    event_ends_at: datetime | None = None
    claim_deadline_at: datetime | None = None
    can_claim: bool = False
    # protected | claim_window | in_review | payout_pending | paid_to_artist | refund_pending | refunded
    money_state: str | None = None
    # «Por atender», calculado una sola vez para resumen, listas y operaciones
    needs_client_action: bool = False
    needs_musician_action: bool = False

    model_config = ConfigDict(from_attributes=True)

    @field_validator("date_changes", mode="before")
    @classmethod
    def coerce_date_changes(cls, value):
        return value if isinstance(value, list) else []

    @field_validator("requested_repertoire", mode="before")
    @classmethod
    def coerce_repertoire(cls, value):
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        return []

    @field_validator("calendar_event_id", mode="before")
    @classmethod
    def coerce_calendar_event_id(cls, value):
        if not value or not isinstance(value, str):
            return value
        stripped = value.strip()
        if stripped.startswith("{"):
            from app.services.calendar_service import parse_booking_calendar_events

            parsed = parse_booking_calendar_events(stripped)
            return parsed["musician"] or parsed["contractor"] or None
        return value

    @field_validator("id", "contractor_id", "musician_id", mode="before")
    @classmethod
    def coerce_uuid(cls, value):
        if isinstance(value, UUID):
            return value
        return UUID(str(value))

    @model_validator(mode="after")
    def populate_stage_and_actions(self):
        if not self.visible_stage or not self.allowed_actions:
            from app.services.booking_state_machine import (
                compute_allowed_actions,
                compute_visible_stage,
            )

            if not self.visible_stage:
                self.visible_stage = compute_visible_stage(self.status)
            if not self.allowed_actions:
                self.allowed_actions = compute_allowed_actions(
                    self,
                    viewer_role=self.viewer_role,
                )
        return self


class BookingCalendarSyncRequest(BaseModel):
    include_contractor: bool = True
    ensemble_member_ids: list[UUID] = []



