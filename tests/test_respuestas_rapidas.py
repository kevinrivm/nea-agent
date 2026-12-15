"""vocerocrm-cloud 259 — Nea manda respuestas rápidas del negocio TAL CUAL.

La herramienta `enviar_respuesta_rapida` solo existe si el contexto trae
`quickReplies`. El CRM manda el texto (y la imagen) que guardó el dueño por
`POST /api/brains/respuestas-rapidas/enviar`: el modelo nunca ve ni escribe su
contenido. Si el CRM no la mandó, el modelo se entera y no puede decir que la
mandó.

PRUEBA GEMELA: su gemela es `tests/unit/respuestas-agente-contrato.test.ts` en
vocerocrm-cloud. Las constantes de la sección «Contrato» (`CUERPO_GEMELO`,
`RUTA_GEMELA`, `QUICK_REPLIES_GEMELO`, `CODIGOS_GEMELOS`) están fijadas en los
dos repos: cambiar un lado obliga a cambiar el otro.
"""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from app.candados import afirma_documento_enviado, afirma_respuesta_enviada
from app.crm import CrmConflict, CrmError
from app.crm_brains import RUTA_RESPUESTA_RAPIDA, BrainsCrmClient
from app.ensayo import CrmDeEnsayo
from app.llm import LlmReply, ToolCall
from app.main import create_app
from app.prompt import _lineas_respuestas_rapidas
from app.tools import (
    MAX_RESPUESTAS_POR_TURNO,
    con_enviar_respuesta_rapida,
    respuestas_del_contexto,
)
from tests.conftest import crm_context, despachar, make_ctx, mock_crm_basics

# ------------------------------------------------------------ contrato (gemelo)

CUERPO_GEMELO = {
    "dispatchId": "dsp_gemelo",
    "conversationId": "cv_gemelo",
    "quickReplyId": "qr_gemelo",
    "reenviar": True,
}
RUTA_GEMELA = "/api/brains/respuestas-rapidas/enviar"
QUICK_REPLIES_GEMELO = [
    {
        "id": "qr_gemelo",
        "name": "cuenta",
        "whenToUse": "Cuando el cliente pida la cuenta para transferir",
        "hasImage": True,
    }
]
CODIGOS_GEMELOS = [
    "not_found",
    "dispatch_desconocido",
    "conversacion_no_corresponde",
    "en_curso",
    "limite_por_despacho",
    "ya_enviado",
    "ai_paused",
    "dispatch_superado",
    "canal_sin_adjuntos",
    "fuera_de_ventana",
    "envio_fallido",
    "test_expired",
]
# El estado HTTP de cada código según el contrato §2.9.
ESTADO_DE_CODIGO = {
    "not_found": 404,
    "dispatch_desconocido": 404,
    "conversacion_no_corresponde": 422,
    "en_curso": 409,
    "limite_por_despacho": 409,
    "ya_enviado": 409,
    "ai_paused": 409,
    "dispatch_superado": 409,
    "canal_sin_adjuntos": 422,
    "fuera_de_ventana": 422,
    "envio_fallido": 502,
    "test_expired": 403,
}

CUENTA = QUICK_REPLIES_GEMELO[0]
HORARIO = {"id": "qr_horario", "name": "horario", "whenToUse": "Cuando pregunten el horario", "hasImage": False}


def _nombres(schemas):
    return {t["function"]["name"] for t in schemas or []}


def _con_respuestas(respx_mock, respuestas):
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    contexto["quickReplies"] = respuestas
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    return rutas


def _crm_que_manda(ctx, respuestas):
    """El CRM del turno con el envío de cloud encima."""
    pedidos = []

    async def enviar(conversation_id, quick_reply_id, reenviar=False):
        pedidos.append((quick_reply_id, reenviar))
        r = respuestas.pop(0) if respuestas else {"message": {"id": "msg_qr", "status": "sent"}}
        if isinstance(r, Exception):
            raise r
        return dict(r)

    ctx.crm.enviar_respuesta_rapida = enviar
    return pedidos


async def _turno(ctx, texto):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text=texto)


def _llamada(qr_id, id_="q", **extra):
    return LlmReply(
        content=None,
        tool_calls=[ToolCall(id=id_, name="enviar_respuesta_rapida", arguments={"respuesta": qr_id, **extra})],
    )


def _enviados(rutas):
    return [json.loads(c.request.content)["text"] for c in rutas["messages"].calls]


# ------------------------------------------------------------ piezas puras


def test_respuestas_del_contexto_descarta_lo_raro():
    assert respuestas_del_contexto({"quickReplies": QUICK_REPLIES_GEMELO}) == QUICK_REPLIES_GEMELO
    assert respuestas_del_contexto(
        {"quickReplies": [{"id": "qr_x", "name": " /cuenta ", "whenToUse": 3, "hasImage": "sí", "text": "CLABE 0123"}]}
    ) == [{"id": "qr_x", "name": "cuenta", "whenToUse": "", "hasImage": False}]
    assert respuestas_del_contexto({"quickReplies": [{"id": "", "name": "X"}, "x", {"name": "Y"}, {"id": "qr", "name": " "}]}) == []
    assert respuestas_del_contexto({"quickReplies": "no"}) == []
    assert respuestas_del_contexto({}) == []
    assert respuestas_del_contexto(None) == []


def test_sin_quick_replies_no_hay_herramienta_ni_regla():
    assert con_enviar_respuesta_rapida([], []) == []
    assert _lineas_respuestas_rapidas({"quickReplies": []}) == []
    assert _lineas_respuestas_rapidas(None) == []


def test_la_herramienta_lista_ids_cuando_e_imagen():
    [schema] = con_enviar_respuesta_rapida([], respuestas_del_contexto({"quickReplies": [CUENTA, HORARIO]}))
    f = schema["function"]
    assert f["name"] == "enviar_respuesta_rapida"
    assert f["parameters"]["properties"]["respuesta"]["enum"] == ["qr_gemelo", "qr_horario"]
    assert f["parameters"]["required"] == ["respuesta"]
    assert "reenviar" in f["parameters"]["properties"]
    assert "qr_gemelo: cuenta — Cuando el cliente pida la cuenta para transferir (con imagen)" in f["description"]
    assert "qr_horario: horario — Cuando pregunten el horario" in f["description"]
    assert "qr_horario: horario — Cuando pregunten el horario (con imagen)" not in f["description"]
    assert "TAL CUAL" in f["description"]
    assert "nunca escribes su contenido" in f["description"]
    assert "ANTES de escribir tu texto" in f["description"]


def test_la_regla_del_prompt_deja_los_datos_al_crm():
    regla = " ".join(_lineas_respuestas_rapidas({"quickReplies": QUICK_REPLIES_GEMELO}))
    assert regla.startswith("- RESPUESTAS RÁPIDAS que puedes mandar tal cual con la herramienta enviar_respuesta_rapida")
    assert "«cuenta» (Cuando el cliente pida la cuenta para transferir)" in regla
    assert "PRIMER paso es llamar enviar_respuesta_rapida" in regla
    assert "NUNCA lo escribes" in regla
    assert "regla de no escribir datos bancarios" in regla
    assert "reenviar=true" in regla
    # Sin frase de ejemplo que el modelo copie sin llamar la herramienta (248).
    assert "te mandé" not in regla


# ------------------------------------------------------------ el turno


async def test_manda_la_cuenta_y_despues_el_texto(respx_mock):
    ctx = make_ctx()
    rutas = _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        _llamada("qr_gemelo"),
        LlmReply(content="Listo, ahí la tienes. Cuando transfieras mándame el comprobante 🙌"),
    ]
    await _turno(ctx, "quiero pagar por transferencia")

    primera = ctx.llm.calls[0]
    assert "enviar_respuesta_rapida" in _nombres(primera["tools"])
    assert "RESPUESTAS RÁPIDAS que puedes mandar" in primera["messages"][0]["content"]
    assert pedidos == [("qr_gemelo", False)]
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado == {
        "ok": True,
        "enviada": "cuenta",
        "nota": "ya le llegó; NO repitas su contenido (ni datos de pago); si hace falta acompáñala con una línea corta",
    }
    assert _enviados(rutas) == ["Listo, ahí la tienes. Cuando transfieras mándame el comprobante 🙌"]
    assert not rutas["handoff"].called


async def test_sin_quick_replies_el_turno_es_el_de_siempre(respx_mock):
    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    await _turno(ctx, "hola")
    primera = ctx.llm.calls[0]
    assert "enviar_respuesta_rapida" not in _nombres(primera["tools"])
    assert "RESPUESTAS RÁPIDAS" not in primera["messages"][0]["content"]
    assert pedidos == []


async def test_sin_quick_replies_la_herramienta_no_se_ejecuta(respx_mock):
    """Un modelo que la llama igual (la vio en otro turno) no manda nada."""
    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="Te cuento.")]
    await _turno(ctx, "la cuenta?")
    assert pedidos == []
    assert "herramienta desconocida" in ctx.llm.calls[1]["messages"][-1]["content"]


async def test_ya_enviado_le_dice_que_esta_arriba(respx_mock):
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    _crm_que_manda(ctx, [CrmConflict("ya_enviado")])
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="La tienes arriba en el chat 👆")]
    await _turno(ctx, "me pasas la cuenta?")
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado["ok"] is False and resultado["error"] == "ya_enviado"
    assert "la tiene arriba en el chat" in resultado["detalle"]
    assert "reenviar=true" in resultado["detalle"]


async def test_canal_sin_adjuntos_sugiere_pasar_a_una_persona(respx_mock):
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    _crm_que_manda(ctx, [CrmConflict("canal_sin_adjuntos")])
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="Te paso con el equipo para eso.")]
    await _turno(ctx, "la cuenta?")
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado["error"] == "canal_sin_adjuntos"
    assert "NO digas que la mandaste" in resultado["detalle"]
    assert "handoff" in resultado["detalle"]


@pytest.mark.parametrize(
    "fallo",
    [CrmConflict(c) for c in CODIGOS_GEMELOS if c not in ("ya_enviado", "canal_sin_adjuntos")]
    + [CrmError("HTTP 502"), CrmError("timeout")],
    ids=lambda e: getattr(e, "code", None) or str(e),
)
async def test_cada_negativa_le_prohibe_decir_que_la_mando(respx_mock, fallo):
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    _crm_que_manda(ctx, [fallo])
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="Te cuento por aquí.")]
    await _turno(ctx, "la cuenta?")
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado["ok"] is False
    assert resultado["error"] == (fallo.code if isinstance(fallo, CrmConflict) else "no_enviada")
    assert "NO digas que la mandaste" in resultado["detalle"]
    assert "pasa a una persona" in resultado["detalle"]


async def test_reenviar_viaja_al_crm(respx_mock):
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("qr_gemelo", reenviar=True), LlmReply(content="Ahí la tienes otra vez.")]
    await _turno(ctx, "no me llegó, me la mandas otra vez?")
    assert pedidos == [("qr_gemelo", True)]


async def test_maximo_una_por_turno_y_sin_repetir(respx_mock):
    ctx = make_ctx()
    _con_respuestas(respx_mock, [CUENTA, HORARIO])
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        _llamada("qr_gemelo", "a"),
        _llamada("qr_gemelo", "b"),
        _llamada("qr_horario", "c"),
        LlmReply(content="Listo 🙌"),
    ]
    await _turno(ctx, "la cuenta y el horario")
    assert MAX_RESPUESTAS_POR_TURNO == 1
    assert pedidos == [("qr_gemelo", False)]
    herramientas = [json.loads(m["content"]) for m in ctx.llm.calls[-1]["messages"] if m.get("role") == "tool"]
    assert herramientas[0]["enviada"] == "cuenta"
    assert herramientas[1] == {"ok": True, "nota": "ya la mandaste en este turno; no la repitas"}
    assert herramientas[2]["error"] == "limite_de_respuestas"


async def test_un_id_inventado_no_llega_al_crm(respx_mock):
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("qr_inventado"), LlmReply(content="Te cuento.")]
    await _turno(ctx, "la cuenta?")
    assert pedidos == []
    assert "respuesta_desconocida" in ctx.llm.calls[1]["messages"][-1]["content"]


async def test_un_crm_sin_el_envio_no_finge(respx_mock):
    """El CRM raíz no tiene `enviar_respuesta_rapida`: la herramienta lo dice."""
    ctx = make_ctx()
    _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="Te cuento.")]
    await _turno(ctx, "la cuenta?")
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado["error"] == "sin_respuestas_rapidas"


# ------------------------------------------------------------ el candado

ENVIOS_AFIRMADOS = [
    "Te mandé los datos 🙌",
    "¡Claro! Ahí te van los datos de la cuenta para la transferencia.",
    "Te compartí la cuenta, cualquier duda me dices.",
    "Listo, ya te los mandé.",
    "Te acabo de enviar la CLABE.",
]
NO_ENVIOS = [
    "¿Te mando los datos de la cuenta?",
    "Los datos que te mandé están arriba 👆",
    "Te paso con el equipo para que te den la cuenta.",
    "Te paso a una persona para que te dé los datos.",
    "El pago es por transferencia o en efectivo.",
    "Te mandé los datos de tu cita por correo.",
]


@pytest.mark.parametrize("texto", ENVIOS_AFIRMADOS)
def test_afirma_respuesta_enviada(texto):
    assert afirma_respuesta_enviada(texto)


@pytest.mark.parametrize("texto", NO_ENVIOS)
def test_no_afirma_respuesta_enviada(texto):
    assert not afirma_respuesta_enviada(texto)


def test_los_dos_candados_no_se_pisan():
    # Si salió un documento, «te lo mandé» es él; si salió una respuesta
    # rápida, «te mandé las formas de pago» puede ser ella.
    assert not afirma_respuesta_enviada("Listo, ya te lo mandé.", generico=False)
    assert afirma_respuesta_enviada("Ya te mandé los datos de la cuenta.", generico=False)
    assert not afirma_documento_enviado("Te mandé las formas de pago.", solo_archivos=True)
    assert not afirma_documento_enviado("Ya te la mandé.", solo_archivos=True)
    assert afirma_documento_enviado("Te mandé el folleto.", solo_archivos=True)


async def test_dice_que_mando_los_datos_sin_mandarlos_y_se_corrige_mandandolos(respx_mock):
    ctx = make_ctx()
    rutas = _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        LlmReply(content="¡Claro! Ahí te van los datos de la cuenta 🙌"),
        _llamada("qr_gemelo"),
        LlmReply(content="Listo, cuando transfieras me mandas el comprobante 🙌"),
    ]
    await _turno(ctx, "quiero pagar por transferencia")
    assert pedidos == [("qr_gemelo", False)]
    correccion = [m["content"] for m in ctx.llm.calls[1]["messages"] if m.get("role") == "system"][-1]
    assert "no salió ninguna respuesta rápida" in correccion
    assert "enviar_respuesta_rapida AHORA" in correccion
    assert _enviados(rutas) == ["Listo, cuando transfieras me mandas el comprobante 🙌"]
    assert not rutas["handoff"].called


async def test_si_insiste_sin_mandarlos_pasa_a_una_persona(respx_mock):
    ctx = make_ctx()
    rutas = _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    pedidos = _crm_que_manda(ctx, [])
    ctx.llm.replies = [
        LlmReply(content="Te mandé los datos 🙌"),
        LlmReply(content="Ya te los mandé, revísalos."),
    ]
    await _turno(ctx, "la cuenta?")
    assert pedidos == []
    assert rutas["handoff"].called


async def test_si_salio_la_frase_no_dispara_el_candado(respx_mock):
    ctx = make_ctx()
    rutas = _con_respuestas(respx_mock, QUICK_REPLIES_GEMELO)
    _crm_que_manda(ctx, [])
    ctx.llm.replies = [_llamada("qr_gemelo"), LlmReply(content="Listo, te mandé los datos 🙌")]
    await _turno(ctx, "la cuenta?")
    assert len(ctx.llm.calls) == 2
    assert _enviados(rutas) == ["Listo, te mandé los datos 🙌"]


async def test_sin_quick_replies_la_frase_no_se_revisa(respx_mock):
    ctx = make_ctx()
    rutas = mock_crm_basics(respx_mock)
    ctx.llm.replies = [LlmReply(content="Te mandé los datos de la cuenta por correo.")]
    await _turno(ctx, "hola")
    assert len(ctx.llm.calls) == 1
    assert rutas["messages"].called


# ------------------------------------------------------------ el ensayo


async def test_el_ensayo_no_envia_y_anota_la_accion():
    crm = CrmDeEnsayo({"quickReplies": QUICK_REPLIES_GEMELO}, object(), [])  # type: ignore[arg-type]
    r = await crm.enviar_respuesta_rapida("cv_ensayo", "qr_gemelo")
    assert r["simulated"] is True and r["message"]["status"] == "sent"
    assert crm.eventos == [{"type": "quick_reply", "quickReplyId": "qr_gemelo", "name": "cuenta"}]


# ------------------------------------------------------------ el cliente HTTP (gemela)


def test_la_ruta_es_la_del_contrato():
    assert RUTA_RESPUESTA_RAPIDA == RUTA_GEMELA


@respx.mock
async def test_el_cliente_manda_el_cuerpo_gemelo():
    crm = BrainsCrmClient("http://crm.test", "synthetic", "org-a")
    crm.registrar_despacho(CUERPO_GEMELO["conversationId"], CUERPO_GEMELO["dispatchId"])
    ruta = respx.post(f"http://crm.test{RUTA_GEMELA}")
    ruta.mock(return_value=httpx.Response(201, json={"message": {"id": "msg_1", "status": "sent"}}))
    r = await crm.enviar_respuesta_rapida(
        CUERPO_GEMELO["conversationId"], CUERPO_GEMELO["quickReplyId"], reenviar=True
    )
    assert r["message"]["id"] == "msg_1"
    assert json.loads(ruta.calls.last.request.content) == CUERPO_GEMELO

    # Sin reenviar no viaja la llave; sin la capacidad tampoco dropIfSuperseded.
    await crm.enviar_respuesta_rapida(CUERPO_GEMELO["conversationId"], CUERPO_GEMELO["quickReplyId"])
    sin = json.loads(ruta.calls.last.request.content)
    assert sin == {k: v for k, v in CUERPO_GEMELO.items() if k != "reenviar"}

    # Con la capacidad `dispatch_superado`, pide callar si el turno quedó atrás.
    crm.supports_superado = True
    await crm.enviar_respuesta_rapida(CUERPO_GEMELO["conversationId"], CUERPO_GEMELO["quickReplyId"])
    assert json.loads(ruta.calls.last.request.content)["dropIfSuperseded"] is True


@respx.mock
@pytest.mark.parametrize("codigo", CODIGOS_GEMELOS)
async def test_el_cliente_traduce_cada_codigo_del_contrato(codigo):
    crm = BrainsCrmClient("http://crm.test", "synthetic", "org-a")
    crm.registrar_despacho("cv_gemelo", "dsp_gemelo")
    estado = ESTADO_DE_CODIGO[codigo]
    respx.post(f"http://crm.test{RUTA_GEMELA}").mock(
        return_value=httpx.Response(estado, json={"error": {"code": codigo, "message": "x"}})
    )
    if estado in (404, 409, 422):
        with pytest.raises(CrmConflict) as exc:
            await crm.enviar_respuesta_rapida("cv_gemelo", "qr_gemelo")
        assert exc.value.code == codigo
    else:
        # 403 `test_expired` y 502 `envio_fallido`: un fallo, no una negativa.
        with pytest.raises(CrmError) as exc:
            await crm.enviar_respuesta_rapida("cv_gemelo", "qr_gemelo")
        assert not isinstance(exc.value, CrmConflict)


def test_los_codigos_gemelos_cubren_el_contrato():
    assert sorted(CODIGOS_GEMELOS) == sorted(ESTADO_DE_CODIGO)
    assert len(CODIGOS_GEMELOS) == len(set(CODIGOS_GEMELOS)) == 12
