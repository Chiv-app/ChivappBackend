from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.booking import BookingMessageOut, BookingReviewOut
from app.schemas.contract import ContractOut
from app.schemas.payment import PaymentOut
from app.schemas.settlement import BookingComplaintOut, MusicianPayoutInfoOut


class AdminStatsOut(BaseModel):
    total_users: int
    total_musicians: int
    total_contractors: int
    pending_musician_profiles: int
    pending_contractor_profiles: int
    published_musicians: int
    published_contractors: int
    total_bookings: int = 0
    active_bookings: int = 0
    change_pending_bookings: int = 0
    payment_review_bookings: int = 0
    completed_bookings: int = 0
    cancelled_bookings: int = 0
    total_payments: int = 0
    retained_payments_amount: float = 0
    released_payments_amount: float = 0
    share_enabled_bookings: int = 0


class AdminUserOut(BaseModel):
    id: UUID
    email: str
    fullname: str | None = None
    role: str
    phone: str | None = None
    is_verified: bool = False
    is_active: bool = True
    created_at: datetime | None = None
    last_login_at: datetime | None = None
    profile_picture_url: str | None = None
    registration_type: str | None = None

    model_config = {"from_attributes": True}

    @field_validator("role", mode="before")
    @classmethod
    def _normalize_role(cls, value):
        return getattr(value, "value", value) if value is not None else "contractor"

    @field_validator("is_verified", mode="before")
    @classmethod
    def _normalize_is_verified(cls, value):
        return bool(value)

    @field_validator("is_active", mode="before")
    @classmethod
    def _normalize_is_active(cls, value):
        return True if value is None else bool(value)


class AdminUserUpdate(BaseModel):
    is_verified: bool | None = None
    is_active: bool | None = None
    reason: str | None = Field(default=None, max_length=1000)


class AdminActivityItem(BaseModel):
    id: str
    type: str
    title: str
    subtitle: str | None = None
    href: str | None = None
    created_at: datetime


class AdminBookingOut(BaseModel):
    id: UUID
    status: str
    event_type: str
    event_date: date
    # Solo si se reprogramó: con esta fecha se cuentan los días del reembolso.
    original_event_date: date | None = None
    start_time: time
    location_address: str
    location_city: str | None
    price_agreed: Decimal | None
    payment_mode: str = "platform"
    share_enabled: bool
    change_requested_by: str | None
    musician_id: UUID
    contractor_id: UUID
    musician_name: str | None = None
    contractor_name: str | None = None
    musician_email: str | None = None
    contractor_email: str | None = None
    cancelled_by: str | None = None
    rejection_reason: str | None = None
    cancellation_refund_percent: Decimal | None = None
    cancellation_refund_amount: Decimal | None = None
    cancellation_refund_status: str | None = None
    cancellation_refund_error: str | None = None
    created_at: datetime
    updated_at: datetime


class AdminBookingDetailOut(AdminBookingOut):
    """Vista completa de una reserva para el admin: contrato, pagos, mensajes, queja/reseña."""

    musician_phone: str | None = None
    contractor_phone: str | None = None
    amount_paid: float = 0
    contract: ContractOut | None = None
    payments: list[PaymentOut] = Field(default_factory=list)
    messages: list[BookingMessageOut] = Field(default_factory=list)
    complaint: BookingComplaintOut | None = None
    reviews: list[BookingReviewOut] = Field(default_factory=list)


class AdminBookingCancel(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    # % de reembolso al contratista si hay pago retenido (por defecto 100 %).
    refund_percent: int = Field(default=100, ge=0, le=100)


class AdminVerifyPaymentOut(BaseModel):
    """Resultado de consultar a Mercado Pago el pago de una reserva (acción manual del admin)."""

    result: str  # confirmed | already_confirmed | no_payment_found | pending
    message: str
    payments_found: int = 0
    booking: AdminBookingOut


class AdminApproveRefund(BaseModel):
    # Monto a reembolsar; None = el calculado por la política, 0 = rechazar.
    amount: Decimal | None = Field(default=None, ge=0)


class AdminPaymentOut(BaseModel):
    id: UUID
    booking_id: UUID
    amount: Decimal
    currency: str
    payment_type: str | None
    evidence_url: str | None
    evidence_urls: list[str] | None = None
    status: str
    retained_at: datetime | None
    released_at: datetime | None
    reviewed_by_user_id: UUID | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
    created_at: datetime
    event_type: str | None = None
    event_date: date | None = None
    musician_name: str | None = None
    contractor_name: str | None = None
    needs_refund: bool = False
    needs_refund_reason: str | None = None


class AdminReleaseSettlement(BaseModel):
    payout_reference: str | None = Field(default=None, max_length=100)
    payout_evidence_url: str | None = Field(default=None, max_length=500)
    payout_notes: str | None = Field(default=None, max_length=2000)

    @field_validator("payout_evidence_url", mode="before")
    @classmethod
    def _validate_payout_evidence_url(cls, value):
        from app.schemas.settlement import _validate_private_evidence_url
        return _validate_private_evidence_url(value)


class AdminSettleBooking(BaseModel):
    musician_amount: float = Field(ge=0)
    contractor_refund: float = Field(ge=0)
    notes: str | None = Field(default=None, max_length=2000)
    payout_reference: str | None = Field(default=None, max_length=100)
    payout_evidence_url: str | None = Field(default=None, max_length=500)

    @field_validator("payout_evidence_url", mode="before")
    @classmethod
    def _validate_payout_evidence_url(cls, value):
        from app.schemas.settlement import _validate_private_evidence_url
        return _validate_private_evidence_url(value)



class AdminProfileStatusUpdate(BaseModel):
    """Acciones de moderación sobre perfiles publicados/rechazados."""
    action: str = Field(pattern="^(unpublish|request_resubmit)$")
    reason: str | None = Field(default=None, max_length=1000)


class AdminPayoutRequestOut(BaseModel):
    id: UUID
    musician_id: UUID
    musician_name: str | None = None
    musician_email: str | None = None
    musician_phone: str | None = None
    amount: float
    status: str
    notes: str | None = None
    created_at: datetime
    processed_at: datetime | None = None
    musician_payout_info: MusicianPayoutInfoOut | None = None
    destination: str | None = None
    payout_reference: str | None = None
    payout_evidence_url: str | None = None
    rejection_reason: str | None = None


class AdminPayoutRequestAction(BaseModel):
    notes: str | None = Field(default=None, max_length=1000)
    booking_ids: list[UUID] | None = None


class AdminManualRefundAction(BaseModel):
    """Reembolso manual de un pago marcado: `manual_reason` es la referencia de la transferencia."""

    manual_override: bool = False
    manual_reason: str | None = Field(default=None, max_length=1000)


class AdminCancellationRefundSent(BaseModel):
    """El admin ya transfirió el reembolso de una cancelación y lo registra."""

    reference: str = Field(min_length=3, max_length=200)
    evidence_url: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)


class AdminAuditLogOut(BaseModel):
    id: UUID
    admin_user_id: UUID | None = None
    admin_email: str | None = None
    action: str
    target_type: str | None = None
    target_id: str | None = None
    before_state: dict | None = None
    after_state: dict | None = None
    ip_address: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


