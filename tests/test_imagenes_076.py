"""vocero-crm 076 — enviar imágenes de los álbumes del negocio.

`GET /api/bot/profile` puede traer `"imagenes"` en `profile.tools` y el bloque
`imagenes: {maxPorEnvio, albumes}`. Con las dos cosas, Nea tiene la herramienta
`enviar_imagenes`, que llama `POST /api/bot/images`: el CRM envía, Nea acompaña
con texto. Sin cualquiera de las dos, Nea es la de hoy. Ningún fallo de la
herramienta tumba el turno.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.crm import CrmUnreachable, ImagenesError, TIEMPO_IMAGENES_S
from app.crm_brains import BrainsCrmClient
from app.llm import LlmReply, ToolCall
from app.main import create_app
from app.profile import BusinessProfile, ProfileProvider, profile_from_payload
from app.prompt import _lineas_imagenes
import app.tools as tools_mod
from app.tools import MINIMO_PARA_IMAGENES_S, ToolRuntime, con_enviar_imagenes, crm_envia_imagenes, tool_schemas
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, despachar, make_ctx, mock_crm_basics

ALBUMES = [
    {"id": "alb_a1", "nombre": "Antes y después", "cuando": "Cuando pregunten por resultados", "cantidad": 8},
    {"id": "alb_b2", "nombre": "El lugar", "cuando": None, "cantidad": 4},
]
PERFIL = {
    "profile": {"name": "Nea", "tools": ["ficha", "agendar", "imagenes", "escalar"]},
    "kb": "Atendemos de lunes a viernes.",
    "imagenes": {"maxPorEnvio": 3, "albumes": ALBUMES},
}
OK_200 = {
    "enviadas": [
        {"imagenId": "img_1", "messageId": "msg_1", "pie": "Resultado tras 2 semanas"},
        {"imagenId": "img_2", "messageId": "msg_2", "pie": None},
    ],
    "fallidas": 0,
    "restantes": 6,
    "motivo": None,
}
# El vocabulario de un sector que Nea no debe decir, escrito al revés para
# que este archivo tampoco lo diga.
VOCABULARIO_DE_SECTOR = tuple(p[::-1] for p in (
    "rotcod", "etneicap", "oirotlusnoc", "acinílc", "acinilc", "asirnos", "otneimatart",
))


def _perfil(**cambios: Any) -> dict[str, Any]:
    p = json.loads(json.dumps(PERFIL))
    for k, v in cambios.items():
        if v is None:
            p.pop(k, None)
        else:
            p[k] = v
    return p


# --- Perfil ---------------------------------------------------------------------


def test_el_perfil_trae_los_albumes_con_la_herramienta_encendida():
    perfil = profile_from_payload(PERFIL, "Nea")
    assert [a["id"] for a in perfil.albumes] == ["alb_a1", "alb_b2"]
    assert perfil.albumes[1]["cuando"] is None
    assert perfil.imagenes_max_por_envio == 3


@pytest.mark.parametrize(
    "payload",
    [
        _perfil(imagenes=None),  # un CRM sin la 076
        _perfil(profile={"name": "Nea", "tools": ["ficha", "agendar", "escalar"]}),  # apagada
        _perfil(profile={"name": "Nea"}),  # sin `tools`: es optativa, no viene
        _perfil(imagenes={"maxPorEnvio": 3, "albumes": []}),
        _perfil(imagenes={"maxPorEnvio": 3, "albumes": [{"id": "", "nombre": "x"}, {"id": "a"}, "x"]}),
        _perfil(imagenes="raro"),
    ],
)
def test_sin_herramienta_o_sin_albumes_no_hay_imagenes(payload):
    assert profile_from_payload(payload, "Nea").albumes == ()


def test_el_perfil_de_siempre_no_tiene_imagenes():
    assert BusinessProfile().albumes == ()


async def test_invalidar_hace_que_el_perfil_se_vuelva_a_pedir():
    class Crm:
        pedidas = 0

        async def get_profile(self):
            Crm.pedidas += 1
            return PERFIL

    provider = ProfileProvider(Crm())
    await provider.get()
    await provider.get()
    assert Crm.pedidas == 1
    provider.invalidar()
    await provider.get()
    assert Crm.pedidas == 2


# --- Cliente del CRM -------------------------------------------------------------


@pytest.fixture
async def crm():
    ctx = make_ctx()
    yield ctx.crm
    await ctx.crm.aclose()


def _ruta(respx_mock, **kw):
    return respx_mock.post(f"{CRM_URL}/api/bot/images").mock(**kw)


async def test_el_cliente_manda_el_cuerpo_del_contrato_con_una_espera_que_cabe_en_el_turno(crm, respx_mock):
    ruta = _ruta(respx_mock, return_value=httpx.Response(200, json=OK_200))
    r = await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 2)
    assert r == OK_200
    pedido = ruta.calls.last.request
    assert json.loads(pedido.content) == {"conversationId": CRM_CONV_ID, "albumId": "alb_a1", "cantidad": 2}
    # El worker del despacho corta el turno a los 240 s: la espera deja margen
    # para que el modelo escriba el texto final.
    assert TIEMPO_IMAGENES_S <= 150
    assert pedido.extensions["timeout"]["read"] == TIEMPO_IMAGENES_S


async def test_el_cliente_espera_lo_que_le_dicen(crm, respx_mock):
    ruta = _ruta(respx_mock, return_value=httpx.Response(200, json=OK_200))
    await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 1, timeout=42.0)
    assert ruta.calls.last.request.extensions["timeout"]["read"] == 42.0


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "unauthorized"),
        (429, "rate_limited"),
        (404, "not_found"),
        (404, "album_no_encontrado"),
        (409, "ai_paused"),
        (409, "herramienta_apagada"),
        (409, "album_vacio"),
        (409, "canal_sin_imagenes"),
        (409, "limite_imagenes"),
        (409, "window_closed"),
        (409, "message_limit"),
        (409, "sandbox_violation"),
        (409, "no_org"),
        (422, "invalid_body"),
        (502, "meta_error"),
        (502, "upload_failed"),
        (502, "not_connected"),
        (502, "reconnect_required"),
        (502, "meta_unavailable"),
    ],
)
async def test_cada_error_del_contrato_sube_con_su_codigo(crm, respx_mock, status, code):
    _ruta(respx_mock, return_value=httpx.Response(status, json={"error": {"code": code, "message": f"m {code}"}}))
    with pytest.raises(ImagenesError) as info:
        await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 1)
    assert (info.value.status, info.value.code, info.value.message) == (status, code, f"m {code}")


async def test_un_crm_sin_la_ruta_responde_404_vacio(crm, respx_mock):
    _ruta(respx_mock, return_value=httpx.Response(404))
    with pytest.raises(ImagenesError) as info:
        await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 1)
    assert info.value.code == "sin_imagenes"


async def test_un_5xx_sin_sobre_o_el_tiempo_agotado_son_caida(crm, respx_mock):
    _ruta(respx_mock, return_value=httpx.Response(500, text="boom"))
    with pytest.raises(CrmUnreachable):
        await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 1)
    _ruta(respx_mock, side_effect=httpx.ReadTimeout("lento"))
    with pytest.raises(CrmUnreachable):
        await crm.enviar_imagenes(CRM_CONV_ID, "alb_a1", 1)


def test_quien_sabe_enviar_imagenes():
    assert crm_envia_imagenes(make_ctx().crm) is True
    assert crm_envia_imagenes(BrainsCrmClient("https://crm.test", "synthetic", "org-a")) is False

    class Ensayo:
        def __getattr__(self, nombre):
            raise RuntimeError("un ensayo no escribe en el CRM")

    assert crm_envia_imagenes(Ensayo()) is False
    assert crm_envia_imagenes(object()) is False


# --- Herramienta -----------------------------------------------------------------


def test_sin_albumes_la_herramienta_no_existe():
    hoy = tool_schemas()
    assert con_enviar_imagenes(hoy, ()) is hoy
    assert "enviar_imagenes" not in {t["function"]["name"] for t in hoy}


def test_con_albumes_la_herramienta_lista_ids_y_cuando():
    tools = con_enviar_imagenes(tool_schemas(), ALBUMES, 3)
    t = next(t for t in tools if t["function"]["name"] == "enviar_imagenes")["function"]
    assert t["parameters"]["properties"]["album_id"]["enum"] == ["alb_a1", "alb_b2"]
    assert t["parameters"]["properties"]["cantidad"]["maximum"] == 3
    assert t["parameters"]["required"] == ["album_id"]
    assert "Cuando pregunten por resultados" in t["description"]
    assert not [p for p in VOCABULARIO_DE_SECTOR if p in t["description"].casefold()]


class _CrmDeImagenes:
    def __init__(self, *respuestas: Any) -> None:
        self.respuestas = list(respuestas)
        self.pedidas: list[tuple[str, int]] = []
        self.esperas: list[float | None] = []

    async def enviar_imagenes(
        self, conversation_id: str, album_id: str, cantidad: int, timeout: float | None = None
    ) -> Any:
        self.pedidas.append((album_id, cantidad))
        self.esperas.append(timeout)
        r = self.respuestas.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    async def aclose(self) -> None:  # pragma: no cover
        return None


class _Perfil:
    invalidado = 0

    def invalidar(self) -> None:
        self.invalidado += 1


async def _runtime(crm: Any):
    ctx = make_ctx()
    await ctx.crm.aclose()
    ctx.crm = crm  # type: ignore[assignment]
    ctx.profile = _Perfil()  # type: ignore[assignment]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    return ctx, ToolRuntime(ctx, conv, CRM_CONV_ID, albumes=ALBUMES, imagenes_max=3)


async def test_envia_y_le_dice_al_modelo_que_salio_con_sus_pies():
    crm = _CrmDeImagenes(OK_200)
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1", "cantidad": 2})
    assert crm.pedidas == [("alb_a1", 2)]
    assert r["ok"] is True and r["enviadas"] == 2
    assert r["pies"] == ["Resultado tras 2 semanas"]
    assert "sin describir lo que no ves" in r["instrucciones"]
    assert "Quedan 6 más" in r["instrucciones"]
    assert runtime.imagenes_enviadas == 2


async def test_la_cantidad_se_queda_entre_uno_y_el_maximo():
    crm = _CrmDeImagenes(OK_200, OK_200)
    ctx, runtime = await _runtime(crm)
    await runtime.execute("enviar_imagenes", {"album_id": "alb_a1", "cantidad": 9})
    await runtime.execute("enviar_imagenes", {"album_id": "alb_b2", "cantidad": "x"})
    assert crm.pedidas == [("alb_a1", 3), ("alb_b2", 1)]


async def test_un_album_que_no_esta_en_la_lista_no_se_pide():
    crm = _CrmDeImagenes()
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_inventado"})
    assert r["ok"] is False and r["error"] == "album_desconocido"
    assert [a["id"] for a in r["albumes"]] == ["alb_a1", "alb_b2"]
    assert crm.pedidas == []


async def test_sin_nuevas_dice_que_ya_las_tiene_arriba():
    crm = _CrmDeImagenes({"enviadas": [], "fallidas": 0, "restantes": 0, "motivo": "sin_nuevas"})
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is True and r["motivo"] == "sin_nuevas"
    assert "más arriba en el chat" in r["instrucciones"]
    otra = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert otra["ok"] is False and len(crm.pedidas) == 1


async def test_200_con_una_enviada_y_una_fallida_acompana_la_que_salio_y_no_insiste():
    crm = _CrmDeImagenes(
        {"enviadas": [{"imagenId": "img_1", "messageId": "m", "pie": "Uno"}], "fallidas": 1, "restantes": 3, "motivo": None}
    )
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1", "cantidad": 2})
    assert r["ok"] is True and r["enviadas"] == 1
    assert "no se pudo confirmar" in r["instrucciones"]
    assert "Quedan" not in r["instrucciones"]
    otra = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert otra["ok"] is False and len(crm.pedidas) == 1


async def test_200_sin_ninguna_enviada_y_con_fallidas_sigue_con_texto():
    crm = _CrmDeImagenes({"enviadas": [], "fallidas": 2, "restantes": 6, "motivo": None})
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1", "cantidad": 2})
    assert r["ok"] is False and "NO digas que las mandaste" in r["detalle"]
    assert runtime.imagenes_enviadas == 0


@pytest.mark.parametrize(
    "code,frase",
    [
        ("limite_imagenes", "ofrécele seguir con texto"),
        ("album_vacio", "no tienes fotos"),
        ("canal_sin_imagenes", "Por este canal no se pueden"),
        ("ai_paused", "no insistas"),
        ("meta_unavailable", "NO digas que llegó ni que no llegó"),
        ("upload_failed", "No salió ninguna imagen"),
        ("meta_error", "No salió ninguna imagen"),
        ("rate_limited", "No salió ninguna imagen"),
        ("window_closed", "No salió ninguna imagen"),
        ("not_found", "No salió ninguna imagen"),
        ("sin_imagenes", "No salió ninguna imagen"),
    ],
)
async def test_cada_error_termina_en_texto_y_no_se_reintenta_en_el_turno(code, frase):
    crm = _CrmDeImagenes(ImagenesError(409, code, "mensaje del CRM"), OK_200)
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and r["error"] == code
    assert frase in r["detalle"]
    assert "mensaje del CRM" in r["detalle"]
    otra = await runtime.execute("enviar_imagenes", {"album_id": "alb_b2"})
    assert otra["ok"] is False and len(crm.pedidas) == 1
    assert ctx.profile.invalidado == 0


@pytest.mark.parametrize("code", ["album_no_encontrado", "herramienta_apagada"])
async def test_album_o_herramienta_que_ya_no_existen_releen_el_perfil(code):
    crm = _CrmDeImagenes(ImagenesError(404 if code == "album_no_encontrado" else 409, code, "x"))
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and r["error"] == code
    assert ctx.profile.invalidado == 1


async def test_invalid_body_deja_corregir_una_vez():
    crm = _CrmDeImagenes(ImagenesError(422, "invalid_body", "cantidad"), ImagenesError(422, "invalid_body", "x"), OK_200)
    ctx, runtime = await _runtime(crm)
    primera = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert primera["error"] == "invalid_body" and "reintenta UNA vez" in primera["detalle"]
    segunda = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert segunda["ok"] is False and "No salió ninguna imagen" in segunda["detalle"]
    tercera = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert tercera["ok"] is False and len(crm.pedidas) == 2


@pytest.mark.parametrize(
    "falla",
    [CrmUnreachable("timeout"), httpx.ReadTimeout("lento"), RuntimeError("raro"), ValueError("json")],
)
async def test_tiempo_agotado_o_lo_inesperado_no_tumba_el_turno_ni_se_repite(falla):
    crm = _CrmDeImagenes(falla, OK_200)
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and "No sé si las imágenes salieron" in r["detalle"]
    otra = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert otra["ok"] is False and len(crm.pedidas) == 1


@pytest.mark.parametrize("respuesta", [None, [], {"fallidas": 0}, {"enviadas": "x"}])
async def test_una_respuesta_rara_se_trata_como_en_duda(respuesta):
    crm = _CrmDeImagenes(respuesta)
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and "No sé si las imágenes salieron" in r["detalle"]


@pytest.mark.parametrize(
    "respuesta",
    [ImagenesError(503, "meta_unavailable", "x"), CrmUnreachable("timeout"), {"fallidas": 0}],
)
async def test_en_duda_contesta_a_lo_que_pidio_sin_afirmar_nada(respuesta):
    crm = _CrmDeImagenes(respuesta)
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False
    assert "contesta a lo que pidió" in r["detalle"] and "te avise" in r["detalle"]
    assert "INTENTASTE" in r["detalle"]  # «intenté», nunca «te las mandé»
    assert "NO" in r["detalle"]  # sigue prohibido afirmar o negar


@pytest.mark.parametrize("code", ["limite_imagenes", "album_vacio", "upload_failed", "ai_paused"])
async def test_lo_que_seguro_no_salio_no_pide_que_avise(code):
    crm = _CrmDeImagenes(ImagenesError(409, code, "x"))
    ctx, runtime = await _runtime(crm)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert "te avise" not in r["detalle"]


async def test_no_mas_de_dos_envios_por_turno():
    crm = _CrmDeImagenes(OK_200, OK_200, OK_200)
    ctx, runtime = await _runtime(crm)
    await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    await runtime.execute("enviar_imagenes", {"album_id": "alb_b2"})
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["error"] == "limite_de_envios" and len(crm.pedidas) == 2


# --- La espera cabe en el turno ----------------------------------------------------


class _Reloj:
    def __init__(self) -> None:
        self.ahora = 1000.0

    def __call__(self) -> float:
        return self.ahora


@pytest.fixture
def reloj(monkeypatch):
    r = _Reloj()
    monkeypatch.setattr(tools_mod, "_reloj", r)
    return r


async def test_cada_envio_espera_solo_lo_que_le_queda_al_turno(reloj):
    crm = _CrmDeImagenes(OK_200, OK_200)
    ctx, runtime = await _runtime(crm)
    reloj.ahora += 10
    await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    reloj.ahora += 60
    await runtime.execute("enviar_imagenes", {"album_id": "alb_b2"})
    assert crm.esperas == [TIEMPO_IMAGENES_S - 10, TIEMPO_IMAGENES_S - 70]


async def test_sin_tiempo_para_el_segundo_envio_se_sigue_con_texto(reloj):
    crm = _CrmDeImagenes(OK_200, OK_200)
    ctx, runtime = await _runtime(crm)
    primero = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert primero["ok"] is True
    reloj.ahora += TIEMPO_IMAGENES_S - MINIMO_PARA_IMAGENES_S + 1
    segundo = await runtime.execute("enviar_imagenes", {"album_id": "alb_b2"})
    assert segundo["ok"] is False and "sigue con texto" in segundo["detalle"]
    assert "NO digas que las mandaste" in segundo["detalle"]
    assert len(crm.pedidas) == 1


async def test_un_turno_que_ya_gasto_su_tiempo_no_pide_imagenes(reloj):
    crm = _CrmDeImagenes(OK_200)
    ctx, runtime = await _runtime(crm)
    reloj.ahora += TIEMPO_IMAGENES_S
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and crm.pedidas == []


async def test_con_tiempo_de_sobra_el_envio_es_el_de_siempre(reloj):
    crm = _CrmDeImagenes(OK_200)
    ctx, runtime = await _runtime(crm)
    reloj.ahora += MINIMO_PARA_IMAGENES_S
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1", "cantidad": 2})
    assert r["ok"] is True and r["enviadas"] == 2 and crm.pedidas == [("alb_a1", 2)]


async def test_sin_albumes_la_herramienta_no_responde():
    crm = _CrmDeImagenes(OK_200)
    ctx = make_ctx()
    await ctx.crm.aclose()
    ctx.crm = crm  # type: ignore[assignment]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    runtime = ToolRuntime(ctx, conv, CRM_CONV_ID)
    r = await runtime.execute("enviar_imagenes", {"album_id": "alb_a1"})
    assert r["ok"] is False and crm.pedidas == []


# --- Prompt ----------------------------------------------------------------------


def test_el_prompt_habla_de_imagenes_solo_con_albumes():
    assert _lineas_imagenes(()) == []
    texto = " ".join(_lineas_imagenes(ALBUMES))
    assert "«Antes y después», «El lugar»" in texto and "enviar_imagenes" in texto
    assert not [p for p in VOCABULARIO_DE_SECTOR if p in texto.casefold()]


# --- Turno completo --------------------------------------------------------------


def _con_perfil(respx_mock, perfil: dict[str, Any] | None):
    rutas = mock_crm_basics(respx_mock)
    rutas["profile"] = respx_mock.get(f"{CRM_URL}/api/bot/profile").mock(
        return_value=httpx.Response(200, json=perfil) if perfil else httpx.Response(404)
    )
    return rutas


def _ctx_con_perfil():
    ctx = make_ctx()
    ctx.profile = ProfileProvider(ctx.crm)  # type: ignore[assignment]
    return ctx


async def _turno(ctx, texto):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text=texto)


def _nombres(tools):
    return {t["function"]["name"] for t in tools}


def _enviado(rutas) -> str:
    return json.loads(rutas["messages"].calls.last.request.content)["text"]


@pytest.mark.parametrize(
    "perfil",
    [
        _perfil(profile={"name": "Nea", "tools": ["ficha", "agendar", "escalar"]}, imagenes=None),
        _perfil(profile={"name": "Nea", "tools": ["ficha", "agendar", "escalar"]}),
        _perfil(imagenes=None),
        None,
    ],
)
async def test_turno_sin_imagenes_es_el_de_siempre(respx_mock, perfil):
    ctx = _ctx_con_perfil()
    _con_perfil(respx_mock, perfil)
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    await _turno(ctx, "¿tienes fotos?")
    primera = ctx.llm.calls[0]
    assert "enviar_imagenes" not in _nombres(primera["tools"])
    assert "IMÁGENES que puedes mandar" not in primera["messages"][0]["content"]


async def test_turno_tienes_fotos_pide_un_album_de_la_lista_y_acompana(respx_mock):
    ctx = _ctx_con_perfil()
    rutas = _con_perfil(respx_mock, PERFIL)
    imagenes = respx_mock.post(f"{CRM_URL}/api/bot/images").mock(return_value=httpx.Response(200, json=OK_200))
    ctx.llm.replies = [
        LlmReply(
            content=None,
            tool_calls=[ToolCall(id="i", name="enviar_imagenes", arguments={"album_id": "alb_a1", "cantidad": 2})],
        ),
        LlmReply(content="Te envío dos ejemplos. ¿Quieres ver más?"),
    ]
    await _turno(ctx, "¿tienes fotos de resultados?")
    primera = ctx.llm.calls[0]
    assert "enviar_imagenes" in _nombres(primera["tools"])
    assert "IMÁGENES que puedes mandar" in primera["messages"][0]["content"]
    assert json.loads(imagenes.calls.last.request.content) == {
        "conversationId": "cv_test1",
        "albumId": "alb_a1",
        "cantidad": 2,
    }
    assert 0 < imagenes.calls.last.request.extensions["timeout"]["read"] <= TIEMPO_IMAGENES_S
    assert _enviado(rutas) == "Te envío dos ejemplos. ¿Quieres ver más?"
    assert not rutas["handoff"].called


@pytest.mark.parametrize(
    "respuesta",
    [
        httpx.Response(200, json={"enviadas": [], "fallidas": 0, "restantes": 0, "motivo": "sin_nuevas"}),
        httpx.Response(409, json={"error": {"code": "limite_imagenes", "message": "Ya se enviaron 10"}}),
        httpx.Response(502, json={"error": {"code": "meta_unavailable", "message": "Meta no respondió a tiempo. Pudo haber salido: revisa la conversación antes de reenviar."}}),
        httpx.Response(502, json={"error": {"code": "upload_failed", "message": "No se pudo subir el adjunto a WhatsApp"}}),
        httpx.Response(200, json={"enviadas": [{"imagenId": "i", "messageId": "m", "pie": None}], "fallidas": 1, "restantes": 2, "motivo": None}),
        httpx.Response(409, json={"error": {"code": "ai_paused", "message": "La IA está en pausa"}}),
        httpx.Response(500, text="boom"),
    ],
)
async def test_turno_cualquier_respuesta_termina_en_un_mensaje_de_texto(respx_mock, respuesta):
    ctx = _ctx_con_perfil()
    rutas = _con_perfil(respx_mock, PERFIL)
    imagenes = respx_mock.post(f"{CRM_URL}/api/bot/images").mock(return_value=respuesta)
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="i", name="enviar_imagenes", arguments={"album_id": "alb_a1"})]),
        # El modelo insiste: la segunda no llega al CRM.
        LlmReply(content=None, tool_calls=[ToolCall(id="j", name="enviar_imagenes", arguments={"album_id": "alb_a1"})]),
        LlmReply(content="Por ahora sigo contándote por aquí: ¿qué te gustaría saber?"),
    ]
    await _turno(ctx, "¿tienes fotos?")
    assert imagenes.call_count == 1
    assert rutas["messages"].called
    assert _enviado(rutas) == "Por ahora sigo contándote por aquí: ¿qué te gustaría saber?"
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert "ok" in resultado


async def test_turno_la_espera_agotada_termina_en_texto_sin_traspaso_ni_otra_llamada(respx_mock):
    ctx = _ctx_con_perfil()
    rutas = _con_perfil(respx_mock, PERFIL)
    imagenes = respx_mock.post(f"{CRM_URL}/api/bot/images").mock(side_effect=httpx.ReadTimeout("lento"))
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="i", name="enviar_imagenes", arguments={"album_id": "alb_a1"})]),
        LlmReply(content=None, tool_calls=[ToolCall(id="j", name="enviar_imagenes", arguments={"album_id": "alb_b2"})]),
        LlmReply(content="Te cuento por aquí mientras tanto: ¿qué te gustaría saber?"),
    ]
    await _turno(ctx, "¿tienes fotos?")
    assert imagenes.call_count == 1
    assert imagenes.calls.last.request.extensions["timeout"]["read"] <= TIEMPO_IMAGENES_S
    resultado = json.loads(ctx.llm.calls[1]["messages"][-1]["content"])
    assert resultado["ok"] is False and "No sé si las imágenes salieron" in resultado["detalle"]
    assert "NO digas que las mandaste ni que no llegaron" in resultado["detalle"]
    assert _enviado(rutas) == "Te cuento por aquí mientras tanto: ¿qué te gustaría saber?"
    assert not rutas["handoff"].called
