"""Nea lee el texto de las imágenes y lo deja en el historial.

Antes la imagen iba adjunta solo en el turno en que llegaba y el historial
guardaba «la tienes adjunta»: desde el mensaje siguiente Nea ya no sabía qué
decía (un precio, un comprobante) y el marcador le mentía.
"""
from __future__ import annotations

import json

import httpx
import respx

from app import media
from app.llm import INSTRUCCION_LEER_IMAGEN, OpenAiLlm
from app.state import InboundMessage
from tests.conftest import IDENTITY, FakeLLM, make_ctx


class CrmConImagen:
    async def get_media(self, media_id: str):
        return b"\x89PNG-falso", "image/png"


def _imagen(caption: str | None = None) -> InboundMessage:
    return InboundMessage(
        wa_message_id="wamid.1",
        identity=IDENTITY,
        type="image",
        media_id="ma_1",
        media_mime="image/png",
        media_caption=caption,
    )


async def test_lo_que_se_lee_queda_en_el_texto_del_turno():
    llm = FakeLLM()
    ctx = make_ctx(llm=llm)
    ctx.crm = CrmConImagen()  # type: ignore[assignment]
    part = await media.describe_item(ctx, _imagen("¿cuánto sale este?"))
    assert part.image_data_uri and part.image_data_uri.startswith("data:image/png;base64,")
    assert llm.lecturas_de_imagen == [part.image_data_uri]
    assert "Paquete Oro / $1,250 MXN" in (part.text or "")
    assert "¿cuánto sale este?" in (part.text or "")
    # Ya no promete una imagen adjunta que el siguiente turno no tendrá.
    assert "la tienes adjunta" not in (part.text or "")


async def test_si_no_se_puede_leer_sigue_con_la_vista():
    llm = FakeLLM()
    llm.lectura_falla = True
    ctx = make_ctx(llm=llm)
    ctx.crm = CrmConImagen()  # type: ignore[assignment]
    part = await media.describe_item(ctx, _imagen())
    assert part.image_data_uri
    assert "en este mensaje la tienes adjunta" in (part.text or "")


def _respuesta(texto: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": texto}}
            ],
        },
    )


@respx.mock
async def test_lee_con_el_modelo_que_oye_cuando_hay_uno():
    ruta = respx.post("http://crm.test/api/brains/llm/chat/completions").mock(
        return_value=_respuesta("Texto: Folio 4471\nMuestra: un comprobante.")
    )
    llm = OpenAiLlm(
        "cred",
        "z-ai/glm-5.3-flash",
        transcribe_model="google/gemini-3.5-flash-lite",
        base_url="http://crm.test/api/brains/llm",
    )
    texto = await llm.leer_imagen("data:image/png;base64,AAAA")
    assert "Folio 4471" in texto
    cuerpo = json.loads(ruta.calls[0].request.content)
    assert cuerpo["model"] == "google/gemini-3.5-flash-lite"
    contenido = cuerpo["messages"][0]["content"]
    assert contenido[0]["text"] == INSTRUCCION_LEER_IMAGEN
    assert contenido[1]["image_url"]["url"] == "data:image/png;base64,AAAA"


@respx.mock
async def test_sin_modelo_que_oye_lee_el_que_conversa():
    ruta = respx.post("http://crm.test/api/brains/llm/chat/completions").mock(
        return_value=_respuesta("Texto: (ninguno)\nMuestra: un perro.")
    )
    for transcribe in ("", "whisper-1"):
        llm = OpenAiLlm(
            "cred", "z-ai/glm-5.3-flash", transcribe_model=transcribe,
            base_url="http://crm.test/api/brains/llm",
        )
        await llm.leer_imagen("data:image/png;base64,AAAA")
    modelos = [json.loads(c.request.content)["model"] for c in ruta.calls]
    assert modelos == ["z-ai/glm-5.3-flash", "z-ai/glm-5.3-flash"]
