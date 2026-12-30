"""El asistente comparte las fotos, videos y canciones reales del perfil, en un formato que WhatsApp acepta."""

import io

import pytest
from PIL import Image

from app.api.v1.endpoints import assistant as endpoints
from app.models.musician_media import MediaType, MusicianMedia
from app.services import assistant_media as media
from app.services import uploads
from app.services import whatsapp_cloud as wa
from tests.integration.test_assistant_agent import _calls, _result_of, _text, engine  # noqa: F401
from tests.integration.test_assistant_attention import _receive, ready  # noqa: F401
from tests.integration.test_assistant_limits import sent_messages  # noqa: F401
from tests.integration.test_assistant_pause import _chat

pytestmark = pytest.mark.db
VIDEO = "https://www.youtube.com/watch?v=abc400"
SONG = "https://youtu.be/cielito"


def _image(fmt="WEBP", size=(3000, 2000), mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, "red").save(out, format=fmt)
    return out.getvalue()


@pytest.fixture
def gallery(db_session, ready):  # noqa: F811
    _, profile = ready
    for i in range(3):
        db_session.add(MusicianMedia(musician_id=profile.id, type=MediaType.image, url=f"/uploads/f{i}.webp", order_index=i))
    profile.gallery_images = ["/uploads/antigua.jpg"]
    profile.profile_image_url = "/uploads/perfil.jpg"
    profile.videos = [VIDEO, "https://youtu.be/dos"]
    profile.repertoire = [{"title": "Cielito Lindo", "youtube_url": SONG}, {"title": "Volver, volver", "youtube_url": None}]
    db_session.commit()
    return profile


@pytest.fixture
def meta(monkeypatch):
    """Lo que recibiría Meta: fotos subidas y mensajes enviados."""
    box = {"uploads": [], "sent": [], "reject": False}
    monkeypatch.setattr(uploads, "read_upload_bytes", lambda _url: _image())

    def upload(*, content, **_kw):
        box["uploads"].append(content)
        return None if box["reject"] else f"media-{len(box['uploads'])}"

    monkeypatch.setattr(wa, "upload_image", upload)
    monkeypatch.setattr(wa, "_post_whatsapp_payload", lambda *, payload, **_kw: box["sent"].append(payload) or True)
    return box


def _uses(engine, tool, args, reply):  # noqa: F811
    results = []

    def script(_system, steps):
        result = _result_of(steps, tool)
        if result is None:
            return _calls((tool, args))
        results.append(result)
        return _text(reply)

    engine.use(script)
    return results


def test_envia_la_galeria_actual_en_jpg_y_no_repite(client, db_session, gallery, meta, sent_messages, engine):  # noqa: F811
    results = _uses(engine, "send_portfolio_photos", {"limit": 2}, "¡Aquí tienes unas fotos!")
    _receive(client, "¿Tienen fotos?")
    assert [p["image"] for p in meta["sent"]] == [{"id": "media-1"}, {"id": "media-2"}]
    for content in meta["uploads"]:
        with Image.open(io.BytesIO(content)) as image:
            assert image.format == "JPEG" and max(image.size) <= 1600
    assert results[0]["enviados"] == 2
    message = _chat(db_session).messages[-1]
    assert [a["url"] for a in message["attachments"]] == ["/uploads/f0.webp", "/uploads/f1.webp"]
    assert sent_messages[-1]["text"] == "¡Aquí tienes unas fotos!"

    _receive(client, "¿Más fotos?")
    assert [a["url"] for a in _chat(db_session).messages[-1]["attachments"]] == ["/uploads/f2.webp"]
    _receive(client, "¿Y más?")
    assert "ya recibió" in results[-1]["aviso"] and "attachments" not in _chat(db_session).messages[-1]
    shown = client.get(f"/api/v1/assistant/conversations/{_chat(db_session).id}").json()["messages"]
    assert [len(m.get("attachments") or []) for m in shown if m["sender"] == "assistant"] == [2, 1, 0]


def test_si_whatsapp_rechaza_la_foto_manda_el_perfil(  # noqa: F811
    client, db_session, gallery, meta, sent_messages, engine  # noqa: F811
):
    meta["reject"] = True
    _uses(engine, "send_portfolio_photos", {}, "¡Aquí tienes unas fotos!")
    _receive(client, "¿Tienen fotos?")
    text = sent_messages[-1]["text"]
    assert "Si no te llega alguna foto" in text and f"/{gallery.slug}" in text
    message = _chat(db_session).messages[-1]
    assert message["text"] == text and {a["delivery"] for a in message["attachments"]} == {"failed"}
    # Lo que no salió se puede volver a intentar.
    meta["reject"] = False
    _receive(client, "No me llegó ninguna")
    assert len(_chat(db_session).messages[-1]["attachments"]) == 2


def test_envia_videos_empezando_por_el_destacado(client, db_session, gallery, meta, sent_messages, engine):  # noqa: F811
    gallery.showreel_video_url = "https://youtu.be/dos"
    db_session.commit()
    _uses(engine, "send_videos", {"limit": 2}, "¡Mira cómo tocan!")
    _receive(client, "¿Tienen videos?")
    texts = [p["text"]["body"] for p in meta["sent"]]
    assert texts[0].endswith("https://youtu.be/dos") and texts[1].endswith(VIDEO)
    assert sent_messages[-1]["text"] == "¡Mira cómo tocan!"


@pytest.mark.parametrize(
    "asked, video, sent",
    [("cielito lindo", "se envía ahora", 1), ("Volver volver", "no tiene", 0), ("La Bikina", None, 0)],
)
def test_responde_si_toca_una_cancion(  # noqa: F811
    client, db_session, gallery, meta, sent_messages, engine, asked, video, sent  # noqa: F811
):
    results = _uses(engine, "find_song", {"title": asked}, "Te cuento de esa canción.")
    _receive(client, f"¿Tocan {asked}?")
    assert [s["video"] for s in results[0]["encontradas"]] == ([video] if video else [])
    assert len(meta["sent"]) == sent
    if sent:
        assert meta["sent"][0]["text"]["body"].endswith(SONG)


def test_sin_contenido_no_dice_que_lo_envia(client, db_session, ready, meta, sent_messages, engine):  # noqa: F811
    results = _uses(engine, "send_videos", {}, "Aún no tengo videos.")
    _receive(client, "¿Tienen videos?")
    assert results[0]["enviados"] == 0 and "No digas" in results[0]["aviso"] and not meta["sent"]


@pytest.mark.parametrize("fmt, mode", [("PNG", "RGBA"), ("PNG", "P"), ("GIF", "P"), ("JPEG", "CMYK"), ("PNG", "LA")])
def test_convierte_cualquier_formato(fmt, mode):
    out = media.whatsapp_image(_image(fmt, (50, 40), "RGB" if mode == "P" else mode) if mode != "LA" else _la())
    with Image.open(io.BytesIO(out)) as image:
        assert image.format == "JPEG" and image.mode == "RGB"


def _la():
    out = io.BytesIO()
    Image.new("LA", (50, 40)).save(out, format="PNG")
    return out.getvalue()


def test_un_archivo_que_no_es_imagen_no_se_envia():
    assert media.whatsapp_image(b"%PDF-1.4") is None


def test_no_comparte_archivos_privados(db_session, ready):  # noqa: F811
    _, profile = ready
    profile.gallery_images = ["/uploads/private/dni.jpg", "data:image/png;base64,AAAA", "/uploads/ok.jpg"]
    db_session.commit()
    assert media.profile_photos(db_session, profile) == ["/uploads/ok.jpg"]


def test_subida_a_meta(monkeypatch):
    seen = {}

    class Client:
        def __init__(self, **_kw): ...
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url, **kw):
            seen.update(url=url, **kw)
            return type("R", (), {"status_code": 200, "json": lambda _s: {"id": "77"}})()

    monkeypatch.setattr(wa.httpx, "Client", Client)
    assert wa.upload_image(phone_number_id="109", access_token="t", content=b"x") == "77"
    assert seen["url"].endswith("/109/media") and seen["data"]["messaging_product"] == "whatsapp"
    assert endpoints.send_attachments is media.send_attachments


def test_solo_abre_los_formatos_que_se_pueden_subir():
    assert media.whatsapp_image(_image("TIFF", (10, 10))) is None
    for fmt in ("JPEG", "PNG", "WEBP", "GIF"):
        assert media.whatsapp_image(_image(fmt, (10, 10)))
