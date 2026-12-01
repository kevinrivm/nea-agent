"""vocerocrm-cloud 248 — Nea manda documentos del negocio (`enviar_documento`).

La herramienta solo existe si el contexto trae `documents`. Manda por
`POST /api/brains/documentos/enviar`; si el CRM no lo mandó, el modelo se
entera y no puede decir que lo mandó.
"""
from __future__ import annotations

import httpx
import respx

from app.crm import CrmConflict, CrmError
from app.crm_brains import BrainsCrmClient
from app.llm import LlmReply, ToolCall
from app.main import create_app
from app.prompt import _lineas_documentos
from app.tools import (
    MAX_DOCUMENTOS_POR_TURNO,
    con_enviar_documento,
    documentos_del_contexto,
)
from tests.conftest import crm_context, despachar, make_ctx, mock_crm_basics

FOLLETO = {
    "id": "doc_malinche",
    "name": "Folleto La Malinche",
    "whenToUse": "Cuando pregunten por la Malinche o pidan el itinerario",
    "departures": ["La Malinche · cumbre al amanecer — 5 y 6 dic 2026"],
}
PAGOS = {"id": "doc_pagos", "name": "Métodos de pago", "whenToUse": "Cuando pregunten cómo pagar", "departures": []}
TERCERO = {"id": "doc_izta", "name": "Folleto Izta", "whenToUse": "Izta", "departures": []}


def _nombres(schemas):
    return {t["function"]["name"] for t in schemas or []}


def _con_documentos(respx_mock, documentos):
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    contexto["documents"] = documentos
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    return rutas


def _crm_que_manda(ctx, respuestas):
    """El CRM del turno con el envío de cloud encima."""
    pedidos = []

    async def enviar(conversation_id, document_id, reenviar=False):
        pedidos.append((document_id, reenviar))
        r = respuestas.pop(0) if respuestas else {"message": {"id": "msg_x", "status": "sent"}}
        if isinstance(r, Exception):
            raise r
        return dict(r)

    ctx.crm.enviar_documento = enviar
    return pedidos


async def _turno(ctx, texto):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text=texto)


def _llamada(doc_id, id_="d", **extra):
    return LlmReply(
        content=None,
        tool_calls=[ToolCall(id=id_, name="enviar_documento", arguments={"documento": doc_id, **extra})],
    )


# ------------------------------------------------------------ piezas puras


def test_documentos_del_contexto_descarta_lo_raro():
    assert documentos_del_contexto({"documents": [FOLLETO]}) == [FOLLETO]
    assert documentos_del_contexto({"documents": [{"id": "doc_x", "name": " X ", "departures": "no"}]}) == [
        {"id": "doc_x", "name": "X", "whenToUse": "", "departures": []}
    ]
    assert documentos_del_contexto({"documents": [{"id": "", "name": "X"}, "x", {"name": "Y"}]}) == []
    assert documentos_del_contexto({}) == []
    assert documentos_del_contexto(None) == []


def test_sin_documentos_no_hay_herramienta_ni_regla():
    assert con_enviar_documento([], []) == []
    assert _lineas_documentos({"documents": []}) == []
    assert _lineas_documentos(None) == []


def test_con_documentos_la_herramienta_lista_ids_cuando_y_salidas():
    [schema] = con_enviar_documento([], [FOLLETO, PAGOS])
    f = schema["function"]
    assert f["name"] == "enviar_documento"
    assert f["parameters"]["properties"]["documento"]["enum"] == ["doc_malinche", "doc_pagos"]
    assert "doc_malinche: Folleto La Malinche — Cuando pregunten por la Malinche" in f["description"]
    assert "5 y 6 dic 2026" in f["description"]
    regla = " ".join(_lineas_documentos({"documents": [FOLLETO]}))
    assert "«Folleto La Malinche»" in regla
    assert "enviar_documento" in regla
    # 1-dic-2026: con una frase de ejemplo («te mandé el folleto…») el modelo la
    # escribía sin llamar la herramienta. La regla pide la llamada primero y no
    # le da una frase de envío para copiar.
    assert "PRIMER paso es llamar enviar_documento" in regla
    assert "te mandé" not in regla
    assert "te mandé" not in f["description"]
    assert "ANTES de escribir tu respuesta" in f["description"]
    # Si el cliente lo pide otra vez, se reenvía: sin esta salida el modelo
    # decía «otra vez van los métodos de pago» sin llamar la herramienta.
    assert "reenviar=true" in regla


# ------------------------------------------------------------ el turno


async def test_manda_el_folleto_y_despues_el_texto(respx_mock):
    ctx = make_ctx()
    rutas = _con_documentos(respx_mock, [FOLLETO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        _llamada("doc_malinche"),
        LlmReply(content="¡Te mandé el folleto con el itinerario completo! 🏔️"),
    ]
    await _turno(ctx, "me pasas info de la malinche?")

    primera = ctx.llm.calls[0]
    assert "enviar_documento" in _nombres(primera["tools"])
    assert "DOCUMENTOS que puedes mandar" in primera["messages"][0]["content"]
    assert pedidos == [("doc_malinche", False)]
    resultado = ctx.llm.calls[1]["messages"][-1]
    assert resultado["role"] == "tool"
    assert "ya le llegó el PDF" in resultado["content"]
    assert rutas["messages"].called


async def test_sin_documents_el_turno_es_el_de_siempre(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    await _turno(ctx, "hola")
    primera = ctx.llm.calls[0]
    assert "enviar_documento" not in _nombres(primera["tools"])
    assert "DOCUMENTOS que puedes mandar" not in primera["messages"][0]["content"]


async def test_si_el_crm_no_lo_manda_el_modelo_no_puede_decir_que_lo_mando(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO])
    _crm_que_manda(ctx, [CrmConflict("canal_sin_documentos")])
    ctx.llm.replies = [_llamada("doc_malinche"), LlmReply(content="Te cuento: la Malinche…")]
    await _turno(ctx, "info de la malinche")
    resultado = ctx.llm.calls[1]["messages"][-1]["content"]
    assert "canal_sin_documentos" in resultado
    assert "NO digas que lo mandaste" in resultado


async def test_ya_enviado_le_dice_que_esta_arriba(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO])
    _crm_que_manda(ctx, [CrmConflict("ya_enviado")])
    ctx.llm.replies = [_llamada("doc_malinche"), LlmReply(content="Lo tienes arriba en el chat 👆")]
    await _turno(ctx, "otra vez la info")
    resultado = ctx.llm.calls[1]["messages"][-1]["content"]
    assert "ya_enviado" in resultado
    assert "reenviar=true" in resultado


async def test_reenviar_viaja_al_crm(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("doc_malinche", reenviar=True), LlmReply(content="Te lo reenvié.")]
    await _turno(ctx, "no me llegó, me lo mandas otra vez?")
    assert pedidos == [("doc_malinche", True)]


async def test_un_fallo_de_red_tampoco_cuenta_como_enviado(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO])
    _crm_que_manda(ctx, [CrmError("timeout")])
    ctx.llm.replies = [_llamada("doc_malinche"), LlmReply(content="Te cuento por aquí.")]
    await _turno(ctx, "info")
    assert "no_enviado" in ctx.llm.calls[1]["messages"][-1]["content"]


async def test_maximo_dos_por_turno_y_sin_repetir(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO, PAGOS, TERCERO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        _llamada("doc_malinche", "a"),
        _llamada("doc_malinche", "b"),
        _llamada("doc_pagos", "c"),
        _llamada("doc_izta", "d"),
        LlmReply(content="Listo, te mandé el folleto y los métodos de pago."),
    ]
    await _turno(ctx, "mándame todo")
    assert MAX_DOCUMENTOS_POR_TURNO == 2
    assert pedidos == [("doc_malinche", False), ("doc_pagos", False)]
    # El mock guarda la MISMA lista de mensajes en cada llamada: se leen todos
    # los resultados de herramienta de la conversación final, en orden.
    herramientas = [m["content"] for m in ctx.llm.calls[-1]["messages"] if m.get("role") == "tool"]
    assert "ya le llegó el PDF" in herramientas[0]
    assert "no lo repitas" in herramientas[1]
    assert "ya le llegó el PDF" in herramientas[2]
    assert "limite_de_documentos" in herramientas[3]


async def test_un_id_inventado_no_llega_al_crm(respx_mock):
    ctx = make_ctx()
    _con_documentos(respx_mock, [FOLLETO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("doc_inventado"), LlmReply(content="Te cuento.")]
    await _turno(ctx, "info")
    assert pedidos == []
    assert "documento_desconocido" in ctx.llm.calls[1]["messages"][-1]["content"]


# ------------------------------------------------------------ el cliente HTTP


@respx.mock
async def test_el_cliente_manda_despacho_y_traduce_las_negativas():
    crm = BrainsCrmClient("http://crm.test", "synthetic", "org-a")
    crm.registrar_despacho("cv_1", "dsp_1")
    ruta = respx.post("http://crm.test/api/brains/documentos/enviar")
    ruta.mock(return_value=httpx.Response(201, json={"message": {"id": "msg_1", "status": "sent"}}))
    r = await crm.enviar_documento("cv_1", "doc_malinche", reenviar=True)
    assert r["message"]["id"] == "msg_1"
    import json

    cuerpo = json.loads(ruta.calls.last.request.content)
    assert cuerpo == {"dispatchId": "dsp_1", "conversationId": "cv_1", "documentId": "doc_malinche", "reenviar": True}

    ruta.mock(return_value=httpx.Response(409, json={"error": {"code": "ya_enviado", "message": "x"}}))
    try:
        await crm.enviar_documento("cv_1", "doc_malinche")
        raise AssertionError("debió negar")
    except CrmConflict as exc:
        assert exc.code == "ya_enviado"

    ruta.mock(return_value=httpx.Response(422, json={"error": {"code": "canal_sin_documentos", "message": "x"}}))
    try:
        await crm.enviar_documento("cv_1", "doc_malinche")
        raise AssertionError("debió negar")
    except CrmConflict as exc:
        assert exc.code == "canal_sin_documentos"


# ------------------------------------------------------------ el candado


async def test_dice_que_lo_mando_sin_mandarlo_y_se_corrige_mandandolo(respx_mock):
    """Caso real (adventuresgi, 1-dic-2026): «te mandé el folleto» sin llamar la herramienta."""
    ctx = make_ctx()
    rutas = _con_documentos(respx_mock, [FOLLETO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        LlmReply(content="¡Claro! Te mandé el folleto con todos los detalles 🙌"),
        _llamada("doc_malinche"),
        LlmReply(content="Te acabo de mandar el folleto con el itinerario 🏔️"),
    ]
    await _turno(ctx, "me pasas info de la malinche?")
    assert pedidos == [("doc_malinche", False)]
    correccion = [m["content"] for m in ctx.llm.calls[1]["messages"] if m.get("role") == "system"][-1]
    assert "no llamaste enviar_documento" in correccion
    assert rutas["messages"].called
    assert not rutas["handoff"].called


async def test_si_insiste_sin_mandarlo_pasa_a_una_persona(respx_mock):
    ctx = make_ctx()
    rutas = _con_documentos(respx_mock, [FOLLETO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        LlmReply(content="Te mandé el folleto 🙌"),
        LlmReply(content="Ya te lo mandé, revísalo."),
    ]
    await _turno(ctx, "info de la malinche")
    assert pedidos == []
    assert rutas["handoff"].called


async def test_hablar_de_un_folleto_ya_mandado_no_dispara_el_candado(respx_mock):
    ctx = make_ctx()
    rutas = _con_documentos(respx_mock, [FOLLETO])
    _crm_que_manda(ctx, [])
    ctx.llm.replies = [LlmReply(content="El folleto que te mandé cubre diciembre; lo tienes arriba 👆")]
    await _turno(ctx, "y diciembre?")
    assert len(ctx.llm.calls) == 1
    assert rutas["messages"].called
    assert not rutas["handoff"].called


async def test_sin_documentos_la_frase_no_se_revisa(respx_mock):
    ctx = make_ctx()
    rutas = mock_crm_basics(respx_mock)
    ctx.llm.replies = [LlmReply(content="Te mandé el folleto por correo ayer.")]
    await _turno(ctx, "hola")
    assert len(ctx.llm.calls) == 1
    assert rutas["messages"].called
