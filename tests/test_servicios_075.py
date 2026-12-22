"""vocero-crm 075 — quién atiende, qué se agenda y dónde.

El CRM puede mandar `booking.servicios` y `booking.agendaHabitual` en el
contexto, aceptar `servicioId`, `agendaId` y `cualquierProfesional` al pedir
horarios, poner `agenda` y `lugar` en cada hora, explicar una lista vacía con
`query.motivoVacio` y devolver `agenda`, `servicio` y `lugar` al reservar.
Todo es opcional: contra un CRM que no manda nada de eso, Nea es la de hoy.
"""
from __future__ import annotations

import httpx
import pytest

from tests.conftest import CRM_CONV_ID, CRM_URL, make_ctx


# --- 1. Cliente del CRM ------------------------------------------------------


@pytest.fixture
async def crm():
    ctx = make_ctx()
    yield ctx.crm
    await ctx.crm.aclose()


def _ruta(respx_mock):
    return respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(
        return_value=httpx.Response(200, json={"slots": [], "query": None})
    )


async def test_sin_parametros_nuevos_la_peticion_es_la_de_hoy(crm, respx_mock):
    ruta = _ruta(respx_mock)
    await crm.consultar_huecos(CRM_CONV_ID, limit=12, per_day=3, days=5)
    params = dict(ruta.calls.last.request.url.params)
    assert params == {"conversationId": CRM_CONV_ID, "limit": "12", "perDay": "3", "days": "5"}


async def test_viajan_agenda_servicio_y_cualquier_profesional(crm, respx_mock):
    ruta = _ruta(respx_mock)
    await crm.consultar_huecos(
        CRM_CONV_ID, agenda_id="prof_a1", servicio_id="srv_v1", cualquier_profesional=True
    )
    params = ruta.calls.last.request.url.params
    assert params["agendaId"] == "prof_a1"
    assert params["servicioId"] == "srv_v1"
    assert params["cualquierProfesional"] == "true"


async def test_un_parametro_en_none_o_falso_no_viaja(crm, respx_mock):
    ruta = _ruta(respx_mock)
    await crm.consultar_huecos(
        CRM_CONV_ID, agenda_id=None, servicio_id=None, cualquier_profesional=False
    )
    params = ruta.calls.last.request.url.params
    assert "agendaId" not in params
    assert "servicioId" not in params
    assert "cualquierProfesional" not in params


async def test_el_cliente_cloud_acepta_los_parametros_nuevos_sin_mandarlos(respx_mock):
    """Vocero Cloud no conoce la 075: aceptar los parámetros evita que el turno
    reviente si alguna vez llegan, y no se le mandan a un CRM que no los pidió."""
    from app.crm_brains import BrainsCrmClient

    client = BrainsCrmClient("https://crm.test", "synthetic", "org-a")
    ruta = respx_mock.get("https://crm.test/api/brains/agenda/slots").mock(
        return_value=httpx.Response(200, json={"slots": [], "query": None})
    )
    await client.consultar_huecos("cv_1", servicio_id="srv_v1", cualquier_profesional=True)
    params = ruta.calls.last.request.url.params
    assert "servicioId" not in params and "cualquierProfesional" not in params
    await client.aclose()


# --- 2. Herramienta de consultar horarios --------------------------------------

from datetime import datetime, timezone  # noqa: E402
from typing import Any  # noqa: E402

from app.tools import (  # noqa: E402
    ToolRuntime,
    _label_of,
    _slots_from_payload,
    con_servicios,
    profesionales_del_contexto,
    servicios_del_contexto,
    tool_schemas,
)
from tests.conftest import IDENTITY  # noqa: E402

AGENDAS = [
    {"id": "prof_a1", "name": "Ana Ruiz", "description": "Servicio A, Servicio B · Norte"},
    {"id": "prof_b2", "name": "Beto Gómez", "description": "Servicio A · Norte, Sur"},
]
SERVICIOS = [
    {"id": "srv_v1", "name": "Primera visita", "description": "Cuando no está claro qué necesita.", "durationMinutes": 30, "bookable": True, "default": True},
    {"id": "srv_l2", "name": "Sesión larga", "description": None, "durationMinutes": 90, "bookable": True, "default": False},
    {"id": "srv_e3", "name": "Procedimiento especial", "description": None, "durationMinutes": 120, "bookable": False, "default": False},
]
CONTEXTO_075 = {
    "booking": {
        "timezone": "America/Bogota",
        "agendas": AGENDAS,
        "servicios": SERVICIOS,
        "agendaHabitual": {"id": "prof_a1", "name": "Ana Ruiz"},
        "next": None,
    }
}
NORTE = {"name": "Norte", "address": "Calle 1 # 2-3", "mapsUrl": "https://maps.example/norte"}
SUR = {"name": "Sur", "address": None, "mapsUrl": None}


def _hora(start: str, quien: dict[str, str] | None = None, lugar: dict | None = None, time: str = "10:00") -> dict[str, Any]:
    slot: dict[str, Any] = {
        "startUtc": start,
        "endUtc": start.replace("15:00", "15:30"),
        "label": f"mar 12 ene, {time}",
        "dayIso": "2027-01-12",
        "dayLabel": "martes, 12 de enero",
        "time": time,
    }
    if quien is not None:
        slot["agenda"] = quien
    if lugar is not None:
        slot["lugar"] = lugar
    return slot


ANA = {"id": "prof_a1", "name": "Ana Ruiz"}
BETO = {"id": "prof_b2", "name": "Beto Gómez"}


def test_servicios_del_contexto():
    servicios = servicios_del_contexto(CONTEXTO_075)
    assert [s["id"] for s in servicios] == ["srv_v1", "srv_l2", "srv_e3"]
    assert servicios[0]["default"] is True and servicios[2]["bookable"] is False
    assert servicios_del_contexto({"booking": {"timezone": "UTC"}}) == []
    assert servicios_del_contexto(None) == []
    # Lo que no tiene id o nombre no se le enseña al modelo.
    raro = {"booking": {"servicios": [{"id": "", "name": "x"}, {"id": "s", "name": " "}, "x"]}}
    assert servicios_del_contexto(raro) == []


def test_sin_servicios_la_herramienta_es_la_de_hoy():
    hoy = tool_schemas()
    assert con_servicios(hoy, []) is hoy
    props = next(t for t in hoy if t["function"]["name"] == "propose_slots")["function"]["parameters"]["properties"]
    assert "servicio_id" not in props and "cualquier_profesional" not in props


def test_con_servicios_la_herramienta_los_describe_sin_tocar_la_original():
    hoy = tool_schemas()
    con = con_servicios(hoy, servicios_del_contexto(CONTEXTO_075))
    props = next(t for t in con if t["function"]["name"] == "propose_slots")["function"]["parameters"]["properties"]
    assert props["servicio_id"]["enum"] == ["srv_v1", "srv_l2", "srv_e3"]
    assert props["cualquier_profesional"]["type"] == "boolean"
    original = next(t for t in tool_schemas() if t["function"]["name"] == "propose_slots")
    assert "servicio_id" not in original["function"]["parameters"]["properties"]


def test_la_etiqueta_dice_el_lugar_solo_si_las_horas_no_son_del_mismo():
    mismo = [
        _hora("2027-01-12T15:00:00.000Z", ANA, NORTE),
        _hora("2027-01-12T16:00:00.000Z", BETO, NORTE, "11:00"),
    ]
    labels = [s.label for s in _slots_from_payload(1, mismo)]
    assert labels == ["martes, 12 de enero, 10:00 con Ana Ruiz", "martes, 12 de enero, 11:00 con Beto Gómez"]
    distintos = [
        _hora("2027-01-12T15:00:00.000Z", ANA, NORTE),
        _hora("2027-01-12T16:00:00.000Z", BETO, SUR, "11:00"),
    ]
    labels = [s.label for s in _slots_from_payload(1, distintos)]
    assert labels == [
        "martes, 12 de enero, 10:00 con Ana Ruiz en Norte",
        "martes, 12 de enero, 11:00 con Beto Gómez en Sur",
    ]


def test_sin_agenda_ni_lugar_la_etiqueta_es_la_de_hoy():
    start = datetime(2027, 1, 12, 15, 0, tzinfo=timezone.utc)
    assert _label_of(_hora("2027-01-12T15:00:00.000Z"), start) == "martes, 12 de enero, 10:00"
    corta = {"startUtc": "2027-01-12T15:00:00.000Z", "label": "mar 12 ene, 10:00"}
    assert _label_of(corta, start) == "mar 12 ene, 10:00"


def test_las_alternativas_de_un_409_dicen_con_quien_y_donde():
    """Los `slots` de un `409` traen solo la etiqueta corta, más `agenda` y `lugar`."""
    alternativas = [
        {"startUtc": "2027-01-12T15:00:00.000Z", "label": "mar 12 ene, 10:00", "agenda": ANA, "lugar": NORTE},
        {"startUtc": "2027-01-12T16:00:00.000Z", "label": "mar 12 ene, 11:00", "agenda": BETO, "lugar": SUR},
    ]
    labels = [s.label for s in _slots_from_payload(1, alternativas)]
    assert labels == ["mar 12 ene, 10:00 con Ana Ruiz en Norte", "mar 12 ene, 11:00 con Beto Gómez en Sur"]
    # Vocero Cloud ya pone «con …» en su etiqueta: no se repite.
    cloud = [{"startUtc": "2027-01-12T15:00:00.000Z", "label": "mar 12 ene, 10:00 con Ana Ruiz", "agenda": ANA}]
    assert _slots_from_payload(1, cloud)[0].label == "mar 12 ene, 10:00 con Ana Ruiz"


class _CrmDeHuecos:
    """Contesta `consultar_huecos` con lo que se le cargue y anota lo que pidieron."""

    def __init__(self, slots: list[dict[str, Any]] | None = None, query: dict[str, Any] | None = None) -> None:
        self.llamadas: list[dict[str, Any]] = []
        self.slots = slots if slots is not None else [_hora("2027-01-12T15:00:00.000Z", ANA, NORTE)]
        self.query = query

    async def consultar_huecos(self, conversation_id: str, **kw: Any) -> dict[str, Any]:
        self.llamadas.append(kw)
        return {"slots": list(self.slots), "query": self.query}

    async def aclose(self) -> None:  # pragma: no cover
        return None


async def _runtime(crm: Any, contexto: dict[str, Any] | None = CONTEXTO_075):
    ctx = make_ctx()
    await ctx.crm.aclose()
    ctx.crm = crm  # type: ignore[assignment]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    runtime = ToolRuntime(
        ctx,
        conv,
        CRM_CONV_ID,
        profesionales=profesionales_del_contexto(contexto),
        servicios=servicios_del_contexto(contexto),
    )
    return ctx, conv, runtime


async def test_quiero_una_cita_pide_los_horarios_sin_ids_y_dice_con_quien():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {})
    assert result["ok"] is True
    llamada = crm.llamadas[-1]
    assert "servicio_id" not in llamada and "agenda_id" not in llamada and "cualquier_profesional" not in llamada
    assert result["slots"][0]["label"].endswith("con Ana Ruiz")
    assert runtime.servicio_del_equipo is None


async def test_pide_el_servicio_y_a_quien_atiende_por_sus_ids():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    await runtime.execute("propose_slots", {"servicio_id": "srv_l2", "profesional": "Beto"})
    assert crm.llamadas[-1]["servicio_id"] == "srv_l2"
    assert crm.llamadas[-1]["agenda_id"] == "prof_b2"


async def test_el_servicio_tambien_se_reconoce_por_su_nombre():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    await runtime.execute("propose_slots", {"servicio_id": "sesion larga"})
    assert crm.llamadas[-1]["servicio_id"] == "srv_l2"


async def test_cualquier_profesional_viaja_solo_si_lo_pidio():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    await runtime.execute("propose_slots", {"cualquier_profesional": True})
    assert crm.llamadas[-1]["cualquier_profesional"] is True
    await runtime.execute("propose_slots", {"cualquier_profesional": False})
    assert "cualquier_profesional" not in crm.llamadas[-1]


async def test_un_servicio_que_no_esta_en_la_lista_no_se_consulta():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {"servicio_id": "srv_inventado"})
    assert result["ok"] is False and result["error"] == "servicio_desconocido"
    assert {s["id"] for s in result["servicios"]} == {"srv_v1", "srv_l2", "srv_e3"}
    assert crm.llamadas == []


async def test_un_servicio_que_agenda_el_equipo_traspasa_sin_consultar():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {"servicio_id": "srv_e3"})
    assert result["ok"] is False and result["error"] == "servicio_solo_personal"
    assert "handoff" in result["detalle"]
    assert "slots" not in result
    assert crm.llamadas == []
    assert runtime.servicio_del_equipo == "modelo"
    assert runtime.proposed is False


async def test_sin_servicios_en_el_contexto_los_argumentos_nuevos_no_viajan():
    """Contra un CRM sin la 075 el modelo no tiene esos parámetros; si los
    inventa, se ignoran y la consulta es la de hoy."""
    crm = _CrmDeHuecos(slots=[_hora("2027-01-12T15:00:00.000Z")])
    ctx, conv, runtime = await _runtime(crm, contexto={"booking": {"timezone": "UTC"}})
    result = await runtime.execute(
        "propose_slots", {"servicio_id": "srv_v1", "cualquier_profesional": True}
    )
    assert result["ok"] is True
    assert crm.llamadas[-1] == {"date": None, "limit": 12, "per_day": 3, "days": 5}
    assert result["slots"][0]["label"] == "martes, 12 de enero, 10:00"


@pytest.mark.parametrize("fecha", [None, "2027-01-12"])
async def test_motivo_vacio_servicio_solo_personal_es_traspaso(fecha):
    query = {"date": fecha, "status": "full" if fecha else None, "motivoVacio": "servicio_solo_personal"}
    crm = _CrmDeHuecos(slots=[], query=query)
    ctx, conv, runtime = await _runtime(crm)
    await ctx.store.replace_offered_slots(conv.id, _slots_from_payload(conv.id, [_hora("2027-01-13T15:00:00.000Z", ANA, NORTE)]))
    args = {"fecha": fecha} if fecha else {}
    runtime._conversacion_reciente = "el martes 12"
    result = await runtime.execute("propose_slots", args)
    assert result["ok"] is False and result["error"] == "servicio_solo_personal"
    assert runtime.servicio_del_equipo == "modelo"
    # La oferta vigente no se toca (el CRM tampoco la toca).
    assert len(await ctx.store.get_offered_slots(conv.id)) == 1


async def test_motivo_vacio_profesional_no_apto_ofrece_sin_esa_persona():
    crm = _CrmDeHuecos(slots=[], query={"date": None, "motivoVacio": "profesional_no_apto"})
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {"profesional": "Beto", "servicio_id": "srv_l2"})
    assert result["ok"] is False and result["error"] == "profesional_no_apto"
    assert "Beto Gómez" in result["detalle"]
    assert "sin profesional" in result["detalle"]
    assert runtime.servicio_del_equipo is None


async def test_motivo_vacio_servicio_invalido_no_inventa_ids():
    crm = _CrmDeHuecos(slots=[], query={"date": None, "motivoVacio": "servicio_invalido"})
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {"servicio_id": "srv_l2"})
    assert result["ok"] is False and result["error"] == "servicio_invalido"
    assert "inventes" in result["detalle"]
    assert [s["id"] for s in result["servicios"]] == ["srv_v1", "srv_l2"]  # solo los agendables


async def test_motivo_vacio_desconocido_es_sin_disponibilidad():
    crm = _CrmDeHuecos(slots=[], query={"date": None, "motivoVacio": "algo_nuevo"})
    ctx, conv, runtime = await _runtime(crm)
    result = await runtime.execute("propose_slots", {})
    assert result["ok"] is False and result["error"] == "sin_disponibilidad"


async def test_una_consulta_con_horas_quita_el_traspaso_pendiente():
    crm = _CrmDeHuecos()
    ctx, conv, runtime = await _runtime(crm)
    await runtime.execute("propose_slots", {"servicio_id": "srv_e3"})
    assert runtime.servicio_del_equipo == "modelo"
    await runtime.execute("propose_slots", {"servicio_id": "srv_v1"})
    assert runtime.servicio_del_equipo is None


async def test_el_dia_concreto_lleva_servicio_y_quien_atiende():
    query = {"date": "2027-01-12", "status": "available", "motivoVacio": None}
    crm = _CrmDeHuecos(query=query)
    ctx, conv, runtime = await _runtime(crm)
    runtime._conversacion_reciente = "el martes 12"
    result = await runtime.execute(
        "propose_slots", {"fecha": "2027-01-12", "servicio_id": "srv_l2", "profesional": "prof_a1"}
    )
    assert result["ok"] is True
    assert crm.llamadas[-1]["servicio_id"] == "srv_l2" and crm.llamadas[-1]["agenda_id"] == "prof_a1"


# --- Turno completo ------------------------------------------------------------

import copy  # noqa: E402
import json  # noqa: E402

from app.llm import LlmReply, ToolCall  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.conftest import crm_context, despachar, mock_crm_basics  # noqa: E402


def _con_contexto(respx_mock, booking: dict[str, Any] | None, slots=None, query=None):
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    if booking is not None:
        contexto["booking"] = booking
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    rutas["availability"] = respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(
        return_value=httpx.Response(
            200,
            json={"slots": slots if slots is not None else [], "query": query},
        )
    )
    return rutas


async def _turno(ctx, texto):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text=texto)


def _propose(tools):
    return next(t for t in tools if t["function"]["name"] == "propose_slots")


async def test_turno_sin_la_075_ofrece_la_herramienta_de_siempre(respx_mock):
    ctx = make_ctx()
    _con_contexto(respx_mock, {"timezone": "America/Bogota", "next": None})
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    await _turno(ctx, "hola")
    tools = ctx.llm.calls[0]["tools"]
    assert _propose(tools) == _propose(tool_schemas())
    assert "SERVICIOS" not in ctx.llm.calls[0]["messages"][0]["content"]


async def test_turno_con_la_075_describe_los_servicios(respx_mock):
    ctx = make_ctx()
    _con_contexto(respx_mock, copy.deepcopy(CONTEXTO_075["booking"]))
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    await _turno(ctx, "hola")
    props = _propose(ctx.llm.calls[0]["tools"])["function"]["parameters"]["properties"]
    assert props["servicio_id"]["enum"] == ["srv_v1", "srv_l2", "srv_e3"]
    assert "SERVICIOS que se agendan aquí" in ctx.llm.calls[0]["messages"][0]["content"]


async def test_turno_servicio_del_equipo_traspasa_aunque_el_modelo_no_llame_handoff(respx_mock):
    ctx = make_ctx()
    rutas = _con_contexto(respx_mock, copy.deepcopy(CONTEXTO_075["booking"]))
    ctx.llm.replies = [
        LlmReply(
            content=None,
            tool_calls=[ToolCall(id="p", name="propose_slots", arguments={"servicio_id": "srv_e3"})],
        ),
        LlmReply(content="Ese procedimiento lo coordina directamente el equipo; ya les dejo tu mensaje."),
    ]
    await _turno(ctx, "quiero el procedimiento especial")
    assert not rutas["availability"].called
    assert rutas["messages"].called
    assert rutas["handoff"].called
    assert json.loads(rutas["handoff"].calls.last.request.content)["reason"] == "modelo"


async def test_turno_motivo_vacio_del_crm_traspasa(respx_mock):
    ctx = make_ctx()
    rutas = _con_contexto(
        respx_mock,
        copy.deepcopy(CONTEXTO_075["booking"]),
        slots=[],
        query={"date": None, "status": None, "motivoVacio": "servicio_solo_personal"},
    )
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="p", name="propose_slots", arguments={})]),
        LlmReply(content="Eso lo coordina el equipo directamente; ya les paso tu mensaje."),
    ]
    await _turno(ctx, "quiero una cita")
    assert rutas["availability"].called
    assert rutas["handoff"].called


# --- 4. Contexto para el modelo ------------------------------------------------

from app.prompt import _lineas_profesionales, _lineas_servicios  # noqa: E402

# El vocabulario de un sector que Nea no debe decir, escrito al revés para
# que este archivo tampoco lo diga.
VOCABULARIO_DE_SECTOR = tuple(p[::-1] for p in (
    "rotcod", "etneicap", "oirotlusnoc", "acinílc", "acinilc", "asirnos", "otneimatart",
))


def test_sin_servicios_el_prompt_no_dice_nada_nuevo():
    assert _lineas_servicios({"booking": {"timezone": "UTC", "agendas": AGENDAS}}) == []
    assert _lineas_servicios(None) == []
    # Sin la 075, las líneas de profesionales son las de siempre (cloud 233).
    hoy = " ".join(_lineas_profesionales({"booking": {"agendas": AGENDAS}}))
    assert "averigua con quién o para qué" in hoy


def test_con_servicios_el_prompt_los_lista_con_sus_reglas():
    lineas = " ".join(_lineas_servicios(CONTEXTO_075))
    assert "Primera visita (30 min; Cuando no está claro qué necesita.) [predeterminado]" in lineas
    assert "Sesión larga (90 min)" in lineas
    assert "Procedimiento especial (120 min) [lo agenda el equipo]" in lineas
    assert "servicio_id" in lineas and "handoff" in lineas
    assert "cualquier_profesional=true" in lineas
    assert "Nunca inventes un id" in lineas
    assert "la atendió Ana Ruiz" in lineas


def test_con_servicios_no_pregunta_con_quien_antes_de_ofrecer():
    lineas = " ".join(_lineas_profesionales(CONTEXTO_075))
    assert "averigua con quién" not in lineas
    assert "No hace falta preguntar con quién" in lineas


def test_sin_agenda_habitual_no_la_nombra():
    sin = copy.deepcopy(CONTEXTO_075)
    sin["booking"]["agendaHabitual"] = None
    assert "la atendió" not in " ".join(_lineas_servicios(sin))


def test_el_texto_nuevo_no_usa_vocabulario_de_un_sector():
    texto = " ".join(_lineas_servicios(CONTEXTO_075) + _lineas_profesionales(CONTEXTO_075)).casefold()
    # Los nombres y descripciones son DATOS del CRM; aquí son neutros.
    assert not [p for p in VOCABULARIO_DE_SECTOR if p in texto]


# --- 6. Confirmación -----------------------------------------------------------

from app.tools import _con_lo_del_modelo  # noqa: E402

RESERVA_075 = {
    "bookingId": "bk_1",
    "meetingLink": None,
    "linkPending": False,
    "label": "mar 12 ene, 10:00",
    "agenda": ANA,
    "servicio": {"id": "srv_v1", "name": "Primera visita"},
    "lugar": NORTE,
}
RESERVA_HOY = {k: v for k, v in RESERVA_075.items() if k not in ("agenda", "servicio", "lugar")}


class _CrmQueReserva(_CrmDeHuecos):
    def __init__(self, respuesta: dict[str, Any]) -> None:
        super().__init__()
        self.respuesta = respuesta
        self.reservas: list[dict[str, Any]] = []
        self.fichas: list[dict[str, Any]] = []

    async def create_booking(self, conversation_id: str, start_utc: str, **kw: Any) -> dict[str, Any]:
        self.reservas.append({"startUtc": start_utc, **kw})
        return dict(self.respuesta)

    async def reschedule_booking(self, conversation_id: str, start_utc: str, **kw: Any) -> dict[str, Any]:
        self.reservas.append({"startUtc": start_utc, "mover": True, **kw})
        return dict(self.respuesta)

    async def put_ficha(self, conversation_id: str, ficha: dict[str, Any]) -> dict[str, Any]:
        self.fichas.append(ficha)
        return {}


async def _reserva(respuesta: dict[str, Any], slots: list[dict[str, Any]] | None = None, accion="book_session"):
    crm = _CrmQueReserva(respuesta)
    crm.recordatorios_por_cita = True  # el raíz
    if slots is not None:
        crm.slots = slots
    ctx, conv, runtime = await _runtime(crm)
    ofrecidas = await runtime.execute("propose_slots", {})
    start = ofrecidas["slots"][0]["start_utc"]
    result = await runtime.execute(accion, {"start_utc": start, "dia_confirmado": "el martes"})
    return crm, runtime, result


async def test_la_reserva_no_manda_servicio_ni_agenda():
    crm, runtime, result = await _reserva(RESERVA_075)
    assert result["ok"] is True
    assert crm.reservas == [{"startUtc": "2027-01-12T15:00:00Z"}]


async def test_la_confirmacion_dice_con_quien_donde_direccion_y_mapa():
    crm, runtime, result = await _reserva(RESERVA_075)
    assert result["con"] == "Ana Ruiz"
    assert result["lugar"] == NORTE
    assert "no los repitas" in result["instrucciones"]
    texto = runtime.finalize_reply("¡Listo! Te esperamos.")
    assert texto.startswith("Listo, tu cita quedó confirmada para martes, 12 de enero, 10:00 con Ana Ruiz.")
    assert "Lugar: Norte, Calle 1 # 2-3." in texto
    assert "Cómo llegar: https://maps.example/norte" in texto


async def test_sin_lugar_ni_agenda_la_confirmacion_es_la_de_hoy():
    crm, runtime, result = await _reserva(RESERVA_HOY, slots=[_hora("2027-01-12T15:00:00.000Z")])
    assert "con" not in result and "lugar" not in result
    assert "no los repitas" not in result["instrucciones"]
    texto = runtime.finalize_reply("¡Listo!")
    assert texto == "Listo, tu cita quedó confirmada para martes, 12 de enero, 10:00."


async def test_lugar_sin_direccion_ni_mapa_dice_solo_el_nombre():
    crm, runtime, result = await _reserva({**RESERVA_075, "lugar": SUR})
    texto = runtime.finalize_reply("")
    assert "Lugar: Sur." in texto and "Cómo llegar" not in texto


async def test_la_direccion_que_el_modelo_repite_no_sale_dos_veces():
    crm, runtime, result = await _reserva(RESERVA_075)
    texto = runtime.finalize_reply(
        "¡Listo! La dirección es Calle 1 # 2-3. Trae tu documento de identidad.\n"
        "Mapa: https://maps.example/norte"
    )
    assert texto.count("Calle 1 # 2-3") == 1
    assert texto.count("https://maps.example/norte") == 1
    assert "Trae tu documento de identidad." in texto


def test_lo_del_modelo_sin_lugar_es_lo_de_hoy():
    assert _con_lo_del_modelo(["Fijo."], "Trae tu documento.") == "Fijo.\n\nTrae tu documento."


async def test_mover_en_el_raiz_tambien_dice_con_quien_y_donde():
    crm, runtime, result = await _reserva(RESERVA_075, accion="reschedule_session")
    assert crm.reservas[-1]["mover"] is True
    texto = runtime.finalize_reply("")
    assert texto.startswith("Listo, tu cita quedó movida para martes, 12 de enero, 10:00 con Ana Ruiz.")
    assert "Lugar: Norte, Calle 1 # 2-3." in texto
