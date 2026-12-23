import base64
import hashlib
import re
from datetime import datetime
from html import escape as html_escape
from html import unescape
from io import BytesIO
from pathlib import Path

from app.core.config import settings
from app.core.timezone import now_peru, to_peru_datetime

from xhtml2pdf import pisa

from app.models.booking import Booking
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.user import User
from app.services.html_sanitizer import sanitize_contract_html
from app.services.uploads import ensure_upload_dir, read_upload_bytes, sniff_content_type

# Coincide con el span de resaltado que genera el editor tipo Word del frontend
# (ver Frontend/src/components/musician/profile-wizard/rich-text-editor.tsx).
VARIABLE_SPAN_PATTERN = re.compile(
    r"<span\b[^>]*data-contract-variable[^>]*>\s*(\{\{[a-z_]+\}\})\s*</span>",
    re.IGNORECASE,
)
PLACEHOLDER_TOKEN_PATTERN = re.compile(r"\{\{[a-z_]+\}\}")
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")

# Compatibilidad: plantillas guardadas antes del pago único (100 %) pueden usar
# este marcador del antiguo anticipo. Ya no se ofrece, pero se sigue
# renderizando (con el monto total) para que nunca quede el marcador crudo.
LEGACY_ADVANCE_PLACEHOLDER = "{{anticipo}}"

MUSICIAN_BLANK_PLACEHOLDERS = {
    "{{nombre_cliente}}",
    "{{documento_cliente}}",
    "{{tipo_evento}}",
    "{{descripcion_evento}}",
    "{{fecha_evento}}",
    "{{hora_evento}}",
    "{{lugar_evento}}",
    "{{duracion_servicio}}",
    "{{monto_total}}",
    LEGACY_ADVANCE_PLACEHOLDER,
}

DEFAULT_CONTRACT_TEMPLATE_TITLE = "Contrato de prestación de servicios musicales"

DEFAULT_CONTRACT_TEMPLATE_BODY = """<h1>Contrato de prestación de servicios musicales</h1>
<h3>Partes</h3>
<p>Entre {{nombre_artista}}, con correo de contacto {{correo_artista}} y teléfono {{telefono_artista}}, en adelante EL ARTISTA, y {{nombre_cliente}}, identificado(a) con {{documento_cliente}}, en adelante EL CLIENTE, se celebra el presente contrato de prestación de servicios musicales con fecha {{fecha_contrato}}.</p>
<h3>Objeto del contrato</h3>
<p>EL ARTISTA se compromete a prestar un servicio musical en vivo de tipo {{tipo_evento}} el día {{fecha_evento}} a las {{hora_evento}} horas, en {{lugar_evento}}, con una duración aproximada de {{duracion_servicio}}.</p>
<p>El repertorio, el formato musical (número de integrantes) y los momentos especiales del evento serán acordados previamente entre las partes por escrito.</p>
<h3>Honorarios y forma de pago</h3>
<p>El monto total acordado por el servicio es {{monto_total}}. EL CLIENTE pagará el 100 % de dicho monto en un único pago a través de Chivapp (Mercado Pago) para confirmar la reserva; no existen pagos posteriores.</p>
<p>Tarifas de referencia de EL ARTISTA: {{tarifa_evento}} por evento completo o {{tarifa_hora}} por hora adicional. El tiempo extra al pactado se cobrará según esta tarifa y deberá acordarse el mismo día del evento.</p>
<h3>Equipo técnico y logística</h3>
<p>EL ARTISTA llevará su propio instrumental y vestuario. El equipo de sonido, iluminación y/o tarima, de ser necesarios, serán coordinados previamente indicando qué parte los proporciona.</p>
<p>EL CLIENTE garantizará un espacio adecuado para la presentación, así como acceso a un punto de energía eléctrica estable si el show lo requiere.</p>
<h3>Obligaciones del artista</h3>
<p>EL ARTISTA se compromete a llegar con un mínimo de 45 minutos de anticipación para el montaje y prueba de sonido, presentar una imagen y desempeño profesional, y cumplir con el repertorio y tiempo acordados, salvo causas de fuerza mayor.</p>
<h3>Obligaciones del cliente</h3>
<p>EL CLIENTE se compromete a confirmar la dirección exacta y datos de contacto del lugar del evento con al menos 48 horas de anticipación, informar oportunamente cualquier cambio de horario o lugar, y realizar los pagos en las fechas acordadas.</p>
<h3>Cancelaciones y reprogramación</h3>
<p>Las cancelaciones y reembolsos se rigen por la política de Chivapp: si EL CLIENTE cancela con 15 días calendario o más de anticipación se le reembolsa el 100 % de la tarifa del artista (la comisión de servicio y el costo de la pasarela de pagos no son reembolsables); entre 7 y 14 días calendario, el 50 % de la tarifa; y con menos de 7 días calendario no hay reembolso. Los reembolsos son revisados y aprobados por Chivapp.</p>
<p>Si EL ARTISTA no pudiera asistir por causas propias, EL CLIENTE recibirá el reembolso del 100 % de lo pagado o, de común acuerdo, se podrá proponer una fecha alternativa o un reemplazo de igual o mejor calidad artística. Toda reprogramación deberá constar por escrito.</p>
<h3>Fuerza mayor y derechos de imagen</h3>
<p>Ninguna de las partes será responsable por el incumplimiento de sus obligaciones cuando este se deba a caso fortuito o fuerza mayor debidamente acreditado.</p>
<p>EL CLIENTE podrá tomar fotografías y videos del evento para uso personal. El uso de dicho material con fines comerciales o publicitarios requerirá la autorización previa y expresa de EL ARTISTA.</p>
<h3>Legislación aplicable y contacto</h3>
<p>El presente contrato se rige por las leyes de la República del Perú. Cualquier controversia será sometida a los jueces y tribunales del distrito judicial correspondiente al lugar del evento.</p>
<p>Para coordinaciones, EL CLIENTE podrá comunicarse con EL ARTISTA mediante {{correo_artista}} o {{telefono_artista}}.</p>"""

CONTRACTOR_BLANK_PLACEHOLDERS = {
    "{{nombre_artista}}",
    "{{correo_artista}}",
    "{{telefono_artista}}",
    "{{tarifa_hora}}",
    "{{tarifa_evento}}",
    "{{tipo_evento}}",
    "{{descripcion_evento}}",
    "{{fecha_evento}}",
    "{{hora_evento}}",
    "{{lugar_evento}}",
    "{{duracion_servicio}}",
    "{{monto_total}}",
    LEGACY_ADVANCE_PLACEHOLDER,
}

# Estilos compartidos con el editor/preview del frontend (ver .contract-doc en
# Frontend/src/app/globals.css) para que el PDF luzca igual a lo escrito.
CONTRACT_PDF_CSS = """
@page { size: A4; margin: 2cm; }
* { box-sizing: border-box; }
body {
    font-family: Helvetica, Arial, sans-serif;
    font-size: 11pt;
    color: #1f2933;
    line-height: 1.6;
}
.contract-body h1 {
    font-size: 18pt;
    font-weight: bold;
    text-align: center;
    color: #111827;
    margin: 0 0 14pt 0;
}
.contract-body h2 {
    font-size: 13pt;
    font-weight: bold;
    text-transform: uppercase;
    color: #111827;
    margin: 14pt 0 6pt 0;
}
.contract-body h3 {
    font-size: 11.5pt;
    font-weight: bold;
    text-transform: uppercase;
    color: #111827;
    margin: 12pt 0 5pt 0;
}
.contract-body p { margin: 0 0 8pt 0; text-align: justify; color: #374151; }
.contract-body ul, .contract-body ol { margin: 0 0 8pt 0; padding-left: 18pt; color: #374151; }
.contract-body li { margin-bottom: 3pt; }
.contract-body blockquote {
    margin: 8pt 0;
    padding: 6pt 10pt;
    border-left: 3pt solid #d1d5db;
    color: #4b5563;
}
.contract-body strong { font-weight: bold; }
.contract-body em { font-style: italic; }
.contract-body u { text-decoration: underline; }
.contract-body s { text-decoration: line-through; }
.contract-body hr { border: none; border-top: 1pt solid #d1d5db; margin: 12pt 0; }
.contract-body img { max-width: 100%; }
.acceptance-block { margin-top: 14pt; font-size: 10pt; color: #4b5563; }
table.signature-table { width: 100%; margin-top: 30pt; border-collapse: collapse; }
td.signature-cell { width: 50%; font-size: 11pt; vertical-align: top; padding-right: 12pt; }
.signature-label { font-weight: bold; }
.signature-spacer { height: 34pt; }
.signature-image { height: 44pt; }
.signature-line { border-top: 1pt solid #9ca3af; padding-top: 4pt; margin-top: 4pt; }
"""

_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _format_price(value) -> str | None:
    if value is None:
        return None
    return f"S/ {float(value):,.2f}"


def _build_musician_context(profile: MusicianProfile, user: User) -> dict[str, str]:
    contract_date = now_peru().strftime("%d/%m/%Y")
    return {
        "{{nombre_artista}}": profile.stage_name or user.fullname,
        "{{correo_artista}}": user.email,
        "{{telefono_artista}}": user.phone or "—",
        "{{tarifa_hora}}": _format_price(profile.price_per_hour) or "—",
        "{{tarifa_evento}}": _format_price(profile.price_per_event) or "—",
        "{{fecha_contrato}}": contract_date,
    }


def _build_contractor_context(profile: ContractorProfile, user: User) -> dict[str, str]:
    contract_date = now_peru().strftime("%d/%m/%Y")
    return {
        "{{nombre_cliente}}": user.fullname,
        "{{documento_cliente}}": profile.document_number or "—",
        "{{tipo_documento_cliente}}": profile.document_type or "—",
        "{{direccion_cliente}}": profile.address or "—",
        "{{ciudad_cliente}}": profile.city or "—",
        "{{correo_cliente}}": user.email,
        "{{telefono_cliente}}": user.phone or "—",
        "{{fecha_contrato}}": contract_date,
    }


def _unwrap_variable_spans(value: str) -> str:
    """Quita el span de resaltado de variables, dejando el token `{{clave}}`."""
    return VARIABLE_SPAN_PATTERN.sub(r"\1", value)


def _replace_placeholders(
    text: str,
    context: dict[str, str],
    blank_placeholders: set[str] | None = None,
    *,
    escape_values: bool = False,
) -> str:
    blanks = blank_placeholders or set()
    unwrapped = _unwrap_variable_spans(text)

    def replacer(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in context:
            value = context[token]
            # Nombres, direcciones, etc. son texto del usuario: escapar en HTML.
            return html_escape(str(value)) if escape_values else value
        if token in blanks:
            return "________________________"
        return token

    return PLACEHOLDER_TOKEN_PATTERN.sub(replacer, unwrapped)


def contract_html_text_length(value: str | None) -> int:
    """Longitud del texto real (sin etiquetas HTML); útil para validar contenido mínimo."""
    if not value:
        return 0
    text = HTML_TAG_PATTERN.sub(" ", value)
    text = unescape(text)
    return len(" ".join(text.split()))


def _upload_image_data_uri(upload_url: str | None) -> str | None:
    """Imagen subida (disco o GCS, pública o privada) como data URI, validando
    el tipo por su contenido."""
    data = read_upload_bytes(upload_url)
    if not data:
        return None
    mime = sniff_content_type(data[:16])
    if not mime or not mime.startswith("image/"):
        return None
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _deny_external_resources(uri: str, rel: str) -> str:
    """link_callback de xhtml2pdf: impide que el HTML del contrato haga que el
    servidor descargue URLs externas o lea archivos locales (SSRF / LFI).
    Solo se permiten data URIs, que se generan del lado del servidor."""
    if uri.startswith("data:"):
        return uri
    return ""


IMG_TAG_PATTERN = re.compile(r'(<img\b[^>]*\bsrc=["\'])([^"\']+)(["\'][^>]*>)', re.IGNORECASE)


def _inline_local_images(html: str) -> str:
    """Convierte imágenes/logos subidos por el músico (`/uploads/...`) a data URIs
    para que xhtml2pdf pueda incrustarlas sin depender de un servidor accesible."""

    def replacer(match: re.Match[str]) -> str:
        prefix, src, suffix = match.group(1), match.group(2), match.group(3)
        if src.startswith("data:"):
            return match.group(0)
        data_uri = _upload_image_data_uri(src)
        if not data_uri:
            return match.group(0)
        return f"{prefix}{data_uri}{suffix}"

    return IMG_TAG_PATTERN.sub(replacer, html)


def _signature_block_html(data_uri: str | None) -> str:
    if data_uri:
        return f'<img class="signature-image" src="{data_uri}" />'
    return '<div class="signature-spacer"></div>'


def _render_html_document(
    *,
    title: str,
    body_html: str,
    left_label: str,
    left_name: str,
    right_label: str,
    right_name: str,
    left_signature_data_uri: str | None = None,
    right_signature_data_uri: str | None = None,
    acceptance_lines: list[str] | None = None,
    addendum_lines: list[str] | None = None,
) -> str:
    acceptance_html = ""
    if acceptance_lines:
        acceptance_html = '<div class="acceptance-block">' + "".join(
            f"<p>{line}</p>" for line in acceptance_lines
        ) + "</div>"
    # Constancias posteriores a la firma (cambio de fecha): van después de las firmas, sin tocar el texto firmado.
    addendum_html = ""
    if addendum_lines:
        addendum_html = '<div class="acceptance-block">' + "".join(
            f"<p>{line}</p>" for line in addendum_lines
        ) + "</div>"
    left_signature_html = _signature_block_html(left_signature_data_uri)
    right_signature_html = _signature_block_html(right_signature_data_uri)
    body_with_images = _inline_local_images(body_html)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<title>{title}</title>
<style>{CONTRACT_PDF_CSS}</style>
</head>
<body>
<div class="contract-body">{body_with_images}</div>
{acceptance_html}
<table class="signature-table">
<tr>
<td class="signature-cell">
<div class="signature-label">{html_escape(left_label)}</div>
{left_signature_html}
<div class="signature-line">{html_escape(left_name)}</div>
</td>
<td class="signature-cell">
<div class="signature-label">{html_escape(right_label)}</div>
{right_signature_html}
<div class="signature-line">{html_escape(right_name)}</div>
</td>
</tr>
</table>
{addendum_html}
</body>
</html>"""


from collections import OrderedDict
import threading

_PDF_RENDER_CACHE: OrderedDict[str, bytes] = OrderedDict()
_PDF_RENDER_CACHE_MAX_ITEMS = 64
_PDF_RENDER_CACHE_LOCK = threading.Lock()
_PDF_RENDER_SEMAPHORE = threading.BoundedSemaphore(4)


def _pdf_bytes_from_html(html: str) -> bytes:
    cache_key = hashlib.sha256(html.encode("utf-8")).hexdigest()
    with _PDF_RENDER_CACHE_LOCK:
        cached = _PDF_RENDER_CACHE.get(cache_key)
        if cached is not None:
            _PDF_RENDER_CACHE.move_to_end(cache_key)
            return cached

    with _PDF_RENDER_SEMAPHORE:
        buffer = BytesIO()
        result = pisa.CreatePDF(
            html, dest=buffer, encoding="utf-8", link_callback=_deny_external_resources
        )
        if result.err:
            raise RuntimeError("No se pudo generar el PDF del contrato")
        pdf_bytes = buffer.getvalue()

    with _PDF_RENDER_CACHE_LOCK:
        _PDF_RENDER_CACHE[cache_key] = pdf_bytes
        _PDF_RENDER_CACHE.move_to_end(cache_key)
        while len(_PDF_RENDER_CACHE) > _PDF_RENDER_CACHE_MAX_ITEMS:
            _PDF_RENDER_CACHE.popitem(last=False)
    return pdf_bytes


def _write_pdf_bytes(filename_prefix: str, pdf_bytes: bytes) -> str:
    ensure_upload_dir()
    filename = f"{filename_prefix}-{now_peru().strftime('%Y%m%d%H%M%S')}.pdf"
    destination = ensure_upload_dir() / filename
    destination.write_bytes(pdf_bytes)
    return f"/uploads/{filename}"


def _build_booking_context(
    booking: Booking,
    profile: MusicianProfile,
    musician_user: User,
    contractor: ContractorProfile,
    contractor_user: User,
) -> dict[str, str]:
    context = _build_musician_context(profile, musician_user)
    location_parts = [booking.location_address]
    if booking.location_city:
        location_parts.append(booking.location_city)
    if booking.location_reference:
        location_parts.append(booking.location_reference)

    duration = "—"
    if booking.end_time:
        duration = (
            f"{booking.start_time.strftime('%H:%M')} - "
            f"{booking.end_time.strftime('%H:%M')}"
        )

    context.update(
        {
            "{{nombre_cliente}}": contractor_user.fullname,
            "{{documento_cliente}}": contractor.document_number or "—",
            "{{tipo_documento_cliente}}": contractor.document_type or "—",
            "{{direccion_cliente}}": contractor.address or "—",
            "{{ciudad_cliente}}": contractor.city or "—",
            "{{correo_cliente}}": contractor_user.email,
            "{{telefono_cliente}}": contractor_user.phone or "—",
            "{{fecha_evento}}": booking.event_date.strftime("%d/%m/%Y"),
            "{{hora_evento}}": booking.start_time.strftime("%H:%M"),
            "{{lugar_evento}}": ", ".join(location_parts),
            "{{duracion_servicio}}": duration,
            "{{tipo_evento}}": booking.event_type,
            "{{descripcion_evento}}": booking.event_description or "—",
            "{{monto_total}}": _format_price(booking.price_agreed) or "—",
        }
    )
    # Plantillas antiguas: el "anticipo" ahora es el pago único del total.
    context[LEGACY_ADVANCE_PLACEHOLDER] = context["{{monto_total}}"]
    return context


def compute_contract_body_sha256(title: str | None, body: str | None) -> str:
    payload = f"{(title or '').strip()}\n{(body or '').strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_CURRENT_DEFAULT_POLICY_PHRASE = (
    "con 15 días calendario o más de anticipación se le reembolsa el 100 % de la tarifa del artista "
    "(la comisión de servicio y el costo de la pasarela de pagos no son reembolsables); "
    "entre 7 y 14 días calendario, el 50 % de la tarifa; "
    "y con menos de 7 días calendario no hay reembolso."
)
# Redacción anterior: el reembolso se calculaba sobre "lo pagado" sin el costo de pasarela.
_PREVIOUS_DEFAULT_POLICY_PHRASE = (
    "con 15 días calendario o más de anticipación se le reembolsa el 100 % de lo pagado "
    "(sin el costo de la pasarela de pagos); entre 7 y 14 días calendario, el 50 %; "
    "y con menos de 7 días calendario no hay reembolso."
)
_LEGACY_DEFAULT_POLICY_PHRASE = (
    "con más de 15 días de anticipación se le reembolsa el 100 % de lo pagado "
    "(sin el costo de la pasarela de pagos); entre 7 y 15 días, el 50 %; "
    "y con menos de 7 días no hay reembolso."
)


def apply_cancellation_policy_to_contract_html(html: str | None) -> str:
    if not html:
        return ""
    full_days = int(settings.CANCEL_FULL_REFUND_MIN_DAYS)
    partial_days = int(settings.CANCEL_PARTIAL_REFUND_MIN_DAYS)
    partial_pct = int(settings.CANCEL_PARTIAL_REFUND_PERCENT)
    replacement = (
        f"con {full_days} días calendario o más de anticipación se le reembolsa el 100 % de la tarifa del artista "
        f"(la comisión de servicio y el costo de la pasarela de pagos no son reembolsables); "
        f"entre {partial_days} y {max(partial_days, full_days - 1)} días calendario, "
        f"el {partial_pct} % de la tarifa; y con menos de {partial_days} días calendario no hay reembolso."
    )
    return (
        html.replace(_CURRENT_DEFAULT_POLICY_PHRASE, replacement)
        .replace(_PREVIOUS_DEFAULT_POLICY_PHRASE, replacement)
        .replace(_LEGACY_DEFAULT_POLICY_PHRASE, replacement)
    )


def build_default_contract_template_body() -> str:
    return apply_cancellation_policy_to_contract_html(DEFAULT_CONTRACT_TEMPLATE_BODY)


def _booking_contract_content(
    booking: Booking,
    profile: MusicianProfile,
    musician_user: User,
    contractor: ContractorProfile,
    contractor_user: User,
) -> tuple[str, str, dict[str, str]]:
    template_body = profile.contract_template_body
    if contract_html_text_length(template_body) < 50:
        template_body = build_default_contract_template_body()
    else:
        template_body = apply_cancellation_policy_to_contract_html(template_body)

    raw_title = (
        profile.contract_template_title
        or f"{DEFAULT_CONTRACT_TEMPLATE_TITLE} - {profile.stage_name or musician_user.fullname}"
    )
    raw_body = sanitize_contract_html(template_body) or ""
    context = _build_booking_context(
        booking,
        profile,
        musician_user,
        contractor,
        contractor_user,
    )
    all_blanks = MUSICIAN_BLANK_PLACEHOLDERS | CONTRACTOR_BLANK_PLACEHOLDERS
    title = _replace_placeholders(raw_title, context, all_blanks)
    body = _replace_placeholders(raw_body, context, all_blanks, escape_values=True)
    context["__body_sha256__"] = compute_contract_body_sha256(title, body)
    context["__cancellation_policy__"] = (
        f"{int(settings.CANCEL_FULL_REFUND_MIN_DAYS)}d/"
        f"{int(settings.CANCEL_PARTIAL_REFUND_MIN_DAYS)}d/"
        f"{int(settings.CANCEL_PARTIAL_REFUND_PERCENT)}%"
    )
    return title, body, context


def build_booking_contract_snapshot(
    booking: Booking,
    profile: MusicianProfile,
    musician_user: User,
    contractor: ContractorProfile,
    contractor_user: User,
) -> tuple[str, str, dict[str, str]]:
    """Renderiza y congela título/cuerpo/contexto del contrato para la solicitud."""
    return _booking_contract_content(
        booking,
        profile,
        musician_user,
        contractor,
        contractor_user,
    )


def _resolve_signature_data_uri(
    upload_url: str | None,
    *,
    required: bool,
    missing_message: str,
) -> str | None:
    if not upload_url:
        if required:
            raise ValueError(missing_message)
        return None
    data_uri = _upload_image_data_uri(upload_url)
    if data_uri is None and required:
        raise ValueError(missing_message)
    return data_uri


def render_contract_pdf_bytes(
    *,
    title: str,
    body: str,
    context: dict[str, str] | None,
    signature_image_url: str | None = None,
    musician_signature_url: str | None = None,
    signed_at: datetime | None = None,
    sign_ip: str | None = None,
    addendum_lines: list[str] | None = None,
) -> bytes:
    """Genera un PDF en memoria a partir del snapshot persistido (sin guardar archivo)."""
    ctx = context or {}
    right_signature_data_uri: str | None = None
    left_signature_data_uri: str | None = None
    acceptance_lines: list[str] | None = None
    pdf_title = title

    left_signature_data_uri = _resolve_signature_data_uri(
        musician_signature_url,
        required=False,
        missing_message="No se encontró la imagen de firma del músico",
    )

    if signature_image_url:
        right_signature_data_uri = _resolve_signature_data_uri(
            signature_image_url,
            required=False,
            missing_message="No se encontró la imagen de firma del contratista",
        )

    if signed_at is not None or signature_image_url:
        if signed_at is not None:
            peru_signed_at = to_peru_datetime(signed_at)
            signed_at_label = (
                peru_signed_at.strftime("%d/%m/%Y %H:%M (Hora Perú)")
                if peru_signed_at
                else signed_at.strftime("%d/%m/%Y %H:%M")
            )
            safe_sign_ip = html_escape(str(sign_ip)) if sign_ip else ""
            signed_sha = html_escape(str(ctx.get("__signed_body_sha256__") or ""))
            acceptance_lines = [
                "<b>Aceptación electrónica del contrato (clickwrap)</b>",
                (
                    f"Aceptado electrónicamente por {html_escape(ctx.get('{{nombre_cliente}}', 'el cliente'))} el {html_escape(signed_at_label)}"
                    + (f" · IP: {safe_sign_ip}" if safe_sign_ip else "")
                    + (f" · Integridad SHA-256: {signed_sha[:16]}…" if signed_sha else "")
                    + "."
                ),
            ]
        pdf_title = f"{title} (firmado)"

    html = _render_html_document(
        title=html_escape(pdf_title),
        body_html=sanitize_contract_html(body) or "",
        left_label="EL ARTISTA",
        left_name=ctx.get("{{nombre_artista}}", "—"),
        right_label="EL CLIENTE",
        right_name=ctx.get("{{nombre_cliente}}", "—"),
        left_signature_data_uri=left_signature_data_uri,
        right_signature_data_uri=right_signature_data_uri,
        acceptance_lines=acceptance_lines,
        addendum_lines=addendum_lines,
    )
    return _pdf_bytes_from_html(html)


def generate_booking_musician_contract_pdf(
    booking: Booking,
    profile: MusicianProfile,
    musician_user: User,
    contractor: ContractorProfile,
    contractor_user: User,
) -> str:
    """Legacy: escribe PDF a disco. Preferir build_booking_contract_snapshot."""
    title, body, context = build_booking_contract_snapshot(
        booking,
        profile,
        musician_user,
        contractor,
        contractor_user,
    )
    pdf_bytes = render_contract_pdf_bytes(
        title=title,
        body=body,
        context=context,
        musician_signature_url=getattr(profile, "signature_image_url", None),
    )
    return _write_pdf_bytes(f"contract-booking-{booking.id}", pdf_bytes)


def generate_signed_booking_contract_pdf(
    booking: Booking,
    profile: MusicianProfile,
    musician_user: User,
    contractor: ContractorProfile,
    contractor_user: User,
    *,
    signature_image_url: str,
    signed_at: datetime,
    sign_ip: str,
) -> str:
    """Legacy: escribe PDF firmado a disco. Preferir render_contract_pdf_bytes."""
    title, body, context = build_booking_contract_snapshot(
        booking,
        profile,
        musician_user,
        contractor,
        contractor_user,
    )
    pdf_bytes = render_contract_pdf_bytes(
        title=title,
        body=body,
        context=context,
        signature_image_url=signature_image_url,
        musician_signature_url=getattr(profile, "signature_image_url", None),
        signed_at=signed_at,
        sign_ip=sign_ip,
    )
    return _write_pdf_bytes(f"contract-signed-{booking.id}", pdf_bytes)


def _write_private_pdf_bytes(filename_prefix: str, pdf_bytes: bytes, *, owner_id=None, db=None) -> str:
    from app.models.uploaded_file import UploadedFile
    from app.services.uploads import PRIVATE_URL_PREFIX, _store_private

    filename = f"{filename_prefix}-{now_peru().strftime('%Y%m%d%H%M%S')}.pdf"
    # Va al bucket privado en producción (el disco de Cloud Run es efímero y por instancia).
    _store_private(filename, pdf_bytes, "application/pdf")
    if db is not None and owner_id is not None:
        existing = db.query(UploadedFile).filter(UploadedFile.filename == filename).first()
        if not existing:
            db.add(
                UploadedFile(
                    filename=filename,
                    owner_user_id=owner_id,
                    content_type="application/pdf",
                    size_bytes=len(pdf_bytes),
                )
            )
            db.flush()
    return f"{PRIVATE_URL_PREFIX}{filename}"


def generate_musician_contract_pdf(profile: MusicianProfile, user: User, *, db=None) -> str:
    raw_title = profile.contract_template_title or f"Contrato de servicios - {profile.stage_name}"
    raw_body = sanitize_contract_html(
        profile.contract_template_body
        or f"<p>Contrato estándar de prestación de servicios musicales para {html_escape(profile.stage_name or '')}.</p>"
    ) or ""
    context = _build_musician_context(profile, user)
    title = _replace_placeholders(raw_title, context, MUSICIAN_BLANK_PLACEHOLDERS)
    body = _replace_placeholders(raw_body, context, MUSICIAN_BLANK_PLACEHOLDERS, escape_values=True)
    left_signature = _resolve_signature_data_uri(
        profile.signature_image_url,
        required=False,
        missing_message="No se encontró la imagen de firma del músico",
    )

    html = _render_html_document(
        title=html_escape(title),
        body_html=body,
        left_label="EL ARTISTA",
        left_name=context["{{nombre_artista}}"],
        right_label="EL CLIENTE",
        right_name="Nombre, documento y firma",
        left_signature_data_uri=left_signature,
    )
    pdf_bytes = _pdf_bytes_from_html(html)
    return _write_private_pdf_bytes(f"contract-musician-{profile.id}", pdf_bytes, owner_id=user.id, db=db)


def generate_contractor_contract_pdf(profile: ContractorProfile, user: User) -> str:
    raise NotImplementedError(
        "Solo los músicos pueden generar plantillas PDF de contrato"
    )
