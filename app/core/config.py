from typing import Annotated

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "Chivapp API"
    # Por defecto "production" (fail-closed si se despliega sin definir ENVIRONMENT).
    # En desarrollo local y tests se define ENVIRONMENT=development explícitamente.
    ENVIRONMENT: str = "production"
    API_V1_STR: str = "/api/v1"

    SQLALCHEMY_DATABASE_URI: str
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    # Claves separadas de dominio para HMAC de OTP y cifrado Fernet de Google Calendar (WP-11).
    # Si están vacías, se derivan criptográficamente con separación de dominio desde JWT_SECRET_KEY.
    OTP_SECRET_KEY: str = ""
    GOOGLE_CALENDAR_TOKEN_KEY: str = ""

    BACKEND_CORS_ORIGINS: Annotated[list[str], NoDecode] = [
        "https://chiv.app",
        "https://www.chiv.app",
        "http://localhost:3000",
        "http://localhost:3002",
    ]

    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    # Configurar explícitamente GOOGLE_CALENDAR_ID en el entorno cuando se habilite el Service Account.
    GOOGLE_CALENDAR_ID: str = ""
    GOOGLE_CREDENTIALS_JSON: str = ""
    GOOGLE_OAUTH_REDIRECT_URI: str = "http://localhost:3000/calendar-callback"
    # Permite desactivar el permiso sensible calendar.freebusy en producción mientras Google lo verifica.
    GOOGLE_CALENDAR_FREEBUSY_ENABLED: bool = True
    FACEBOOK_APP_ID: str = ""
    FACEBOOK_APP_SECRET: str = ""
    # Inteligencia Artificial (Gemini API - Interactions API) y WhatsApp Cloud API (Meta Oficial)
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.8-flash"
    # Solo si la API principal rechaza la llamada.
    GEMINI_FALLBACK_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_TRANSCRIBE_MODEL: str = "gemini-3.5-transcribe"
    # Google Maps Platform (Geocoding API / Maps JS API)
    GOOGLE_MAPS_API_KEY: str = ""
    # Búsqueda semántica del asistente (pgvector). Las dimensiones deben coincidir con `vector(768)` de la tabla.
    GEMINI_EMBED_MODEL: str = "gemini-embedding-001"
    ASSISTANT_EMBED_DAILY_LIMIT: int = Field(default=5000, ge=0, le=1_000_000)  # embeddings por día, toda la plataforma
    ASSISTANT_MAX_CHUNKS_PER_PROFILE: int = Field(default=120, ge=1, le=1000)
    # Motor del asistente: «agent» (conversa con memoria y herramientas; el de siempre) o «rules» (reglas + redacción
    # con IA). El motor por reglas queda como respaldo: sin clave, sin cupo, si el modelo falla o tarda demasiado, o si la
    # respuesta no pasa el validador, atiende «rules» ese turno.
    ASSISTANT_ENGINE: str = "agent"
    # Tiempo máximo que el motor con herramientas puede tardar en un turno antes de ceder al motor por reglas.
    ASSISTANT_AGENT_TIME_BUDGET_SECONDS: int = Field(default=20, ge=5, le=60)
    META_WHATSAPP_APP_ID: str = ""
    META_WHATSAPP_APP_SECRET: str = ""
    # ID de la configuración de Embedded Signup (Meta Developers > WhatsApp > Configuración de Embedded Signup).
    META_WHATSAPP_CONFIG_ID: str = ""
    # Conexión manual (ID + token pegados a mano): solo para pruebas internas. En producción queda apagada y los
    # músicos conectan con el botón de Embedded Signup.
    ASSISTANT_MANUAL_WHATSAPP_CONNECT: bool = False
    META_WHATSAPP_VERIFY_TOKEN: str = "chivapp-whatsapp-verify"
    META_GRAPH_API_VERSION: str = "v25.0"  # la que muestra el panel de Meta (cURL de API Setup) al 2026-11-30
    WHATSAPP_DEBOUNCE_SECONDS: float = Field(default=3.5, ge=0.0, le=15.0)
    WHATSAPP_DEBOUNCE_MAX_WAIT_SECONDS: float = Field(default=10.0, ge=0.0, le=30.0)
    # Must match the browser-facing API base (Next.js proxy in local/dev).
    OAUTH_REDIRECT_BASE_URL: str = "http://localhost:3000/api/v1"
    FRONTEND_URL: str = "http://localhost:3000"

    BREVO_API_KEY: str = ""
    EMAIL_FROM: str = "Chivapp <soporte@chiv.app>"
    EMAIL_ENABLED: bool = True

    # Rate Limiting
    RATE_LIMITING_ENABLED: bool = True
    RATE_LIMIT_LOGIN: str = "10/minute"
    RATE_LIMIT_OTP: str = "5/minute"
    RATE_LIMIT_REGISTER: str = "10/minute"
    RATE_LIMIT_PASSWORD_RESET: str = "5/minute"
    RATE_LIMIT_DEFAULT: str = "100/minute"
    RATE_LIMIT_PUBLIC: str = "30/minute"
    RATE_LIMIT_PAYMENT: str = "15/minute"
    # Endpoints que llaman al modelo de IA (simulador y autocompletado): frenan ráfagas; el tope mensual va aparte.
    RATE_LIMIT_ASSISTANT: str = "20/minute"
    # memory:// es por proceso; en producción con varias instancias usar redis://...
    RATE_LIMIT_STORAGE_URI: str = "memory://"
    PUBLIC_CACHE_ENABLED: bool = True
    # Secreto compartido con el proxy de Next.js para confiar en la IP del cliente
    # que reenvía (cabecera x-chivapp-client-ip).
    PROXY_SHARED_SECRET: str = ""

    # Security Headers
    ENABLE_HSTS: bool = False

    # Mercado Pago
    MERCADO_PAGO_ACCESS_TOKEN: str = ""
    MERCADO_PAGO_PUBLIC_KEY: str = ""
    MERCADO_PAGO_WEBHOOK_SECRET: str = ""
    MERCADO_PAGO_SANDBOX: bool = False
    # Public URL for webhooks (in production or ngrok/tunnel; falls back to OAUTH_REDIRECT_BASE_URL)
    MERCADO_PAGO_WEBHOOK_BASE_URL: str = ""
    # Ventana máxima de antigüedad del timestamp en x-signature (24 h para tolerar reintentos diferidos de MP).
    MERCADO_PAGO_WEBHOOK_MAX_AGE_SECONDS: int = 86400
    # Reembolsa automáticamente pagos marcados con needs_refund (duplicados, tardíos o con monto inválido).
    # Parámetros de costo de pasarela Mercado Pago Perú (WP-06: centralizados en configuración).
    GATEWAY_FEE_RATE: float = 0.0412
    GATEWAY_FIXED_FEE_PEN: float = 1.18

    # Política de cancelación (cuando cancela el contratista con el pago retenido).
    # Días de anticipación al evento -> % de reembolso sobre la TARIFA del músico
    # (la comisión de la plataforma y el costo de la pasarela nunca se reembolsan).
    CANCEL_FULL_REFUND_MIN_DAYS: int = Field(default=15, ge=0, le=365)  # 15 días o más: 100 %
    CANCEL_PARTIAL_REFUND_MIN_DAYS: int = Field(default=7, ge=0, le=365)  # entre 7 y 14 días: % parcial
    CANCEL_PARTIAL_REFUND_PERCENT: int = Field(default=50, ge=0, le=100)  # menos de 7 días: 0 %

    # Google Cloud Storage
    GCP_BUCKET_NAME: str = ""
    # Bucket PRIVADO (sin acceso público) para DNI, firmas y comprobantes.
    GCP_PRIVATE_BUCKET_NAME: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if value.startswith("["):
                import json

                return json.loads(value)
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.strip().lower() not in {
            "development",
            "dev",
            "local",
            "test",
            "testing",
        }

    @model_validator(mode="after")
    def validate_production_security(self):
        if self.CANCEL_FULL_REFUND_MIN_DAYS < self.CANCEL_PARTIAL_REFUND_MIN_DAYS:
            raise ValueError(
                "CANCEL_FULL_REFUND_MIN_DAYS debe ser mayor o igual que CANCEL_PARTIAL_REFUND_MIN_DAYS."
            )
        if self.is_production:
            secret = (self.JWT_SECRET_KEY or "").strip()
            lower_secret = secret.lower()
            weak_secrets = {
                "",
                "changeme",
                "secret",
                "supersecret",
                "your-secret-key",
                "dev-secret-key",
                "dev-secret-change-me",
                "test-secret",
            }
            if (
                len(secret) < 32
                or lower_secret in weak_secrets
                or lower_secret.startswith("change-me")
                or lower_secret.startswith("cambiar_por")
            ):
                raise ValueError(
                    "En producción JWT_SECRET_KEY debe tener al menos 32 caracteres y no ser un valor por defecto."
                )
            db_uri_lower = (self.SQLALCHEMY_DATABASE_URI or "").lower()
            if (
                "postgres:postgres@localhost" in db_uri_lower
                or "postgres:postgres@127.0.0.1" in db_uri_lower
            ):
                raise ValueError(
                    "En producción SQLALCHEMY_DATABASE_URI no puede usar las credenciales locales por defecto."
                )
            if not self.ENABLE_HSTS:
                raise ValueError(
                    "En producción ENABLE_HSTS debe ser True."
                )
            if self.GOOGLE_CLIENT_ID.strip():
                redirect_uri = (self.GOOGLE_OAUTH_REDIRECT_URI or "").strip().lower()
                if (
                    not redirect_uri.startswith("https://")
                    or "localhost" in redirect_uri
                    or "127.0.0.1" in redirect_uri
                ):
                    raise ValueError(
                        "En producción GOOGLE_OAUTH_REDIRECT_URI debe usar https:// y no apuntar a localhost cuando GOOGLE_CLIENT_ID está activo."
                    )
            if self.MERCADO_PAGO_SANDBOX:
                raise ValueError(
                    "En producción MERCADO_PAGO_SANDBOX debe ser False."
                )
            if self.MERCADO_PAGO_ACCESS_TOKEN.strip() and not self.MERCADO_PAGO_WEBHOOK_SECRET.strip():
                raise ValueError(
                    "En producción MERCADO_PAGO_WEBHOOK_SECRET es obligatorio cuando Mercado Pago está activo."
                )
            proxy_secret = self.PROXY_SHARED_SECRET.strip()
            proxy_secret_lower = proxy_secret.lower()
            if (
                not proxy_secret
                or len(proxy_secret) < 32
                or proxy_secret_lower in weak_secrets
                or proxy_secret_lower.startswith("cambiar_por")
                or proxy_secret_lower.startswith("change-me")
            ):
                raise ValueError(
                    "En producción PROXY_SHARED_SECRET es obligatorio, debe tener al menos 32 caracteres y no usar un valor de plantilla."
                )
            private_bucket = (self.GCP_PRIVATE_BUCKET_NAME or "").strip()
            public_bucket = (self.GCP_BUCKET_NAME or "").strip()
            if not private_bucket or (public_bucket and private_bucket == public_bucket):
                raise ValueError(
                    "En producción GCP_PRIVATE_BUCKET_NAME es obligatorio y debe ser distinto de GCP_BUCKET_NAME."
                )
            rate_limit_uri = (self.RATE_LIMIT_STORAGE_URI or "").strip().lower()
            if not rate_limit_uri.startswith(("redis://", "rediss://")):
                raise ValueError(
                    "En producción RATE_LIMIT_STORAGE_URI debe apuntar a Redis (redis:// o rediss://)."
                )
            frontend_url = (self.FRONTEND_URL or "").strip().lower()
            if not frontend_url.startswith("https://"):
                raise ValueError(
                    "En producción FRONTEND_URL debe usar https://."
                )
            self.BACKEND_CORS_ORIGINS = [
                origin
                for origin in self.BACKEND_CORS_ORIGINS
                if "localhost" not in origin.lower() and "127.0.0.1" not in origin
            ]
            if not self.BACKEND_CORS_ORIGINS:
                raise ValueError(
                    "En producción BACKEND_CORS_ORIGINS no puede quedar vacío tras descartar orígenes locales."
                )
        return self


settings = Settings()
