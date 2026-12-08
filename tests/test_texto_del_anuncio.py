"""El anuncio de origen le llega a Nea entero: titular y texto.

VikStore (1-dic-2026): casi todos sus clientes llegan por anuncios. Quien
escribía solo «Precios» desde el anuncio de la boquilla recibía el catálogo
completo, porque Nea solo veía el titular (y en Cloud, ni eso). Además Meta
entregó dos primeros mensajes como `unsupported` y Nea les pidió repetirlos.
"""
from __future__ import annotations

import httpx

from app.main import create_app
from app.profile import BusinessProfile
from app.prompt import TEXTO_ANUNCIO_MAX, build_system_prompt, texto_del_anuncio
from app.state import Conversation
from tests.conftest import despachar, make_ctx, mock_crm_basics

BODY = "Boquilla de silicón para biberón 🍼\nAnti-cólicos, 2 piezas por $149."


def _prompt(ad: dict | None, greeted: bool = False) -> str:
    context = {"contact": {"name": "Ana"}, "adOrigen": ad}
    return build_system_prompt(
        profile=BusinessProfile(),
        context=context,
        conv=Conversation(id=1, wa_identity="525551851055", greeted=greeted),
    ).split("CONTEXTO ACTUAL:", 1)[1]


def _cliente(ctx) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    )


def test_el_texto_del_anuncio_entra_al_prompt_en_una_linea():
    bloque = _prompt({"headline": "Boquilla anti-cólicos", "body": BODY})
    assert 'llegó desde el anuncio: "Boquilla anti-cólicos"' in bloque
    assert "Texto del anuncio: \"Boquilla de silicón para biberón 🍼 Anti-cólicos" in bloque
    assert "sin listar todo el catálogo" in bloque
    assert "Personaliza el saludo mencionando el anuncio" in bloque


def test_sin_titular_basta_el_texto():
    bloque = _prompt({"headline": None, "body": BODY})
    assert "llegó desde un anuncio." in bloque
    assert "Texto del anuncio:" in bloque
    assert "Personaliza el saludo mencionando el anuncio" in bloque


def test_sin_texto_queda_como_antes():
    bloque = _prompt({"headline": "Boquilla", "body": None})
    assert 'llegó desde el anuncio: "Boquilla"' in bloque
    assert "Texto del anuncio" not in bloque
    assert "anuncio" not in _prompt(None)


def test_el_texto_se_aplana_acota_y_no_rompe_comillas():
    assert texto_del_anuncio({"body": '  a\n\n"b"  '}) == "a 'b'"
    assert texto_del_anuncio({"body": "   "}) is None
    assert texto_del_anuncio({"body": 3}) is None
    assert texto_del_anuncio(None) is None
    largo = texto_del_anuncio({"body": "x" * 5000})
    assert largo is not None and len(largo) == TEXTO_ANUNCIO_MAX + 1 and largo.endswith("…")


def _usuario(ctx) -> str:
    return [m["content"] for m in ctx.llm.calls[0]["messages"] if m["role"] == "user"][-1]


async def test_un_no_soportado_desde_anuncio_saluda_sin_pedir_que_repita(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock, ad_headline="Boquilla", ad_body=BODY)
    async with _cliente(ctx) as client:
        await despachar(client, ctx, esperar=True, msg_type="unsupported")
    usuario = _usuario(ctx)
    assert "tocando un anuncio" in usuario
    assert "no le digas que no lo pudiste leer" in usuario
    assert "PRIMERO revisa las instrucciones del negocio" in usuario
    assert "mándalo como texto" not in usuario.lower()
    await ctx.crm.aclose()


async def test_un_no_soportado_sin_anuncio_sigue_siendo_honesto(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    async with _cliente(ctx) as client:
        await despachar(client, ctx, esperar=True, msg_type="unsupported")
    usuario = _usuario(ctx)
    assert "no puedes ver (tipo: unsupported)" in usuario
    assert "tocando un anuncio" not in usuario
    await ctx.crm.aclose()


# Meta 131060 (VikStore, 5-dic-2026): el CRM despacha como `unavailable` el
# primer mensaje que WhatsApp no deja ver en coexistencia.
async def test_un_no_disponible_saluda_sin_culpar_al_lead(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    async with _cliente(ctx) as client:
        await despachar(client, ctx, esperar=True, msg_type="unavailable")
    usuario = _usuario(ctx)
    assert "WhatsApp no dejó ver su mensaje" in usuario
    assert "pregúntale en qué le puedes ayudar" in usuario
    assert "no puedes ver (tipo:" not in usuario
    await ctx.crm.aclose()


async def test_un_no_disponible_desde_anuncio_usa_la_nota_del_anuncio(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock, ad_headline="Boquilla", ad_body=BODY)
    async with _cliente(ctx) as client:
        await despachar(client, ctx, esperar=True, msg_type="unavailable")
    usuario = _usuario(ctx)
    assert "tocando un anuncio" in usuario
    assert "WhatsApp no dejó ver su mensaje (es un fallo" not in usuario
    await ctx.crm.aclose()
