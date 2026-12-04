from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api import deps
from app.api.v1.api import api_router
from app.api.v1.endpoints import private_files
from app.core.active_profile import ActiveProfileMiddleware
from app.core.config import settings
from app.core.limiter import limiter, rate_limit_exceeded_handler
from app.core.security import SecurityHeadersMiddleware
from app.db.migrate import run_migrations, run_startup_seeds
from app.db.session import Base, engine
from app.services.uploads import UPLOAD_DIR, _safe_name, ensure_upload_dir, read_upload_bytes
import app.models  # noqa: F401 — registra modelos antes de create_all
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException


class GcsFallbackStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or not settings.GCP_BUCKET_NAME:
                raise
            name = _safe_name(path.lstrip("/"))
            if not name:
                raise
            content = read_upload_bytes(f"/uploads/{name}")
            if content is None:
                raise
            try:
                (ensure_upload_dir() / name).write_bytes(content)
            except Exception:  # noqa: BLE001
                pass
            return await super().get_response(path, scope)

DEV_CORS_ORIGIN_REGEX = (
    r"https?://(localhost|127\.0\.0\.1|.*\.ngrok-free\.app|.*\.ngrok\.io|.*\.loca\.lt)(:\d+)?"
)

IS_PRODUCTION = settings.is_production
_startup_initialized = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _startup_initialized
    if not _startup_initialized:
        if IS_PRODUCTION:
            run_startup_seeds()
        else:
            Base.metadata.create_all(bind=engine)
            run_migrations(engine)
        _startup_initialized = True
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    lifespan=lifespan,
    # En producción no se publica el mapa completo de la API.
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)
# Solo para el esquema (x-forwarded-proto). La IP del cliente para rate limit y
# auditoría se resuelve en app.core.limiter.get_client_ip.
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)


_VALIDATION_MESSAGES_ES = {
    "missing": "Este campo es obligatorio.",
    "string_too_short": "El valor es demasiado corto.",
    "string_too_long": "El valor supera el máximo permitido.",
    "value_error": "El valor ingresado no es válido.",
    "int_parsing": "Debe ser un número entero válido.",
    "float_parsing": "Debe ser un número válido.",
    "date_from_datetime_parsing": "Ingresa una fecha válida (AAAA-MM-DD).",
    "time_parsing": "Ingresa una hora válida (HH:MM).",
    "uuid_parsing": "Identificador con formato inválido.",
}


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    field_errors: dict[str, str] = {}
    for err in exc.errors():
        loc = [str(part) for part in err.get("loc", ()) if part not in ("body", "query", "path")]
        field_key = ".".join(loc) if loc else "general"
        err_type = str(err.get("type") or "")
        raw_msg = str(err.get("msg") or "Valor inválido.")
        if raw_msg.startswith("Value error, "):
            msg = raw_msg[len("Value error, "):]
        else:
            msg = _VALIDATION_MESSAGES_ES.get(err_type, raw_msg)
        if field_key not in field_errors:
            field_errors[field_key] = msg

    summary = next(iter(field_errors.values()), "Revisa los datos ingresados.")
    return JSONResponse(
        status_code=422,
        content={
            "detail": summary,
            "code": "validation_error",
            "field_errors": field_errors,
            "errors": jsonable_encoder(exc.errors()),
        },
    )
# Aplica RATE_LIMIT_DEFAULT a todos los endpoints sin límite propio.
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(ActiveProfileMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.BACKEND_CORS_ORIGINS,
    # En producción solo la lista explícita; en desarrollo también túneles y localhost.
    allow_origin_regex=None if IS_PRODUCTION else DEV_CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Unread-Count", "X-Total-Count", "X-Request-ID"],
)

MAX_JSON_BODY_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_MULTIPART_BODY_BYTES = 16 * 1024 * 1024  # 16 MB


_BODY_TOO_LARGE_DETAIL = "El tamaño de la petición supera el máximo permitido."


class StreamedBodyLimitMiddleware:
    """Corta peticiones sin Content-Length (Transfer-Encoding: chunked) que superan el máximo.

    El middleware de abajo solo ve el encabezado Content-Length, que una petición "chunked"
    no envía; este cuenta los bytes reales que llegan (S-09).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        if b"content-length" in headers or b"transfer-encoding" not in headers:
            await self.app(scope, receive, send)
            return

        content_type = headers.get(b"content-type", b"").decode("latin-1").lower()
        limit = MAX_MULTIPART_BODY_BYTES if "multipart/form-data" in content_type else MAX_JSON_BODY_BYTES
        received = 0
        rejected = False

        async def limited_receive():
            nonlocal received, rejected
            message = await receive()
            if message["type"] != "http.request" or rejected:
                return message
            received += len(message.get("body", b""))
            if received > limit:
                # Se responde 413 desde aquí y se le avisa a la app que el cliente se fue:
                # lanzar un error no sirve, porque FastAPI lo convertiría en un 400.
                rejected = True
                response = JSONResponse(status_code=413, content={"detail": _BODY_TOO_LARGE_DETAIL})
                await response(scope, receive, send)
                return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            if rejected:
                return  # ya se respondió 413; se descarta lo que la app intente enviar después
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not rejected:
                raise


app.add_middleware(StreamedBodyLimitMiddleware)


@app.middleware("http")
async def request_id_and_body_size_limit(request, call_next):
    import uuid

    req_id = (request.headers.get("x-request-id") or "").strip()[:64] or uuid.uuid4().hex
    request.state.request_id = req_id

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            length_val = int(content_length)
            content_type = (request.headers.get("content-type") or "").lower()
            max_allowed = (
                MAX_MULTIPART_BODY_BYTES
                if "multipart/form-data" in content_type
                else MAX_JSON_BODY_BYTES
            )
            if length_val > max_allowed:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "El tamaño de la petición supera el máximo permitido."},
                    headers={"X-Request-ID": req_id},
                )
        except ValueError:
            pass

    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response


@app.middleware("http")
async def harden_upload_responses(request, call_next):
    """Los archivos subidos nunca se interpretan como HTML/JS en nuestro origen."""
    response = await call_next(request)
    if request.url.path.startswith("/uploads/"):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"
        )
    return response


# Debe registrarse antes del mount estático de /uploads.
app.include_router(private_files.router)

ensure_upload_dir()
app.mount("/uploads", GcsFallbackStaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/health")
def health(db: Session = Depends(deps.get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return {"status": "ok"}
