"""La cita que el equipo movió en el CRM: Nea no le repite al lead la hora vieja.

Nea agendó y confirmó una cita; el equipo la movió en el CRM y los avisos de
ese cambio no están en la memoria de Nea. El contexto del turno trae la hora
nueva (`booking.next`), pero el modelo repitió la que él mismo había
confirmado, y en un traspaso ningún candado miraba la respuesta.

1. El prompt dice que `booking.next` manda sobre el historial.
2. Un candado compara la cita que la respuesta da por vigente con
   `booking.next`, también al traspasar: una corrección y, si insiste, sale
   esa frase y se queda el resto.

Dos negocios inventados, en dos zonas: una clínica (citas) y una empresa de
software (demos).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.candados import citas_equivocadas, quitar_frases
from app.llm import LlmExhausted, LlmReply, ToolCall
from app.main import create_app
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation, OfferedSlot
from app.turn import ACUSE_TRASPASO
from tests.conftest import CRM_URL, IDENTITY, crm_context, despachar, make_ctx, mock_crm_basics


@dataclass(frozen=True)
class Negocio:
    zona: str
    inicio_utc: str  # booking.next: la hora a la que el equipo la movió
    label: str
    ahora: datetime
    vieja: str  # la respuesta con la hora vieja, igual que en producción
    buena: str  # la misma, con la de booking.next
    frase_vieja: str
    sin_frase: str

    @property
    def cita(self) -> datetime:
        return datetime.fromisoformat(self.inicio_utc.replace("Z", "+00:00")).astimezone(ZoneInfo(self.zona))

    @property
    def booking(self) -> dict[str, Any]:
        return {
            "timezone": self.zona,
            "next": {"id": "bk_1", "startUtc": self.inicio_utc, "label": self.label},
            "unresolved": None,
            "lastClosed": None,
        }


# La misma forma del mensaje real: el equipo retoma el mismo día de la cita
# nueva, a otra hora, y la oración de la cita va pegada a un «a.m.».
_CLINICA = (
    "Con gusto, don Julián. Le dejo su mensaje al equipo y podrán retomar el chat el martes, "
    "11 de marzo a partir de las 9:00 a.m. {frase} Que esté bien."
)
CLINICA = Negocio(
    zona="America/Bogota",
    inicio_utc="2031-03-11T15:00:00Z",
    label="martes, 11 de marzo, 10:00",
    ahora=datetime(2031, 3, 10, 22, 56, tzinfo=ZoneInfo("America/Bogota")),
    vieja=_CLINICA.format(frase="Su cita del miércoles 12 a las 9:00 a.m. sigue en pie."),
    buena=_CLINICA.format(frase="Su cita del martes 11 a las 10:00 a.m. sigue en pie."),
    frase_vieja="Su cita del miércoles 12 a las 9:00 a.m. sigue en pie.",
    sin_frase=_CLINICA.format(frase="").replace("  ", " "),
)
_SOFTWARE = "¡Claro, Irene! {frase} Mis compañeros te escriben el jueves 19 de junio desde las 9:00."
SOFTWARE = Negocio(
    zona="Europe/Madrid",
    inicio_utc="2031-06-18T14:30:00Z",  # 16:30 en Madrid
    label="miércoles, 18 de junio, 16:30",
    ahora=datetime(2031, 6, 16, 12, 0, tzinfo=ZoneInfo("Europe/Madrid")),
    vieja=_SOFTWARE.format(frase="Tu demo sigue agendada para el viernes 20 de junio a las 11:00."),
    buena=_SOFTWARE.format(frase="Tu demo sigue agendada para el miércoles 18 de junio a las 16:30."),
    frase_vieja="Tu demo sigue agendada para el viernes 20 de junio a las 11:00.",
    sin_frase=_SOFTWARE.format(frase="").replace("  ", " "),
)
NEGOCIOS = pytest.mark.parametrize("negocio", [CLINICA, SOFTWARE], ids=["clinica", "software"])


def _malas(n: Negocio, texto: str, **kw: Any) -> list[str]:
    return citas_equivocadas(texto, n.cita, n.ahora, **kw)


# --- El candado, puro -----------------------------------------------------


@NEGOCIOS
def test_la_hora_vieja_se_detecta_y_solo_esa_frase(negocio):
    assert _malas(negocio, negocio.vieja) == [negocio.frase_vieja]


@NEGOCIOS
def test_el_mismo_mensaje_con_la_hora_buena_pasa(negocio):
    assert _malas(negocio, negocio.buena) == []


@NEGOCIOS
def test_al_quitar_la_frase_el_resto_queda_igual(negocio):
    assert quitar_frases(negocio.vieja, _malas(negocio, negocio.vieja)) == negocio.sin_frase


def test_la_zona_es_la_de_la_cita():
    """Las 15:00 UTC son las 10:00 en Bogotá y las 16:00 en Madrid."""
    en_madrid = CLINICA.cita.astimezone(ZoneInfo("Europe/Madrid"))
    texto = "Su cita es el martes 11 de marzo a las 10:00."
    assert citas_equivocadas(texto, CLINICA.cita, CLINICA.ahora) == []
    assert citas_equivocadas(texto, en_madrid, CLINICA.ahora) == [texto]


@pytest.mark.parametrize(
    "frase",
    [
        "Su cita es el miércoles 12 a las 9:00 a.m.",
        "Su cita del miércoles sigue en pie.",  # solo el día
        "Su cita es mañana a las 9:00 a. m.",  # solo la hora está mal
        "Tu reserva es a las 9:30.",
        "Su cita es pasado mañana.",
        "Tu sesión de seguimiento con la Dra. Peña es el miércoles 12 de marzo a las 9.",
        "Tiene una consulta el miércoles 12 de marzo a las 9:00.",
        "Ya tienes agendado un turno para el miércoles 12 a las 9:00.",
        "Le recuerdo su cita: miércoles 12 de marzo, 9:00 a.m.",
        "El miércoles 12 a las 9:00 es su cita.",
        "La cita del miércoles 12 a las 9:00 sigue en pie.",
        "Su cita se movió al martes 11 a las 9:30.",  # la mudanza intermedia
        "Quedaste agendado para el miércoles 12 a las 9:00.",
        "¿Quiere mover su cita del miércoles 12 a las 9:00?",
        "No se preocupe, su cita del miércoles 12 sigue en pie, fue un gusto atenderle.",
        "Su cita sigue en pie:\n📅 Miércoles 12 de marzo\n🕘 9:00 a.m.",
        "Le dejo su mensaje al equipo, que retoma el martes a las 9:00, y su cita del miércoles 12 a las 9:00 sigue en pie.",
        "Su cita del miércoles 12 a las 9:00 no se ha movido.",
        "La cita que tiene agendada es el miércoles 12 a las 9:00.",
        "Su cita (miércoles 12, 9:00 a.m.) sigue en pie.",
        "Su cita está agendada para mañana martes a las 9:00 a.m.",
        "Su **cita** del **miércoles 12** a las **9:00** sigue en pie.",
    ],
)
def test_otras_formas_de_dar_por_vigente_la_hora_vieja(frase):
    assert _malas(CLINICA, f"Claro que sí.\n{frase}\nFeliz noche.") == [frase]


@pytest.mark.parametrize(
    "texto",
    [
        # La hora buena, dicha de muchas formas
        "Su cita es mañana a las 10:00 a.m.",
        "Su cita es mañana, martes 11, a las 10:00.",
        "Su cita es el martes a las 10.",
        "Su cita es el martes 11 de marzo de 2031 de 10:00 a 10:30.",
        "Su cita es el martes 11 de 10 a 11 a.m.",
        "Su cita es el martes 11 a las 10:00 hrs.",
        # La reapertura del equipo
        "El equipo retoma el chat el miércoles 12 a partir de las 9:00 a.m.",
        "Sobre su cita, el equipo le responde el miércoles a las 9:00.",
        "El equipo le confirmará su cita el miércoles a las 9:00.",
        "Su cita sigue en pie y el miércoles a las 9:00 le escribe el equipo.",
        "Su cita sigue en pie, el miércoles a las 9:00 le escribe el equipo.",
        "Su cita: el miércoles le contactan para resolver su duda.",
        # Citas de otros, eventos abiertos y mensajes recibidos
        "La doctora dice que tiene una reunión el miércoles a las 9:00.",
        "El doctor ya tiene una consulta el miércoles 12 a las 9:00.",
        "Nuestra demo del miércoles 12 a las 9:00 es abierta, por si quiere sumarse.",
        "Recibimos su llamada del lunes a las 22:00.",
        # Horarios nuevos
        "Tengo el miércoles 12 a las 9:00 o a las 11:00. ¿Cuál le sirve?",
        "Para mover su cita tengo:\n1. Miércoles 12 de marzo, 9:00\n2. Jueves 13 de marzo, 11:00",
        "Opciones para su cita:\n- Miércoles 12 de marzo, 9:00\n- Jueves 13 de marzo, 11:00",
        "¿Quiere que pase su cita al miércoles 12 a las 9:00?",
        "Puedo mover su cita para el miércoles 12 a las 9:00.",
        "¿Le confirmo su cita para el miércoles 12 a las 9:00?",
        "Su cita quedaría para el miércoles 12 a las 9:00. ¿La muevo?",
        "Si prefiere, su cita puede ser el miércoles 12 a las 9:00.",
        "Puedo pasar su cita del martes 11 a las 10:00 al miércoles 12 a las 9:00.",
        "La sesión del miércoles 12 a las 9:00 tiene cupo.",
        "Perfecto, su nueva cita es el miércoles 12 a las 9:00, ¿se la confirmo?",
        "Entonces su cita es el miércoles 12 a las 9:00. ¿La muevo?",
        "Gracias por su visita de hoy.",
        "Gracias por su llamada de hoy a las 11:00.",
        # Citas que ya pasaron
        "Su cita del lunes 3 de marzo a las 9:00 quedó como no asistida.",
        "¿Cómo le fue en su cita del viernes a las 9:00?",
        "Su cita anterior era el miércoles 12 a las 9:00.",
        "Su cita del miércoles 12 a las 9:00 fue cancelada.",
        # Explicar el cambio es justo lo correcto
        "Su cita ya no es el miércoles 12 a las 9:00: es el martes 11 a las 10:00.",
        "Su cita del miércoles 12 a las 9:00 se movió al martes 11 a las 10:00.",
        "El equipo movió su cita del miércoles 12 a las 9:00 al martes 11 a las 10:00.",
        "Movieron su cita del miércoles 12 a las 9:00.",
        # Otras horas alrededor de la cita
        "Le llega un recordatorio de su cita el lunes a las 10:00 a.m.",
        "Llegue a su cita a las 9:45 para registrarse.",
        "Su cita dura 30 minutos.",
        "No tiene una cita el miércoles 12 a las 9:00.",
        "Su cita es el martes 11 a las 9:00 (hora de México).",  # otra zona: no está claro
        "Su cita es el martes 11 a las 10 y media.",  # no se lee con certeza
        "",
    ],
)
def test_lo_que_no_es_la_cita_vigente_o_no_esta_claro_pasa(texto):
    assert _malas(CLINICA, texto) == []


def test_la_media_hora_y_los_hrs_no_dan_falsa_alarma():
    assert _malas(SOFTWARE, "Tu demo es el miércoles 18 a las 16:30 hrs.") == []
    assert _malas(SOFTWARE, "Tu demo es el miércoles 18 a las 4 y media de la tarde.") == []
    assert _malas(SOFTWARE, "Tu demo es el miércoles 18 a las 4:30 p. m.") == []


def test_otra_cita_que_el_crm_si_conoce_pasa():
    otra = datetime(2031, 3, 17, 9, 0, tzinfo=ZoneInfo("America/Bogota"))
    texto = "Su cita del lunes 17 de marzo a las 9:00 sigue en pie."
    assert _malas(CLINICA, texto) == [texto]
    assert _malas(CLINICA, texto, otras=[otra]) == []


# --- El prompt ------------------------------------------------------------


def _bloque(booking: Any) -> str:
    context: dict[str, Any] = {"contact": {"name": "Lead"}}
    if booking is not None:
        context["booking"] = booking
    return build_system_prompt(
        profile=BusinessProfile(),
        context=context,
        conv=Conversation(id=1, wa_identity=IDENTITY, greeted=True),
        now=CLINICA.ahora,
    ).split("CONTEXTO ACTUAL:", 1)[1]


@NEGOCIOS
def test_el_prompt_dice_que_la_cita_del_crm_manda_sobre_el_historial(negocio):
    linea = next(x for x in _bloque(negocio.booking).splitlines() if "YA tiene cita agendada" in x)
    assert negocio.label in linea
    assert "manda sobre el historial" in linea
    assert "desactualizad" in linea and "el equipo la movió" in linea
    assert "SOLO" in linea


def test_sin_cita_por_delante_el_prompt_no_habla_de_mudanzas():
    for booking in (None, {"timezone": CLINICA.zona, "next": None, "unresolved": None}):
        assert "el equipo la movió" not in _bloque(booking)


# --- De punta a punta -----------------------------------------------------

TRASPASO = LlmReply(content=None, tool_calls=[ToolCall(id="h1", name="handoff", arguments={"reason": "cliente"})])


async def _turno(respx_mock, booking: Any, respuestas: list[Any], *, texto="quiero hablar con una persona", preparar=None):
    ctx = make_ctx()
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    contexto.pop("booking")
    if booking is not None:
        contexto["booking"] = booking
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(return_value=httpx.Response(200, json={"slots": []}))
    if preparar is not None:
        await preparar(ctx)
    cola = list(respuestas)

    async def complete(messages, tools=None):
        ctx.llm.calls.append({"messages": list(messages), "tools": tools})
        siguiente = cola.pop(0)
        if isinstance(siguiente, Exception):
            raise siguiente
        return siguiente if isinstance(siguiente, LlmReply) else LlmReply(content=siguiente)

    ctx.llm.complete = complete
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test") as client:
        await despachar(client, ctx, esperar=True, text=texto)
    await ctx.crm.aclose()
    enviados = [json.loads(c.request.content)["text"] for c in rutas["messages"].calls]
    motivos = [json.loads(c.request.content)["reason"] for c in rutas["handoff"].calls]
    return ctx, enviados, motivos


@NEGOCIOS
async def test_al_traspasar_se_corrige_una_vez_y_sale_la_hora_buena(respx_mock, negocio):
    ctx, enviados, motivos = await _turno(respx_mock, negocio.booking, [TRASPASO, negocio.vieja, negocio.buena])
    assert enviados == [negocio.buena]
    assert motivos == ["cliente"]
    correccion = ctx.llm.calls[-1]["messages"][-1]["content"]
    assert negocio.frase_vieja in correccion and negocio.label in correccion


@NEGOCIOS
async def test_si_insiste_sale_esa_frase_y_se_queda_el_resto(respx_mock, negocio):
    ctx, enviados, motivos = await _turno(respx_mock, negocio.booking, [TRASPASO, negocio.vieja, negocio.vieja])
    assert enviados == [negocio.sin_frase]
    assert motivos == ["cliente"]
    assert len(ctx.llm.calls) == 3  # una sola corrección


async def test_sin_traspaso_tambien_se_corrige(respx_mock):
    buena = "Su cita es el martes 11 de marzo a las 10:00."
    _, enviados, motivos = await _turno(
        respx_mock, CLINICA.booking, ["Su cita es el miércoles 12 de marzo a las 9:00.", buena], texto="¿a qué hora es mi cita?"
    )
    assert enviados == [buena] and motivos == []


async def test_la_respuesta_buena_no_gasta_otra_llamada(respx_mock):
    ctx, enviados, motivos = await _turno(respx_mock, CLINICA.booking, [TRASPASO, CLINICA.buena])
    assert enviados == [CLINICA.buena] and motivos == ["cliente"]
    assert len(ctx.llm.calls) == 2


@pytest.mark.parametrize("segunda", ["", LlmExhausted("caído")], ids=["vacia", "caido"])
async def test_si_la_correccion_falla_sale_la_primera_sin_la_frase(respx_mock, segunda):
    """La primera respuesta servía salvo esa frase: el lead no se queda sin ella
    ni el traspaso que pidió cambia de motivo."""
    _, enviados, motivos = await _turno(respx_mock, CLINICA.booking, [TRASPASO, CLINICA.vieja, segunda])
    assert enviados == [CLINICA.sin_frase]
    assert motivos == ["cliente"]


async def test_si_no_queda_nada_que_decir_no_se_calla(respx_mock):
    vieja = CLINICA.frase_vieja
    _, enviados, motivos = await _turno(respx_mock, CLINICA.booking, [TRASPASO, vieja, vieja])
    assert enviados == [ACUSE_TRASPASO] and motivos == ["cliente"]


async def test_si_no_queda_nada_y_no_traspasaba_pasa_a_una_persona(respx_mock):
    vieja = CLINICA.frase_vieja
    _, enviados, motivos = await _turno(respx_mock, CLINICA.booking, [vieja, vieja], texto="¿sigue en pie mi cita?")
    assert enviados == [ACUSE_TRASPASO] and len(motivos) == 1


async def test_ofrecer_horarios_nuevos_pasa(respx_mock):
    inicio = datetime(2031, 3, 12, 14, 0, tzinfo=timezone.utc)  # miércoles 12, 9:00 en Bogotá

    async def con_oferta(ctx):
        conv = await ctx.store.get_or_create_conversation(IDENTITY)
        await ctx.store.replace_offered_slots(
            conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label="miércoles 12 de marzo, 09:00")]
        )

    oferta = "Para mover su cita del martes 11 a las 10:00 tengo el miércoles 12 a las 9:00. ¿Le sirve?"
    ctx, enviados, _ = await _turno(respx_mock, CLINICA.booking, [oferta], texto="¿la puedo mover?", preparar=con_oferta)
    assert enviados == [oferta] and len(ctx.llm.calls) == 1


async def test_al_moverla_en_este_turno_manda_la_hora_nueva(respx_mock):
    """El contexto es de antes de moverla: con él, la hora nueva parecería equivocada."""
    inicio = datetime(2031, 3, 12, 14, 0, tzinfo=timezone.utc)

    async def con_oferta(ctx):
        conv = await ctx.store.get_or_create_conversation(IDENTITY)
        await ctx.store.replace_offered_slots(
            conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label="miércoles 12 de marzo, 09:00")]
        )

    respx_mock.patch(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(200, json={"bookingId": "bk_1", "meetingLink": None, "label": "miércoles, 12 de marzo, 09:00"})
    )
    mover = LlmReply(content=None, tool_calls=[ToolCall(id="m1", name="reschedule_session", arguments={"start_utc": "2031-03-12T14:00:00Z", "dia_confirmado": "el miércoles 12 a las 9"})])
    ctx, enviados, _ = await _turno(
        respx_mock, CLINICA.booking, [mover, "Su cita es el miércoles 12 a las 9:00. Traiga su documento."],
        texto="sí, el miércoles 12 a las 9", preparar=con_oferta,
    )
    assert len(ctx.llm.calls) == 2
    assert enviados == ["Listo, tu cita quedó movida para miércoles 12 de marzo, 09:00.\n\nTraiga su documento."]


@pytest.mark.parametrize(
    "booking",
    [
        None,
        {"timezone": "America/Bogota", "next": None, "unresolved": None, "lastClosed": None},
        # Sin zona o sin hora legible no hay con qué comparar.
        {"next": {"startUtc": CLINICA.inicio_utc, "label": CLINICA.label}},
        {"timezone": "America/Bogota", "next": {"label": CLINICA.label}},
    ],
    ids=["sin-booking", "next-null", "sin-zona", "sin-hora"],
)
async def test_sin_cita_con_que_comparar_todo_sigue_igual(respx_mock, booking):
    ctx, enviados, motivos = await _turno(respx_mock, booking, [TRASPASO, CLINICA.vieja])
    assert enviados == [CLINICA.vieja] and motivos == ["cliente"]
    assert len(ctx.llm.calls) == 2


async def test_con_varias_citas_se_pregunta_al_crm_antes_de_corregir(respx_mock):
    """Vocero Cloud: `booking.next` es solo la más próxima; la otra también vale."""
    async def con_dos_citas(ctx):
        ctx.crm.supports_agenda_v2 = True

        async def list_bookings(conversation_id):
            return [{"startUtc": CLINICA.inicio_utc}, {"startUtc": "2031-03-17T14:00:00Z"}]

        ctx.crm.list_bookings = list_bookings

    otra = "Claro. Su cita del lunes 17 de marzo a las 9:00 sigue en pie."
    ctx, enviados, _ = await _turno(respx_mock, CLINICA.booking, [otra], texto="¿y la del lunes?", preparar=con_dos_citas)
    assert enviados == [otra] and len(ctx.llm.calls) == 1
