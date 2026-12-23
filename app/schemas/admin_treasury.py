from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, field_validator

from app.schemas.settlement import MusicianPayoutInfoOut, _validate_private_evidence_url


# La base entrega UTC sin zona; aquí sale con zona para que el navegador muestre la hora de Perú.
UtcDatetime = Annotated[
    datetime,
    AfterValidator(lambda v: v if v.tzinfo else v.replace(tzinfo=timezone.utc)),
]


class PayableShowOut(BaseModel):
    booking_id: UUID
    event_type: str
    event_date: date
    location_city: str | None = None
    contractor_name: str | None = None
    amount: float
    gross: float
    # Solo en lo retenido: complaint | mediation | refund_review | claim_window
    held_reason: str | None = None
    held_detail: str | None = None
    available_at: UtcDatetime | None = None


class PayablePendingRequestOut(BaseModel):
    id: UUID
    amount: float
    created_at: UtcDatetime


class PayableMusicianOut(BaseModel):
    musician_id: UUID
    musician_name: str
    musician_email: str | None = None
    musician_phone: str | None = None
    shows: list[PayableShowOut] = []
    held: list[PayableShowOut] = []
    gross_amount: float
    chargeback_debt: float = 0
    net_amount: float
    destination: str | None = None
    payout_info: MusicianPayoutInfoOut
    account_requested_at: UtcDatetime | None = None
    pending_request: PayablePendingRequestOut | None = None


class RegisterPayoutIn(BaseModel):
    booking_ids: list[UUID] = Field(min_length=1, max_length=200)
    # Lo que el admin vio y transfirió: si ya no coincide, se rechaza en vez de registrar otro monto.
    expected_amount: Decimal = Field(ge=0)
    reference: str | None = Field(default=None, max_length=100)
    evidence_url: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("reference", "notes", mode="before")
    @classmethod
    def _strip(cls, value):
        return (value.strip() or None) if isinstance(value, str) else value

    @field_validator("evidence_url", mode="before")
    @classmethod
    def _evidence(cls, value):
        return _validate_private_evidence_url(value)


class RegisterPayoutOut(BaseModel):
    payout_request_id: UUID | None = None
    amount: float
    booking_ids: list[UUID]
    reference: str
    already_registered: bool = False


class RequestAccountOut(BaseModel):
    requested_at: UtcDatetime
    sent_now: bool


class RefundTaskOut(BaseModel):
    id: str
    # cancellation_approval | cancellation_transfer | complaint_transfer | payment_return
    kind: str
    booking_id: UUID
    payment_id: UUID | None = None
    event_type: str
    event_date: date
    contractor_name: str | None = None
    contractor_email: str | None = None
    contractor_phone: str | None = None
    musician_name: str | None = None
    amount: float
    detail: str | None = None
    since: UtcDatetime


class AdminTodoItemOut(BaseModel):
    id: str
    # payment_verify | refund_approval | refund_transfer | musician_payout | payout_request |
    # complaint | document_review | support_ticket
    kind: str
    title: str
    subtitle: str
    amount: float | None = None
    since: UtcDatetime
    href: str
    booking_id: UUID | None = None
    payment_id: UUID | None = None
    musician_id: UUID | None = None
    # En reembolsos, cómo se registra el envío (ver RefundTaskOut.kind).
    refund_kind: str | None = None
    # En pagos a músicos: False = primero hay que pedir la cuenta de cobro.
    has_destination: bool | None = None
    account_requested_at: UtcDatetime | None = None


class AdminTodoOut(BaseModel):
    total: int
    counts: dict[str, int]
    items: list[AdminTodoItemOut]
