"""Fotos, videos y canciones del perfil que el asistente comparte con el cliente.

Cada envío se guarda como adjunto del mensaje de la IA: el músico ve en Chivapp qué recibió su cliente y el asistente
no repite lo que ya mandó.
"""

from __future__ import annotations

import io
import logging
import unicodedata
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.musician_media import MediaType, MusicianMedia

logger = logging.getLogger(__name__)

MAX_ITEMS = 3
# WhatsApp solo recibe JPG o PNG de hasta 5 MB; Chivapp acepta también WebP y archivos de hasta 15 MB.
_MAX_SIDE = 1600
_MAX_PIXELS = 50_000_000


def media_urls(db: Session, profile: Any, kind: MediaType) -> list[str]:
    """Archivos que el músico subió a su galería, en el orden que eligió."""
    rows = (
        db.query(MusicianMedia.url)
        .filter(MusicianMedia.musician_id == profile.id, MusicianMedia.type == kind)
        .order_by(MusicianMedia.order_index.asc(), MusicianMedia.created_at.asc())
        .all()
    )
    return [url for (url,) in rows if url]


def gallery_images(db: Session, profile: Any) -> list[str]:
    """La galería actual; los perfiles antiguos solo tienen `profile.gallery_images`."""
    return media_urls(db, profile, MediaType.image) or list(profile.gallery_images or [])


def _shareable(url: Any) -> bool:
    clean = str(url or "").strip()
    return clean.startswith(("https://", "http://", "/uploads/")) and "/uploads/private/" not in clean


def _unique(urls: list[Any]) -> list[str]:
    return list(dict.fromkeys(str(u).strip() for u in urls if _shareable(u)))


def profile_photos(db: Session, profile: Any) -> list[str]:
    return _unique(gallery_images(db, profile)) or _unique([getattr(profile, "profile_image_url", None)])


def profile_videos(db: Session, profile: Any) -> list[str]:
    """Primero el video destacado."""
    saved = [part for value in (profile.videos or []) for part in str(value or "").split(",")]
    urls = _unique([getattr(profile, "showreel_video_url", None), *media_urls(db, profile, MediaType.video), *saved])
    return [u for u in urls if u.startswith("http")]


def _words(text: Any) -> str:
    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " ".join("".join(c if c.isalnum() else " " for c in plain).split())


def find_songs(profile: Any, title: str) -> list[dict[str, str | None]]:
    """Canciones del repertorio que coinciden con lo que pide el cliente."""
    wanted = _words(title)
    if len(wanted) < 3:
        return []
    songs = [s for s in (profile.repertoire or []) if isinstance(s, dict) and s.get("title")]
    songs += [{"title": s} for s in (getattr(profile, "songs", None) or []) if s]
    found: dict[str, dict[str, str | None]] = {}
    for song in songs:
        name = _words(song["title"])
        if f" {wanted} " in f" {name} " or (len(name) > 3 and f" {name} " in f" {wanted} "):
            url = str(song.get("youtube_url") or "").strip()
            found.setdefault(name, {"title": str(song["title"]), "url": url if url.startswith("http") else None})
    return list(found.values())[:MAX_ITEMS]


def public_profile_url(profile: Any) -> str | None:
    slug = str(getattr(profile, "slug", None) or "").strip()
    base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    return f"{base}/{slug}" if slug else None


def already_sent(conversation: Any) -> set[str]:
    return {
        str(item.get("url"))
        for message in (getattr(conversation, "messages", None) or [])
        if isinstance(message, dict) and message.get("delivery") != "failed"
        for item in (message.get("attachments") or [])
        if isinstance(item, dict) and item.get("delivery") != "failed"
    }


def whatsapp_image(content: bytes) -> bytes | None:
    """La foto en JPG y con un peso que WhatsApp acepta. None si no se puede leer."""
    from PIL import Image, ImageOps

    try:
        # Solo los formatos que se pueden subir: los demás lectores de Pillow no hacen falta.
        with Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP", "GIF")) as image:
            image.draft("RGB", (_MAX_SIDE, _MAX_SIDE))  # un JPG enorme se abre ya reducido
            if image.width * image.height > _MAX_PIXELS:
                return None
            image = ImageOps.exif_transpose(image)
            image.thumbnail((_MAX_SIDE, _MAX_SIDE))
            if image.mode != "RGB":
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except Exception:
        logger.warning("No se pudo preparar una foto para WhatsApp.", exc_info=True)
        return None


def send_attachments(
    attachments: list[dict[str, Any]], *, phone_number_id: str, access_token: str | None, to_phone: str
) -> bool:
    """Envía fotos y videos por WhatsApp y marca los que no salieron. True si salieron todos."""
    from app.services import whatsapp_cloud as wa
    from app.services.uploads import read_upload_bytes

    chat = {"phone_number_id": phone_number_id, "access_token": access_token, "to_phone": to_phone}
    for item in attachments:
        url = str(item["url"])
        if item["type"] == "video":
            # La mayoría son enlaces de YouTube o TikTok: van solos para que WhatsApp muestre su vista previa.
            ok = wa.send_text_message(**chat, text=f"🎬 {item.get('title') or 'Video'}\n{url}")
        else:
            content = read_upload_bytes(url)
            image = whatsapp_image(content) if content else None
            media_id = (
                wa.upload_image(phone_number_id=phone_number_id, access_token=access_token, content=image)
                if image
                else None
            )
            if media_id:
                ok = wa.send_image_message(**chat, media_id=media_id)
            else:
                # Una foto alojada fuera de Chivapp: WhatsApp la descarga por su cuenta si es JPG o PNG.
                outside = not content and url.lower().split("?")[0].endswith((".jpg", ".jpeg", ".png"))
                ok = outside and url.startswith("https://") and wa.send_image_message(**chat, image_url=url)
        if not ok:
            item["delivery"] = "failed"
    return not any(item.get("delivery") == "failed" for item in attachments)


def undelivered_note(profile_url: str | None) -> str:
    """Se agrega a la respuesta cuando algo no salió, para no afirmar que llegó."""
    if profile_url:
        return f"Si no te llega alguna foto o video, puedes verlos aquí:\n{profile_url}"
    return "Si no te llega alguna foto o video, avísame por aquí."
