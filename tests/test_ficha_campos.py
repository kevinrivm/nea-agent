"""vocerocrm-cloud 308 — Nea llena los campos de ficha que define cada negocio.

El contexto puede traer `fichaFields: [{key, label, hint}]` (hasta 12). Con
ellos, `update_ficha` suma una propiedad de texto por campo y el prompt los
lista; Nea los guarda con la llamada de siempre, con `key` como argumento.
Sin ellos (o con basura que se descarta) el catálogo de herramientas y el
prompt son EXACTAMENTE los de hoy: eso es lo que más pesa aquí, porque esta
Nea atiende a muchos negocios.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

import app.prompt as prompt_mod
from app.llm import LlmReply, ToolCall
from app.main import create_app
from app.profile import BusinessProfile
from app.prompt import _lineas_campos_de_ficha, build_system_prompt
from app.state import Conversation
from app.tools import (
    CLAVES_FIJAS_FICHA,
    MAX_CAMPOS_FICHA,
    TOOL_SCHEMAS,
    ToolRuntime,
    campos_ficha_del_contexto,
    con_campos_de_ficha,
    con_consultar_fuente,
    con_enviar_documento,
    con_enviar_respuesta_rapida,
    con_mover_etapa,
    documentos_del_contexto,
    etapas_siguientes,
    fuentes_del_contexto,
    respuestas_del_contexto,
    solo_encendidas,
    tool_schemas,
)
from tests.conftest import CRM_CONV_ID, crm_context, despachar, make_ctx, mock_crm_basics

# Campos neutros: este repo es público y atiende a muchos negocios.
PRESUPUESTO = {"key": "presupuesto", "label": "Presupuesto", "hint": "Cuánto piensa gastar, en una línea"}
COMO_NOS_CONOCIO = {"key": "como_nos_conocio", "label": "Cómo nos conoció", "hint": ""}
CAMPOS = [PRESUPUESTO, COMO_NOS_CONOCIO]

# El catálogo global como está al importar, antes de que corra cualquier
# prueba: si algo lo muta, las comparaciones contra el catálogo «de hoy»
# armado después se compararían contra sí mismas y pasarían igual.
TOOL_SCHEMAS_AL_IMPORTAR = copy.deepcopy(TOOL_SCHEMAS)

AHORA = datetime(2026, 12, 16, 15, 30, tzinfo=timezone.utc)
TZ = ZoneInfo("America/Mexico_City")

# Valores de `fichaFields` que tienen que dar lo mismo que no tener la clave.
DEGENERADOS = [
    [],
    None,
    "x",
    {},
    42,
    [None, 1, "presupuesto", ["key"], {"label": "sin key"}],
    [{"key": ""}, {"key": "Presupuesto"}, {"key": "con espacio"}, {"key": "guion-medio"}, {"key": "salto\n"}],
    [{"key": k, "label": "X", "hint": "Y"} for k in sorted(CLAVES_FIJAS_FICHA)],
    [{"key": "a" * 61}],
]


def _contexto_rico() -> dict:
    """Un contexto con todo lo que hoy cambia el turno (fuentes, etapas…)."""
    c = crm_context(ad_headline="Promo", ad_body="Precios especiales")
    c["contact"]["ficha"] = {"geo": "Centro"}
    c["lead"]["nextStages"] = [{"name": "Interesado"}]
    c["sources"] = [{"id": "src_1", "name": "Catálogo", "whenToUse": "precios", "ifNotFound": "say"}]
    c["documents"] = [{"id": "doc_1", "name": "Folleto", "whenToUse": "info"}]
    c["quickReplies"] = [{"id": "qr_1", "name": "horario", "whenToUse": "horario", "hasImage": False}]
    c["booking"] = {"timezone": "America/Bogota", "next": None}
    return c


def _sin_clave(c: dict | None) -> dict | None:
    if c is None:
        return None
    c = copy.deepcopy(c)
    c.pop("fichaFields", None)
    return c


def _con(c: dict, valor) -> dict:
    c = copy.deepcopy(c)
    c["fichaFields"] = valor
    return c


def _prompt(context, profile: BusinessProfile | None = None, **kw) -> str:
    return build_system_prompt(
        profile=profile or BusinessProfile(),
        context=context,
        conv=Conversation(id=1, wa_identity="525550001111"),
        now=AHORA,
        tz=TZ,
        **kw,
    )


def _ficha_de(schemas):
    return next(t for t in schemas if t["function"]["name"] == "update_ficha")


def _catalogo_de_hoy(ctx, context, profile) -> list[dict]:
    """La cadena del catálogo tal como la arma `_tool_loop` en `main` (7aa1ffb)."""
    return con_enviar_respuesta_rapida(
        con_enviar_documento(
            con_consultar_fuente(
                solo_encendidas(
                    con_mover_etapa(
                        tool_schemas(
                            ctx.agenda_enabled,
                            bool(getattr(ctx.crm, "supports_agenda_v2", False)),
                            bool(getattr(ctx.crm, "supports_coordination", False)),
                        ),
                        etapas_siguientes(context),
                    ),
                    profile,
                ),
                fuentes_del_contexto(context),
            ),
            documentos_del_contexto(context),
        ),
        respuestas_del_contexto(context),
    )


# ------------------------------------------------------------ leer los campos


def test_lee_los_campos_validos_en_orden():
    assert campos_ficha_del_contexto({"fichaFields": CAMPOS}) == CAMPOS


def test_las_claves_fijas_son_las_de_hoy():
    assert CLAVES_FIJAS_FICHA == {
        "rubro", "rol", "tamano_aprox", "sistemas", "dolor_principal", "geo",
        "calificado", "resultado", "notas", "cierre_sin_rumbo",
    }


@pytest.mark.parametrize("valor", DEGENERADOS, ids=repr)
def test_lo_invalido_equivale_a_no_tener_campos(valor):
    assert campos_ficha_del_contexto({"fichaFields": valor}) == []


@pytest.mark.parametrize("contexto", [None, {}, [], "texto", 7, {"fichaFields": None}], ids=repr)
def test_un_contexto_raro_no_lanza(contexto):
    assert campos_ficha_del_contexto(contexto) == []


def test_descarta_lo_invalido_y_conserva_lo_valido():
    crudos = [
        "no soy objeto",
        {"key": "calificado", "label": "Pisaría la conversión"},
        {"key": "cierre_sin_rumbo"},
        {"key": "Mayusculas"},
        {"key": "con-guion"},
        {"key": "ñandu"},
        {"key": "presupuesto\n"},
        {"key": 5},
        {"label": "sin clave"},
        PRESUPUESTO,
        {"key": "presupuesto", "label": "Repetida", "hint": "gana la primera"},
        {"key": "a" * 60, "label": "Justo en el tope"},
        COMO_NOS_CONOCIO,
    ]
    assert campos_ficha_del_contexto({"fichaFields": crudos}) == [
        PRESUPUESTO,
        {"key": "a" * 60, "label": "Justo en el tope", "hint": ""},
        COMO_NOS_CONOCIO,
    ]


def test_mas_de_doce_se_quedan_los_primeros_doce_validos():
    crudos = [{"key": "rubro"}] + [{"key": f"campo_{i}", "label": f"Campo {i}"} for i in range(15)]
    campos = campos_ficha_del_contexto({"fichaFields": crudos})
    assert MAX_CAMPOS_FICHA == 12
    assert [c["key"] for c in campos] == [f"campo_{i}" for i in range(12)]


def test_etiqueta_y_pista_en_una_linea_y_acotadas():
    [campo] = campos_ficha_del_contexto(
        {"fichaFields": [{"key": "presupuesto", "label": "  Pre\nsu\tpuesto ", "hint": "x" * 300}]}
    )
    assert campo["label"] == "Pre su puesto"
    assert len(campo["hint"]) == 201 and campo["hint"].endswith("…")
    # Sin etiqueta (o no texto), la clave; sin pista, vacía.
    assert campos_ficha_del_contexto({"fichaFields": [{"key": "presupuesto", "label": 3, "hint": None}]}) == [
        {"key": "presupuesto", "label": "presupuesto", "hint": ""}
    ]


# ------------------------------------------------------------ sin campos: lo de hoy


@pytest.mark.parametrize(
    "schemas",
    [
        tool_schemas(True),
        tool_schemas(False),
        tool_schemas(True, agenda_v2=True, coordination=True),
        [],
    ],
    ids=["agenda", "sin_agenda", "agenda_v2", "vacio"],
)
def test_sin_campos_el_catalogo_es_el_mismo_objeto(schemas):
    foto = copy.deepcopy(schemas)
    assert con_campos_de_ficha(schemas, []) is schemas
    assert schemas == foto


@pytest.mark.parametrize("valor", DEGENERADOS, ids=repr)
@pytest.mark.parametrize("base", ["base", "rico"])
@pytest.mark.parametrize(
    "profile",
    [BusinessProfile(), BusinessProfile(cloud=True), BusinessProfile(tools=frozenset({"etapa"}))],
    ids=["minimo", "cloud", "ficha_apagada"],
)
def test_sin_campos_validos_el_prompt_es_identico(valor, base, profile):
    contexto = crm_context() if base == "base" else _contexto_rico()
    hoy = _prompt(_sin_clave(contexto), profile)
    assert _prompt(_con(contexto, valor), profile) == hoy
    assert "CAMPOS DE LA FICHA" not in hoy


def test_sin_contexto_el_prompt_no_cambia():
    assert "CAMPOS DE LA FICHA" not in _prompt(None)
    assert _lineas_campos_de_ficha(None, BusinessProfile()) == []


# ------------------------------------------------------------ con campos


def test_update_ficha_suma_una_propiedad_de_texto_por_campo():
    hoy = tool_schemas(True)
    foto_global = copy.deepcopy(TOOL_SCHEMAS)
    con = con_campos_de_ficha(hoy, campos_ficha_del_contexto({"fichaFields": CAMPOS}))

    # Mismas herramientas, en el mismo orden; solo cambia update_ficha.
    assert [t["function"]["name"] for t in con] == [t["function"]["name"] for t in hoy]
    for antes, despues in zip(hoy, con):
        if antes["function"]["name"] != "update_ficha":
            assert despues is antes
    props = _ficha_de(con)["function"]["parameters"]["properties"]
    assert props["presupuesto"] == {"type": "string", "description": "Presupuesto: Cuánto piensa gastar, en una línea"}
    assert props["como_nos_conocio"] == {"type": "string", "description": "Cómo nos conoció"}
    # Las fijas siguen ahí tal cual, y nada es obligatorio.
    for clave, esquema in _ficha_de(hoy)["function"]["parameters"]["properties"].items():
        assert props[clave] == esquema
    assert "required" not in _ficha_de(con)["function"]["parameters"]
    assert _ficha_de(con)["function"]["description"] == _ficha_de(hoy)["function"]["description"]
    # El catálogo global, que comparten todos los negocios, no se tocó.
    assert TOOL_SCHEMAS == foto_global == TOOL_SCHEMAS_AL_IMPORTAR
    assert "presupuesto" not in _ficha_de(TOOL_SCHEMAS)["function"]["parameters"]["properties"]


def test_con_update_ficha_apagada_no_hay_donde_ponerlos():
    sin_ficha = solo_encendidas(tool_schemas(True), BusinessProfile(tools=frozenset({"agendar"})))
    assert con_campos_de_ficha(sin_ficha, CAMPOS) == sin_ficha


def test_el_prompt_lista_los_campos_y_pide_guardarlos():
    contexto = _con(crm_context(), CAMPOS)
    [linea] = _lineas_campos_de_ficha(contexto, BusinessProfile())
    assert linea.startswith("- CAMPOS DE LA FICHA que definió este negocio: ")
    assert "presupuesto («Presupuesto»: Cuánto piensa gastar, en una línea)" in linea
    assert "como_nos_conocio («Cómo nos conoció»)" in linea
    assert "guárdalo con update_ficha en ese mismo turno" in linea
    assert "sus palabras resumidas en una línea" in linea
    assert "NO hagas preguntas solo para llenarlos" in linea
    assert "lo deciden las instrucciones del negocio" in linea

    prompt = _prompt(contexto)
    assert linea in prompt
    # Es UNA línea más: el resto del prompt es el de hoy.
    assert prompt.replace(linea + "\n", "", 1) == _prompt(crm_context())


def test_el_prompt_no_los_lista_con_update_ficha_apagada():
    apagada = BusinessProfile(tools=frozenset({"agendar", "etapa"}))
    assert _lineas_campos_de_ficha(_con(crm_context(), CAMPOS), apagada) == []
    assert _prompt(_con(crm_context(), CAMPOS), apagada) == _prompt(crm_context(), apagada)


# ------------------------------------------------------------ el turno


class _Perfil:
    def __init__(self, prof: BusinessProfile) -> None:
        self._prof = prof

    async def get(self) -> BusinessProfile:
        return self._prof


@pytest.fixture
def reloj_fijo(monkeypatch):
    """El turno arma el prompt con `datetime.now`: se congela para comparar exacto."""

    class Fijo(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return AHORA if tz else AHORA.replace(tzinfo=None)

    monkeypatch.setattr(prompt_mod, "datetime", Fijo)


async def _turno(respx_mock, contexto, *, profile=None, texto="hola", replies=None):
    ctx = make_ctx()
    if profile is not None:
        ctx.profile = _Perfil(profile)  # type: ignore[assignment]
    rutas = mock_crm_basics(respx_mock)
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    if replies is not None:
        ctx.llm.replies = list(replies)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text=texto)
    return ctx, rutas


@pytest.mark.parametrize("base", ["base", "rico"])
@pytest.mark.parametrize(
    "profile",
    [None, BusinessProfile(cloud=True), BusinessProfile(tools=frozenset({"agendar", "salida"}))],
    ids=["minimo", "cloud", "ficha_apagada"],
)
async def test_sin_fichafields_el_turno_es_el_de_hoy(respx_mock, reloj_fijo, base, profile):
    contexto = crm_context() if base == "base" else _contexto_rico()
    ctx, _ = await _turno(respx_mock, contexto, profile=profile)
    primera = ctx.llm.calls[0]
    perfil = profile or BusinessProfile()
    assert primera["tools"] == _catalogo_de_hoy(ctx, contexto, perfil)
    nombres = [t["function"]["name"] for t in primera["tools"]]
    if perfil.permite("ficha"):
        assert _ficha_de(primera["tools"]) == _ficha_de(TOOL_SCHEMAS_AL_IMPORTAR)
    else:
        assert "update_ficha" not in nombres
    assert "CAMPOS DE LA FICHA" not in primera["messages"][0]["content"]

    # Con la clave vacía o con basura, el mismo prompt y el mismo catálogo.
    for valor in ([], None, [{"key": "calificado"}, {"key": "Mal"}]):
        respx_mock.reset()
        otro, _ = await _turno(respx_mock, _con(contexto, valor), profile=profile)
        assert otro.llm.calls[0]["tools"] == primera["tools"]
        assert otro.llm.calls[0]["messages"][0]["content"] == primera["messages"][0]["content"]


async def test_con_campos_el_turno_los_ofrece_y_los_lista(respx_mock):
    ctx, _ = await _turno(respx_mock, _con(crm_context(), CAMPOS))
    primera = ctx.llm.calls[0]
    props = _ficha_de(primera["tools"])["function"]["parameters"]["properties"]
    assert props["presupuesto"]["type"] == "string"
    assert props["como_nos_conocio"]["type"] == "string"
    assert "CAMPOS DE LA FICHA que definió este negocio" in primera["messages"][0]["content"]


async def test_un_campo_del_negocio_llega_al_crm_con_su_clave(respx_mock):
    ctx, rutas = await _turno(
        respx_mock,
        _con(crm_context(), CAMPOS),
        texto="quiero algo sencillo, tengo como 5 mil pesos",
        replies=[
            LlmReply(
                content=None,
                tool_calls=[ToolCall(id="f1", name="update_ficha", arguments={"presupuesto": "unos 5 mil pesos"})],
            ),
            LlmReply(content="¡Va! Con eso te puedo orientar. ¿Para cuándo lo necesitas?"),
        ],
    )
    assert rutas["ficha"].call_count == 1
    cuerpo = json.loads(rutas["ficha"].calls.last.request.content)
    assert cuerpo == {"conversationId": CRM_CONV_ID, "ficha": {"presupuesto": "unos 5 mil pesos"}}
    assert json.loads(ctx.llm.calls[1]["messages"][-1]["content"]) == {"ok": True}


async def test_los_campos_de_un_negocio_no_se_quedan_para_el_siguiente(respx_mock, reloj_fijo):
    hoy, _ = await _turno(respx_mock, crm_context())
    # Copia ya: el turno entrega el catálogo global por referencia.
    catalogo_hoy = copy.deepcopy(hoy.llm.calls[0]["tools"])
    respx_mock.reset()
    con, _ = await _turno(respx_mock, _con(crm_context(), CAMPOS))
    respx_mock.reset()
    despues, _ = await _turno(respx_mock, crm_context())

    assert "presupuesto" in _ficha_de(con.llm.calls[0]["tools"])["function"]["parameters"]["properties"]
    assert despues.llm.calls[0]["tools"] == catalogo_hoy == TOOL_SCHEMAS_AL_IMPORTAR
    assert despues.llm.calls[0]["messages"][0]["content"] == hoy.llm.calls[0]["messages"][0]["content"]
    assert TOOL_SCHEMAS == TOOL_SCHEMAS_AL_IMPORTAR


async def test_el_runtime_lleva_los_campos_del_contexto():
    ctx = make_ctx()
    conv = Conversation(id=1, wa_identity="525550001111")
    assert ToolRuntime(ctx, conv, CRM_CONV_ID).campos_ficha == []
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, campos_ficha=campos_ficha_del_contexto({"fichaFields": CAMPOS}))
    assert rt.campos_ficha == CAMPOS
