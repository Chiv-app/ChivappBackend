from datetime import datetime
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AssistantPackageItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    members_count: int = Field(default=1, ge=1, le=60)
    duration_hours: float = Field(default=1.0, gt=0, le=24.0)
    price: float = Field(..., ge=10.0, le=50000.0)
    description: Optional[str] = Field(default=None, max_length=300)


class AssistantZoneSurchargeItem(BaseModel):
    zone: str = Field(..., min_length=2, max_length=120)
    surcharge: float = Field(default=0.0, ge=0.0, le=10000.0)
    distance_km: Optional[float] = Field(default=None, ge=0.0, le=1000.0)


class EscalationRulesItem(BaseModel):
    """Cuándo el asistente deja de responder y le pasa la conversación al músico."""

    big_event_on: bool = False
    big_event_guests: int = Field(default=100, ge=10, le=5000)
    special_date_on: bool = False
    unknown_question_on: bool = True


class NegotiationRulesItem(BaseModel):
    """Playbook de negociación escalonada y escenarios variables."""

    stepped_discount: bool = True
    offer_extra_before_discount: bool = True
    extra_offer_text: str = Field(
        default="1 canción especial sin costo adicional",
        max_length=200,
    )
    weekday_only_discount: bool = False
    require_same_day_booking: bool = True


class CoverageRingItem(BaseModel):
    """Anillo concéntrico de cobertura en el mapa (desde el punto base)."""

    radius_km: float = Field(..., gt=0.0, le=500.0)
    surcharge: float = Field(default=0.0, ge=0.0, le=10000.0)
    label: Optional[str] = Field(default=None, max_length=120)


class MusicianAssistantConfigUpdate(BaseModel):
    enabled: bool = True
    greeting_message: Optional[str] = Field(default=None, max_length=500)
    packages: list[AssistantPackageItem] = Field(default_factory=list, max_length=20)
    additional_hour_price: Optional[float] = Field(default=None, ge=0.0, le=50000.0)
    zone_surcharges: list[AssistantZoneSurchargeItem] = Field(default_factory=list, max_length=30)
    per_km_rate: Optional[float] = Field(default=None, ge=0.0, le=500.0)
    night_surcharge_amount: float = Field(default=0.0, ge=0.0, le=10000.0)
    night_surcharge_start_hour: int = Field(default=23, ge=0, le=23)
    special_date_surcharge_percent: float = Field(default=0.0, ge=0.0, le=200.0)
    max_discount_amount: float = Field(default=0.0, ge=0.0, le=5000.0)
    max_discount_percent: float = Field(default=0.0, ge=0.0, le=50.0)
    custom_instructions: Optional[str] = Field(default=None, max_length=4000)
    # Opcionales: si no se envían, no se cambian (la pantalla anterior no los conoce).
    tone: Optional[Literal["cercano", "formal", "breve"]] = None
    voice_examples: Optional[list[str]] = Field(default=None, max_length=10)
    escalation_rules: Optional[EscalationRulesItem] = None
    negotiation_rules: Optional[NegotiationRulesItem] = None
    coverage_center_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    coverage_center_lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    coverage_rings: Optional[list[CoverageRingItem]] = Field(default=None, max_length=10)
    # Versión sobre la que se editó (la `updated_at` que devolvió el servidor). Si otra pestaña guardó antes, se rechaza.
    base_updated_at: Optional[datetime] = None


class MusicianAssistantConfigOut(MusicianAssistantConfigUpdate):
    model_config = ConfigDict(from_attributes=True)

    profile_id: UUID
    stage_name: Optional[str] = None
    profile_type: Optional[str] = "solo"
    base_price_per_hour: Optional[float] = None
    base_price_per_event: Optional[float] = None
    location_city: Optional[str] = None
    ai_engine_active: bool = True
    # Con el perfil sin publicar el asistente no atiende a clientes reales.
    profile_published: bool = True
    updated_at: Optional[datetime] = None


class WhatsAppChannelConnectRequest(BaseModel):
    phone_number_id: str = Field(..., min_length=3, max_length=64)
    waba_id: Optional[str] = Field(default=None, max_length=64)
    display_phone_number: Optional[str] = Field(default=None, max_length=40)
    access_token: Optional[str] = Field(default=None, max_length=2048)


class WhatsAppEmbeddedSignupRequest(BaseModel):
    """Lo que entrega el navegador al terminar el flujo de Meta (Embedded Signup)."""

    code: str = Field(..., min_length=10, max_length=2048)
    waba_id: str = Field(..., min_length=3, max_length=64, pattern=r"^\d+$")
    # El flujo de coexistencia solo informa la WABA; el número se busca en Meta si no llega.
    phone_number_id: Optional[str] = Field(default=None, max_length=64, pattern=r"^\d+$")


class WhatsAppChannelSettingsUpdate(BaseModel):
    is_active: Optional[bool] = None
    auto_pause_on_human_reply: Optional[bool] = None
    ignore_ensemble_members: Optional[bool] = None
    # Teléfonos, «@usuario» o identificadores de Meta de las personas a las que el asistente no responde.
    ignored_phones: Optional[list[str]] = None
    ignored_contact_labels: Optional[dict[str, str]] = None


class WhatsAppChannelOut(BaseModel):
    connected: bool
    phone_number_id: Optional[str] = None
    waba_id: Optional[str] = None
    display_phone_number: Optional[str] = None
    has_access_token: bool = False
    is_active: bool = True
    auto_pause_on_human_reply: bool = True
    ignore_ensemble_members: bool = False
    ignored_phones: list[str] = Field(default_factory=list)
    ignored_contact_labels: dict[str, str] = Field(default_factory=dict)
    webhook_url: str
    verify_token: str
    meta_app_id: Optional[str] = None
    # Si el servidor tiene todo para Embedded Signup, la pantalla muestra el botón "Conectar WhatsApp".
    embedded_signup_config_id: Optional[str] = None
    embedded_signup_available: bool = False
    connected_at: Optional[datetime] = None
    # Último envío rechazado por Meta. `needs_reconnect`: el acceso venció o fue retirado y hay que reconectar.
    needs_reconnect: bool = False
    last_error_message: Optional[str] = None
    last_error_at: Optional[datetime] = None


class AssistantUsageOut(BaseModel):
    """Uso del cupo mensual de IA del músico (WhatsApp real, audios y simulador)."""

    ai_calls_used: int
    ai_calls_limit: int
    audio_used: int
    audio_limit: int
    sim_calls_used: int = 0
    sim_calls_limit: int = 60
    admin_paused: bool = False
    admin_pause_reason: Optional[str] = None


class AssistantLimitsUpdate(BaseModel):
    """Topes de uso del modelo que ajusta el admin. 0 apaga esa vía."""

    monthly_ai_calls_per_musician: int = Field(..., ge=0, le=1_000_000)
    monthly_audio_per_musician: int = Field(..., ge=0, le=1_000_000)
    monthly_sim_calls_per_musician: int = Field(default=60, ge=0, le=1_000_000)
    max_messages_per_contact_per_hour: int = Field(default=20, ge=0, le=500)
    daily_ai_calls_global: int = Field(..., ge=0, le=1_000_000)


class AssistantLimitsOut(AssistantLimitsUpdate):
    global_calls_today: int = 0


class AdminMusicianAssistantRowOut(BaseModel):
    user_id: UUID
    fullname: str
    email: str
    stage_name: Optional[str] = None
    whatsapp_connected: bool = False
    ai_calls_used: int = 0
    ai_calls_limit: int = 300
    audio_used: int = 0
    audio_limit: int = 60
    sim_calls_used: int = 0
    sim_calls_limit: int = 60
    ai_calls_limit_override: Optional[int] = None
    audio_limit_override: Optional[int] = None
    sim_calls_limit_override: Optional[int] = None
    admin_paused: bool = False
    admin_pause_reason: Optional[str] = None


class AdminMusicianAssistantOverrideIn(BaseModel):
    ai_calls_limit_override: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    audio_limit_override: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    sim_calls_limit_override: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    admin_paused: Optional[bool] = None
    admin_pause_reason: Optional[str] = Field(default=None, max_length=255)


class AssistantChatTurnRequest(BaseModel):
    conversation_id: Optional[UUID] = None
    profile_id: Optional[UUID] = None
    message: Optional[str] = Field(default=None, max_length=4000)
    # ~5 MB de audio en base64
    audio_base64: Optional[str] = Field(default=None, max_length=7_000_000)
    audio_mime_type: Optional[str] = Field(default="audio/webm", max_length=64)
    client_name: Optional[str] = Field(default="Cliente de Prueba", max_length=120)
    client_phone: Optional[str] = Field(default="+51999888777", max_length=40)


class AssistantMessageItem(BaseModel):
    id: str
    sender: Literal["client", "assistant", "musician"]
    text: str
    media_type: Literal["text", "audio"] = "text"
    created_at: str
    booking_link_token: Optional[str] = None
    # "failed": WhatsApp no aceptó el envío y el cliente no lo recibió.
    delivery: Optional[Literal["failed"]] = None
    # Cómo respondió el asistente (herramientas, fragmentos de conocimiento, vueltas). Opcional: la pantalla actual lo ignora.
    trace: Optional[dict] = None


class AssistantChatTurnOut(BaseModel):
    conversation_id: UUID
    profile_id: Optional[UUID] = None
    profile_name: Optional[str] = None
    status: str
    paused_until: Optional[datetime] = None
    escalation_reason: Optional[str] = None
    reply: Optional[str] = None
    extracted_data: dict[str, Any] = Field(default_factory=dict)
    quote_breakdown: Optional[dict[str, Any]] = None
    booking_link_token: Optional[str] = None
    booking_link_url: Optional[str] = None
    messages: list[AssistantMessageItem] = Field(default_factory=list)


class AssistantConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    profile_id: Optional[UUID] = None
    profile_name: Optional[str] = None
    channel: str
    client_phone: Optional[str] = None
    # Nombre de usuario de WhatsApp, sin la @. Un cliente puede tenerlo y no mostrar su número.
    client_username: Optional[str] = None
    # Se le puede responder y bloquear desde Chivapp.
    has_contact: bool = True
    client_name: Optional[str] = None
    status: str
    # Si el asistente está pausado porque el músico escribió: hora (UTC) en que vuelve solo.
    paused_until: Optional[datetime] = None
    escalation_reason: Optional[str] = None
    extracted_data: dict[str, Any] = Field(default_factory=dict)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    last_booking_link_token: Optional[str] = None
    # "pending" (sin pagar) | "paid" | "cancelled" | "expired"
    last_booking_link_status: Optional[str] = None
    # El cliente escribió después de la última vez que el músico abrió el chat.
    is_unread: bool = False
    is_archived: bool = False
    # El número está en la lista de bloqueados del músico: el asistente nunca le responde.
    is_blocked: bool = False
    # El último mensaje del cliente sigue sin respuesta.
    unanswered: bool = False
    # Hasta cuándo WhatsApp permite responderle (24 h desde su último mensaje). Null si no aplica.
    reply_window_expires_at: Optional[datetime] = None
    can_reply: bool = True
    last_message_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


ConversationView = Literal["inbox", "unread", "needs", "archived", "blocked", "simulator"]


class AssistantInboxUpdatesOut(BaseModel):
    conversations: list[AssistantConversationOut]
    counts: dict[ConversationView, int]
    server_time: datetime


class AssistantConversationBulkRequest(BaseModel):
    ids: list[UUID] = Field(..., min_length=1, max_length=100)
    action: Literal["archive", "unarchive", "read", "unread", "block", "delete"]


class AssistantConversationBulkOut(BaseModel):
    ids: list[UUID]
    # Chats que el asistente estaba atendiendo y no se pudieron eliminar todavía.
    busy: int = 0


class AssistantConversationStatusUpdate(BaseModel):
    status: Literal["bot_active", "paused_by_musician"]


class AssistantManualReplyRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)


# --- Entrenamiento: conocimiento, dudas pendientes, versiones, preparación y vista previa ---


class KnowledgeEntryIn(BaseModel):
    question: str = Field(..., min_length=3, max_length=300)
    answer: str = Field(..., min_length=3, max_length=2000)
    source: Literal["tu", "conversacion", "entrevista"] = "tu"


class KnowledgeEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    question: str
    answer: str
    source: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PendingClientOut(BaseModel):
    """Chat que espera la respuesta a una duda."""

    conversation_id: UUID
    client_name: Optional[str] = None
    channel: str
    can_reply: bool = False
    reply_window_expires_at: Optional[datetime] = None


class PendingQuestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    question: str
    context: Optional[str] = None
    asked_count: int
    status: str
    conversation_id: Optional[UUID] = None
    clients: list[PendingClientOut] = Field(default_factory=list)
    created_at: Optional[datetime] = None


class PendingAnswerIn(BaseModel):
    answer: str = Field(..., min_length=3, max_length=2000)
    # Además de enseñarla, se la envía por WhatsApp a los clientes que preguntaron.
    reply_to_client: bool = False


class PendingAnswerOut(KnowledgeEntryOut):
    clients_sent: int = 0
    clients_failed: int = 0
    # Por qué algún cliente no recibió la respuesta (ventana de 24 h vencida, WhatsApp sin conectar, etc.).
    client_notice: Optional[str] = None


class ConfigVersionOut(BaseModel):
    number: int
    label: str
    created_at: Optional[datetime] = None
    knowledge_count: Optional[int] = None
    package_count: int = 0
    tone: Optional[str] = None
    is_current: bool = False


class ReadinessItemOut(BaseModel):
    key: str
    title: str
    detail: str
    progress: float
    weight: int


class ReadinessOut(BaseModel):
    score: int
    items: list[ReadinessItemOut]


class PreviewQuoteIn(BaseModel):
    """Una consulta de ejemplo cotizada con las reglas que se están editando (sin guardarlas)."""

    config: Optional[MusicianAssistantConfigUpdate] = None
    members_count: Optional[int] = Field(default=None, ge=1, le=60)
    duration_hours: Optional[float] = Field(default=None, gt=0, le=24)
    zone: Optional[str] = Field(default=None, max_length=120)
    start_time: Optional[str] = Field(default=None, pattern=r"^\d{1,2}:\d{2}$")
    special_date: bool = False
    requested_discount: bool = False


class PreviewQuoteOut(BaseModel):
    total: float
    package_name: str
    summary: str
    lines: list[dict[str, Any]]
    out_of_coverage: bool = False


class PreviewCompareIn(BaseModel):
    config: MusicianAssistantConfigUpdate


class PreviewScenarioOut(BaseModel):
    key: str
    label: str
    current_total: float
    proposed_total: float
    current_summary: str
    proposed_summary: str
    changed: bool


class KnowledgeExtractIn(BaseModel):
    raw_text: str = Field(..., min_length=15, max_length=4000)


class KnowledgeExtractItemOut(BaseModel):
    question: str
    answer: str


class KnowledgeExtractOut(BaseModel):
    knowledge_items: list[KnowledgeExtractItemOut] = Field(default_factory=list)
    voice_examples: list[str] = Field(default_factory=list)
    used_ai: bool = False

