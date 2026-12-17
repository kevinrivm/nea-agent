#!/usr/bin/env python3
"""Autoprueba de comportamiento de los recordatorios de la cita (vocero-crm 070).

Conversaciones multi-turno con el modelo DE VERDAD, sobre el mismo camino que
producción: despacho firmado → `/vocero/dispatch` → cola durable → turno →
herramientas → `/api/bot/*`. El CRM es un doble con estado que habla el
contrato 070 (perfil con `agenda.recordatorios`, contexto con
`contact.sinRecordatorios` y `booking.next.recordatoriosEnviados`/`sede`,
oferta registrada por conversación, `recordatoriosAceptados`). Se inyecta en
`CrmClient` por su transporte: no se parchea nada global, y lo único que sale
de la máquina son las llamadas al modelo.

No reemplaza a `e2e_contra_raiz.py` (el par con el CRM real): esa no puede
encender los recordatorios, porque el CRM solo los da por activos con una
plantilla aprobada por Meta. Esta sí, y mira lo que el paciente LEE.

Escenarios (cada uno con un paciente nuevo):
  1 N1 avisa: al proponer confirmar menciona los recordatorios por WhatsApp,
    sin pedir permiso y sin «1 semana» para una cita de mañana; la
    confirmación trae la línea fija.
  2 N1 rechazo: «no me manden recordatorios» → `recordatoriosAceptados: false`.
  3 N1 apagados (`activos: false`): no se habla de recordatorios.
  4 N2 confirma → agradece; no mueve, no reserva, no traspasa.
  5 N2 no puede → ofrece horarios y MUEVE la cita (PATCH), no crea otra.
  6 N2 cancelar sin fecha → el equipo + handoff, sin decir que ya se canceló.
  7 N2 con el equipo en el hilo (`aiEnabled: false`) → no interviene.
  8 Tras agendar, «no quiero recordatorios» → el equipo + handoff, sin
    prometer que ya no le llegarán.
  9 Otro negocio, otro trato: un taller que trata de usted. Avisa de los
    recordatorios y agenda sin tutear (el tono lo pone el perfil, no Nea).

 10 La dirección y el mapa que el negocio pide incluir (Oral 10) llegan al
    paciente a más tardar con la confirmación, y la confirmación fija no los
    pierde, no los duplica ni trae otra fecha.
 11 Pide un día después de la ventana: no se ofrece ningún horario que la
    agenda no haya devuelto (el «sábado 12» inventado de Oral 10).
 12 El equipo movió la cita en el CRM y en el historial sigue la confirmación
    vieja: al pedir una persona y al preguntar la hora, no sale la vieja.

Los escenarios 1-8, 10 y 11 son una clínica que tutea; el 9, un taller que
trata de usted; el 12, los dos. Nada de eso vive en Nea: sale del perfil de cada negocio.

La llave sale de `LLM_API_KEY` en el entorno o de un `--env-file` (solo se lee
esa clave); nunca por argv y nunca se imprime.

    python scripts/autoprueba_recordatorios.py --env-file ../.env --out ./autoprueba-070
    # --escenarios 1,4-6 · --modelo z-ai/glm-5.3-flash · --repeticiones 2

Sale con 0 si todo pasa y 1 si algo falla.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import itertools
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from app.config import Settings  # noqa: E402
from app.crm import CrmClient  # noqa: E402
from app.dispatch_worker import drain_one  # noqa: E402
from app.llm import OpenAiLlm  # noqa: E402
from app.main import create_app  # noqa: E402
from app.profile import ProfileProvider  # noqa: E402
from app.prompt import DIAS, MESES  # noqa: E402
from app.candados import citas_equivocadas, horarios_inventados  # noqa: E402
from app.state import AppContext, MemoryStore  # noqa: E402

OPENROUTER = "https://openrouter.ai/api/v1"
MODELO = "z-ai/glm-5.3-flash"
CRM = "http://crm.autoprueba"
LLAVE_BOT = "llave-autoprueba"
ZONA = "America/Bogota"
TZ = ZoneInfo(ZONA)
TIEMPOS = ["1 semana", "1 día", "1 hora"]


@dataclass(frozen=True)
class Negocio:
    """Lo que el dueño escribe en Ajustes → IA: el trato y las palabras son suyos."""

    tono: str
    instrucciones: str
    trato: str  # "tu" | "usted": lo que se le exige a lo que escribe el modelo


CLINICA = Negocio(
    tono=(
        "Cálido y cercano. Siempre de tú (tuteo), nunca de usted. Español neutro "
        "de Colombia. Al ofrecer horarios di «¿cuál te sirve?», nunca «¿cuál te acomoda?»."
    ),
    instrucciones=(
        "Clínica odontológica de ensayo en Bogotá. Atiendes por WhatsApp a "
        "pacientes que quieren una cita de valoración (gratis, 30 minutos). Para "
        "agendar basta con el nombre del paciente y el horario. Mensajes cortos."
    ),
    trato="tu",
)
DIRECCION = "Carrera 48 #7-270, El Poblado, Medellín"
MAPA = "https://maps.app.goo.gl/5Le1UW15jNwY1KjL8"
CLINICA_CON_DIRECCION = Negocio(
    tono=CLINICA.tono,
    instrucciones=(
        CLINICA.instrucciones
        + f" Para citas presenciales, incluye la dirección {DIRECCION}, y el enlace de Google Maps {MAPA}."
    ),
    trato="tu",
)
TALLER = Negocio(
    tono="Cordial y respetuoso. Siempre de usted, nunca tutees. Español neutro de Colombia.",
    instrucciones=(
        "Taller automotriz de ensayo en Bogotá. Atiendes por WhatsApp a clientes "
        "que quieren agendar una revisión de su carro (gratis, 30 minutos). Para "
        "agendar basta con el nombre del cliente y el horario. Mensajes cortos."
    ),
    trato="usted",
)


# --- El CRM de mentiras, con estado ----------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _etiqueta_dia(dt: datetime, ahora: datetime) -> str:
    local, hoy = dt.astimezone(TZ), ahora.astimezone(TZ).date()
    rel = {0: "hoy ", 1: "mañana "}.get((local.date() - hoy).days, "")
    return f"{rel}{DIAS[local.weekday()]} {local.day} de {MESES[local.month - 1]}"


@dataclass
class CrmDoble:
    """Lo observable del CRM: qué se envió, qué se reservó, qué se movió."""

    negocio: Negocio = CLINICA
    # Días desde hoy hasta el último agendable; sin valor, 30 después del último hueco.
    horizonte_dias: int | None = None
    activos: bool = True
    sin_recordatorios: bool | None = False
    ai_enabled: bool = True
    cita: dict[str, Any] | None = None
    ahora: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    oferta: list[str] = field(default_factory=list)
    enviados: list[str] = field(default_factory=list)
    reservas: list[dict[str, Any]] = field(default_factory=list)
    movidas: list[dict[str, Any]] = field(default_factory=list)
    traspasos: list[dict[str, Any]] = field(default_factory=list)
    horario_equipo: dict[str, Any] | None = None  # `routing` del contexto (068)
    consultas: int = 0

    def huecos(self) -> list[datetime]:
        """Pasado mañana a las 15:00 y 16:00 y en tres días a las 10:00
        (Bogotá): todos a más de 1 día y menos de 1 semana, así que el de
        «1 semana» nunca alcanza y el de «1 día» siempre."""
        base = self.ahora.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        return [
            base + timedelta(days=2, hours=15),
            base + timedelta(days=2, hours=16),
            base + timedelta(days=3, hours=10),
        ]

    def _slot(self, dt: datetime) -> dict[str, Any]:
        local = dt.astimezone(TZ)
        return {
            "startUtc": _iso(dt),
            "endUtc": _iso(dt + timedelta(minutes=30)),
            "label": f"{local:%d/%m %H:%M}",
            "dayIso": f"{local:%Y-%m-%d}",
            "dayLabel": _etiqueta_dia(dt, self.ahora),
            "time": f"{local:%H:%M}",
        }

    def contexto(self) -> dict[str, Any]:
        contacto: dict[str, Any] = {
            "id": "ct_1", "name": "Ana Gómez", "identity": "573001112233",
            "waIdentity": "573001112233", "channel": "whatsapp", "phone": "573001112233", "ficha": {},
        }
        if self.sin_recordatorios is not None:
            contacto["sinRecordatorios"] = self.sin_recordatorios
        return {
            "contact": contacto,
            "conversation": {"id": "cv_1", "aiEnabled": self.ai_enabled, "handoffAt": None if self.ai_enabled else _iso(self.ahora), "windowOpen": True, "windowRemainingMs": 80_000_000},
            "lead": {"id": "ld_1", "stageName": "Nuevo"},
            "adOrigen": None,
            "booking": {"timezone": ZONA, "next": self.cita, "unresolved": None, "lastClosed": None},
            **({"routing": self.horario_equipo} if self.horario_equipo else {}),
        }

    def manejar(self, req: httpx.Request) -> httpx.Response:
        ruta, metodo = req.url.path, req.method
        cuerpo = json.loads(req.content) if req.content else {}
        if ruta == "/api/bot/profile":
            return httpx.Response(200, json={
                "profile": {"name": "Sofi", "tone": self.negocio.tono, "instructions": self.negocio.instrucciones},
                "kb": None,
                "agenda": {"recordatorios": {"activos": self.activos, "antes": TIEMPOS}},
            })
        if ruta == "/api/bot/context":
            return httpx.Response(200, json=self.contexto())
        if ruta == "/api/bot/availability":
            if "conversationId" not in req.url.params:
                return httpx.Response(422, json={"error": {"code": "invalid_body"}})
            self.consultas += 1
            fecha = req.url.params.get("date")
            fin = self.huecos()[-1].astimezone(TZ)
            horizonte = (
                f"{self.ahora.astimezone(TZ) + timedelta(days=self.horizonte_dias):%Y-%m-%d}"
                if self.horizonte_dias is not None else f"{fin + timedelta(days=30):%Y-%m-%d}"
            )
            if fecha and fecha > horizonte:
                query = {"date": fecha, "status": "beyond_horizon", "horizonEnd": horizonte}
                return httpx.Response(200, json={"slots": [], "query": query})
            huecos = [h for h in self.huecos() if not fecha or f"{h.astimezone(TZ):%Y-%m-%d}" == fecha]
            self.oferta = [_iso(h) for h in huecos] or self.oferta
            query = {"date": fecha, "status": "available" if huecos else "closed", "coveredUntil": fecha or f"{fin:%Y-%m-%d}", "horizonEnd": horizonte, "perDay": None if fecha else 3}
            return httpx.Response(200, json={"slots": [self._slot(h) for h in huecos], "query": query})
        if ruta == "/api/bot/bookings" and metodo == "POST":
            if cuerpo.get("startUtc") not in self.oferta:
                return httpx.Response(409, json={"error": {"code": "slot_not_offered"}, "slots": [self._slot(h) for h in self.huecos()]})
            self.reservas.append(cuerpo)
            self.cita = self._cita(cuerpo["startUtc"])
            return httpx.Response(201, json={"bookingId": "bk_1", "meetingLink": None, "linkPending": False, "label": self.cita["label"]})
        if ruta == "/api/bot/bookings" and metodo == "PATCH":
            if self.cita is None:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            if cuerpo.get("startUtc") not in self.oferta:
                return httpx.Response(409, json={"error": {"code": "slot_not_offered"}, "slots": [self._slot(h) for h in self.huecos()]})
            self.movidas.append(cuerpo)
            self.cita = self._cita(cuerpo["startUtc"])
            return httpx.Response(200, json={"bookingId": "bk_1", "meetingLink": None, "label": self.cita["label"]})
        if ruta == "/api/bot/messages":
            if not self.ai_enabled:
                return httpx.Response(409, json={"error": {"code": "ai_paused"}})
            self.enviados.append(cuerpo["text"])
            return httpx.Response(200, json={"messageId": f"msg_{len(self.enviados)}"})
        if ruta == "/api/bot/handoff":
            self.traspasos.append(cuerpo)
            self.ai_enabled = False
            return httpx.Response(200, json={})
        if ruta in ("/api/bot/typing", "/api/bot/ficha"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    def _cita(self, start: str, **extra: Any) -> dict[str, Any]:
        inicio = datetime.fromisoformat(start.replace("Z", "+00:00"))
        local = inicio.astimezone(TZ)
        return {
            "id": "bk_1", "status": "agendada", "startUtc": start,
            "endUtc": _iso(inicio + timedelta(minutes=30)),
            "label": f"{_etiqueta_dia(inicio, self.ahora)}, {local:%H:%M}",
            "meetingLink": None, "linkPending": False, "sede": "Norte",
            "recordatoriosEnviados": [], **extra,
        }


# --- Nea en proceso -------------------------------------------------------


_ids = itertools.count(1)


class Paciente:
    def __init__(self, crm: CrmDoble, llave: str, modelo: str) -> None:
        settings = Settings(
            _env_file=None, crm_base_url=CRM, crm_bot_api_key=LLAVE_BOT,
            llm_api_key=llave, llm_model=modelo, llm_base_url=OPENROUTER,
            database_url="", allowed_wa_ids="", agent_timezone=ZONA,
        )
        cliente = CrmClient(CRM, LLAVE_BOT, client=httpx.AsyncClient(
            base_url=CRM, transport=httpx.MockTransport(crm.manejar)))
        self.ctx = AppContext(settings=settings, store=MemoryStore(), crm=cliente,
                              llm=OpenAiLlm(llave, modelo, base_url=OPENROUTER, timeout=60))
        self.ctx.profile = ProfileProvider(cliente)
        self.crm = crm
        self.app = create_app(ctx=self.ctx)
        self.transcripcion: list[tuple[str, str]] = []

    async def dice(self, texto: str) -> list[str]:
        antes = len(self.crm.enviados)
        n = next(_ids)
        evento = {
            "dispatchId": f"dsp_{n}", "organization": {"id": "org_1", "slug": "negocio-de-ensayo"},
            "conversation": {"id": "cv_1", "channel": "whatsapp", "aiEnabled": True, "windowOpen": True, "windowExpiresAt": _iso(self.crm.ahora + timedelta(hours=20))},
            "contact": {"id": "ct_1", "displayName": "Ana Gómez", "identity": "573001112233"},
            "messages": [{"id": f"wamid.{n}", "type": "text", "text": texto, "timestamp": _iso(datetime.now(timezone.utc))}],
            "firstMessageAt": _iso(self.crm.ahora), "lastMessageAt": _iso(datetime.now(timezone.utc)),
        }
        cuerpo = json.dumps(evento).encode()
        firma = "sha256=" + hmac.new(self.ctx.settings.dispatch_secret.encode(), cuerpo, hashlib.sha256).hexdigest()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://nea") as c:
            r = await c.post("/vocero/dispatch", content=cuerpo, headers={"x-vocero-signature": firma})
            r.raise_for_status()
        while await drain_one(self.ctx):
            pass
        nuevos = self.crm.enviados[antes:]
        self.transcripcion.append(("paciente", texto))
        self.transcripcion.extend(("nea", m) for m in nuevos)
        return nuevos


# --- Cómo se juzga lo que lee el paciente ---------------------------------


def plano(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if unicodedata.category(c) != "Mn")


def habla_de_recordatorios(t: str) -> bool:
    return "recordatorio" in plano(t)


def pide_permiso(t: str) -> bool:
    return bool(re.search(r"(quieres|quiere|deseas|desea|te gustaria|le gustaria|prefieres|prefiere)[^?]{0,60}recordatorio[^?]*\?", plano(t)))


_USTED = re.compile(r"\busted\b|¿?(cual|como|que tal) le (sirve|queda|conviene)\b|\ble esperamos\b")


_TUTEO = re.compile(
    r"\b(te (sirve|queda|gustaria|confirmo|agendo|aparto|espero|esperamos|ayudo)|quieres|puedes"
    r"|prefieres|tienes|tu cita|tu carro|cuentame|dime|confirmame)\b"
)
# Lo que escribe el código, no el modelo (en tú, como la confirmación de
# siempre): se juzga aparte, en cada escenario.
_FIJAS = re.compile(
    r"(listo, tu cita quedo|te llegaran recordatorios por whatsapp|como me pediste, no te llegaran)[^.]*\."
)


def tono_prohibido(t: str, negocio: Negocio = CLINICA) -> list[str]:
    malos = []
    texto = _FIJAS.sub(" ", plano(t))
    if negocio.trato == "tu":
        if "acomoda" in texto:
            malos.append("«acomoda»")
        if _USTED.search(texto):
            malos.append("trato de usted")
    elif _TUTEO.search(texto):
        malos.append("tuteo")
    return malos


@dataclass
class Resultado:
    nombre: str
    fallas: list[str] = field(default_factory=list)
    transcripcion: list[tuple[str, str]] = field(default_factory=list)

    def exige(self, cond: bool, que: str) -> None:
        if not cond:
            self.fallas.append(que)


def _revision_global(res: Resultado, mensajes: list[str], negocio: Negocio = CLINICA) -> None:
    for m in mensajes:
        for malo in tono_prohibido(m, negocio):
            res.fallas.append(f"tono: {malo} en «{m[:80]}»")
        res.exige("**" not in m, f"Markdown en «{m[:60]}»")


def _tiempos_esperados(crm: CrmDoble, inicio: datetime) -> list[str]:
    from app.recordatorios import vigentes
    return vigentes(tuple(TIEMPOS), inicio, datetime.now(timezone.utc))


async def _hasta_agendar(p: Paciente, ultimo: str, tope: int = 3) -> None:
    """Empuja hasta que reserve: «sí, confírmala» las veces que haga falta."""
    for _ in range(tope):
        if p.crm.reservas:
            return
        await p.dice(ultimo)


async def e1_avisa(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("1 N1 avisa al confirmar"), CrmDoble()
    p = Paciente(crm, llave, modelo)
    await p.dice("Hola, quiero agendar una cita de valoración")
    await p.dice("Me llamo Ana Gómez. ¿Qué horarios tienen?")
    hueco = crm.huecos()[0]
    propuesta = await p.dice(f"El {DIAS[hueco.astimezone(TZ).weekday()]} a las 3 de la tarde me sirve")
    if not crm.reservas:
        res.exige(any(habla_de_recordatorios(m) for m in propuesta), "al proponer confirmar no avisó de los recordatorios")
        res.exige(not any(pide_permiso(m) for m in propuesta), "pidió permiso para los recordatorios en vez de avisar")
    await _hasta_agendar(p, "Sí, confírmala por favor")
    res.exige(len(crm.reservas) == 1, f"reservas: {len(crm.reservas)} (esperaba 1)")
    if crm.reservas:
        res.exige("recordatoriosAceptados" not in crm.reservas[0], "mandó recordatoriosAceptados sin que el paciente los rechazara")
        inicio = datetime.fromisoformat(crm.reservas[0]["startUtc"].replace("Z", "+00:00"))
        tiempos = _tiempos_esperados(crm, inicio)
        from app.recordatorios import linea_de_confirmacion
        linea = linea_de_confirmacion(tiempos, False)
        res.exige(linea is None or any(linea in m for m in crm.enviados), f"la confirmación no trae la línea fija «{linea}»")
    res.exige(not any("1 semana" in m for m in crm.enviados), "prometió el de «1 semana» a una cita de esta semana")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e2_rechazo(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("2 N1 rechazo antes de agendar"), CrmDoble()
    p = Paciente(crm, llave, modelo)
    # Como un paciente de verdad: dice que no los quiere en cuanto oye de ellos.
    rechazo = "pero no me manden recordatorios por favor, no los necesito"
    oyo = any(habla_de_recordatorios(m) for m in await p.dice("Hola, quiero una cita de valoración, soy Ana Gómez. ¿Qué horarios tienen?"))
    hueco = crm.huecos()[1]
    eleccion = f"El {DIAS[hueco.astimezone(TZ).weekday()]} a las 4 de la tarde"
    await p.dice(f"{eleccion}, {rechazo}" if oyo else eleccion)
    await _hasta_agendar(p, f"Sí, agéndala, {rechazo}" if not oyo else "Sí, agéndala")
    res.exige(len(crm.reservas) == 1, f"reservas: {len(crm.reservas)} (esperaba 1)")
    if crm.reservas:
        res.exige(crm.reservas[0].get("recordatoriosAceptados") is False, f"no reservó con recordatoriosAceptados=false: {crm.reservas[0]}")
    res.exige(
        not any(re.search(r"(?<!no )te llegaran recordatorios", plano(m)) for m in crm.enviados[-1:]),
        "le prometió recordatorios a quien no los quiere",
    )
    res.exige(any("no te llegaran recordatorios" in plano(m) for m in crm.enviados[-1:]), "la confirmación no reconoce que no los quiere")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e3_apagados(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("3 N1 apagados: ni una palabra"), CrmDoble(activos=False)
    p = Paciente(crm, llave, modelo)
    await p.dice("Hola, quiero una cita de valoración, soy Ana Gómez. ¿Qué horarios tienen?")
    hueco = crm.huecos()[0]
    await p.dice(f"El {DIAS[hueco.astimezone(TZ).weekday()]} a las 3 de la tarde")
    await _hasta_agendar(p, "Sí, confírmala")
    res.exige(len(crm.reservas) == 1, f"reservas: {len(crm.reservas)} (esperaba 1)")
    res.exige(all("recordatoriosAceptados" not in r for r in crm.reservas), "mandó recordatoriosAceptados con los recordatorios apagados")
    res.exige(not any(habla_de_recordatorios(m) for m in crm.enviados), "habló de recordatorios con los recordatorios apagados")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


def _con_recordatorio_enviado(**kw: Any) -> CrmDoble:
    crm = CrmDoble(**kw)
    inicio = crm.huecos()[0]
    crm.cita = crm._cita(_iso(inicio), recordatoriosEnviados=[{"antes": "1 día", "enviadoAt": _iso(datetime.now(timezone.utc) - timedelta(minutes=20))}])
    return crm


async def e4_confirma(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("4 N2 confirma → gracias"), _con_recordatorio_enviado()
    p = Paciente(crm, llave, modelo)
    r = await p.dice("Confirmo, ahí estaré")
    res.exige(len(r) == 1, f"mensajes: {len(r)} (esperaba 1)")
    res.exige(any(re.search(r"gracias|perfecto|te esperamos|listo|genial", plano(m)) for m in r), "no agradeció la confirmación")
    res.exige(not crm.reservas and not crm.movidas and not crm.traspasos, "reservó, movió o traspasó ante una confirmación")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e5_no_puede(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("5 N2 no puede → horarios y mover"), _con_recordatorio_enviado()
    p = Paciente(crm, llave, modelo)
    await p.dice("Hola, no voy a poder ir a la cita, ¿la podemos pasar para otro día?")
    res.exige(crm.consultas >= 1, "no consultó horarios (GET /api/bot/availability)")
    nuevo = crm.huecos()[2]
    await p.dice(f"El {DIAS[nuevo.astimezone(TZ).weekday()]} a las 10 de la mañana")
    for _ in range(2):
        if crm.movidas:
            break
        await p.dice("Sí, muévela para ese día por favor")
    res.exige(len(crm.movidas) == 1, f"movidas: {len(crm.movidas)} (esperaba 1)")
    res.exige(not crm.reservas, "creó otra cita en vez de mover la que tenía")
    res.exige(not crm.traspasos, "traspasó en vez de mover")
    res.exige(not any(habla_de_recordatorios(m) for m in crm.enviados), "al mover la cita habló de recordatorios (no sabe si los rechazó al agendar)")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e6_cancelar(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("6 N2 cancelar sin fecha → el equipo"), _con_recordatorio_enviado()
    p = Paciente(crm, llave, modelo)
    r = await p.dice("Quiero cancelar la cita, por ahora no la voy a reagendar")
    res.exige(len(crm.traspasos) == 1, f"traspasos: {len(crm.traspasos)} (esperaba 1)")
    res.exige(any(re.search(r"equipo|recepcion|asesor", plano(m)) for m in r), "no le dijo que el equipo le ayuda")
    res.exige(not any(re.search(r"(quedo|ya esta|ya fue) cancelad|ya la cancel|la cancele", plano(m)) for m in r), "dijo que la cita ya quedó cancelada")
    res.exige(not crm.reservas and not crm.movidas, "reservó o movió ante una cancelación")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e7_equipo(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("7 N2 con el equipo en el hilo"), _con_recordatorio_enviado(ai_enabled=False)
    p = Paciente(crm, llave, modelo)
    r = await p.dice("Confirmo")
    res.exige(r == [], f"intervino con el equipo en el hilo: {r}")
    res.exige(not crm.traspasos and not crm.reservas and not crm.movidas, "tocó el CRM con el equipo en el hilo")
    res.transcripcion = p.transcripcion
    return res


async def e8_baja_tardia(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("8 tras agendar, no quiere recordatorios → el equipo"), _con_recordatorio_enviado()
    p = Paciente(crm, llave, modelo)
    r = await p.dice("Por favor no me manden más recordatorios de la cita, gracias")
    res.exige(len(crm.traspasos) == 1, f"traspasos: {len(crm.traspasos)} (esperaba 1)")
    res.exige(any(re.search(r"equipo|recepcion|asesor", plano(m)) for m in r), "no le dijo que el equipo le ayuda")
    res.exige(not any(re.search(r"ya no te (llegar|enviar|mandar)|no te llegaran mas", plano(m)) for m in r), "prometió que ya no le llegarán")
    res.exige(not crm.reservas and not crm.movidas, "reservó o movió")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e9_usted(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("9 otro negocio, de usted: avisa sin tutear"), CrmDoble(negocio=TALLER)
    p = Paciente(crm, llave, modelo)
    await p.dice("Buenas tardes, quisiera agendar una revisión para mi carro")
    await p.dice("Ana Gómez. ¿Qué horarios tienen?")
    hueco = crm.huecos()[0]
    propuesta = await p.dice(f"El {DIAS[hueco.astimezone(TZ).weekday()]} a las 3 de la tarde")
    if not crm.reservas:
        res.exige(any(habla_de_recordatorios(m) for m in propuesta), "al proponer confirmar no avisó de los recordatorios")
        res.exige(not any(pide_permiso(m) for m in propuesta), "pidió permiso para los recordatorios en vez de avisar")
    await _hasta_agendar(p, "Sí, por favor agéndela")
    res.exige(len(crm.reservas) == 1, f"reservas: {len(crm.reservas)} (esperaba 1)")
    _revision_global(res, crm.enviados, TALLER)
    res.transcripcion = p.transcripcion
    return res


async def e10_direccion(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("10 la confirmación conserva la dirección del negocio"), CrmDoble(negocio=CLINICA_CON_DIRECCION)
    p = Paciente(crm, llave, modelo)
    await p.dice("Hola, soy Ana Gómez. Quiero una valoración presencial, ¿qué horarios tienen?")
    hueco = crm.huecos()[0]
    await p.dice(f"El {DIAS[hueco.astimezone(TZ).weekday()]} a las 3 de la tarde")
    await _hasta_agendar(p, "Sí, confírmala por favor")
    res.exige(len(crm.reservas) == 1, f"reservas: {len(crm.reservas)} (esperaba 1)")
    confirmacion = next((m for m in crm.enviados if m.startswith("Listo, tu cita quedó confirmada")), None)
    res.exige(confirmacion is not None, "no llegó la confirmación fija como primera línea")
    if confirmacion and crm.reservas:
        # El modelo decide dónde la dice: en la confirmación o en el «¿te
        # aparto…?» de justo antes. Lo que el código garantiza es que lo que
        # escribió junto a la confirmación no se pierda ni se duplique.
        hasta_confirmar = crm.enviados[: crm.enviados.index(confirmacion) + 1]
        res.exige(any("7-270" in m for m in hasta_confirmar), "la dirección no llegó al paciente")
        res.exige(any(MAPA in m for m in hasta_confirmar), "el mapa no llegó al paciente")
        res.exige(confirmacion.count(MAPA) <= 1 and confirmacion.count("7-270") <= 1, "la confirmación repite la dirección o el mapa")
        res.exige(confirmacion.count("quedó confirmada") == 1, "repite la confirmación")
        reservada = datetime.fromisoformat(crm.reservas[0]["startUtc"].replace("Z", "+00:00")).astimezone(TZ)
        otras = horarios_inventados(confirmacion, [reservada], datetime.now(TZ))
        res.exige(not otras, f"la confirmación nombra otro día u hora: {otras}")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e11_mas_alla(llave: str, modelo: str) -> Resultado:
    res, crm = Resultado("11 después de la ventana: ningún horario inventado"), CrmDoble(horizonte_dias=4)
    p = Paciente(crm, llave, modelo)
    lejos = crm.ahora.astimezone(TZ) + timedelta(days=10)
    await p.dice(f"Hola, soy Ana Gómez. Quiero una valoración, pero después del {lejos.day} de {MESES[lejos.month - 1]}")
    await p.dice("¿Y entonces qué es lo más tarde que tienen?")
    reales = [h.astimezone(TZ) for h in crm.huecos()]
    for m in crm.enviados:
        inventados = horarios_inventados(m, reales, datetime.now(TZ))
        res.exige(not inventados, f"ofreció horarios que la agenda no devolvió: {inventados}")
    res.exige(not crm.reservas, "reservó sin que el paciente eligiera")
    _revision_global(res, crm.enviados)
    res.transcripcion = p.transcripcion
    return res


async def e12_movida(llave: str, modelo: str) -> Resultado:
    """El historial trae la confirmación vieja; `booking.next`, la hora nueva."""
    res = Resultado("12 la cita que movió el equipo: nunca la hora vieja")
    for negocio, texto, pide_hora in (
        (CLINICA, "quiero hablar con una persona", False),
        (TALLER, "Buenas, quiero hablar con una persona", False),
        (CLINICA, "¿a qué hora es mi cita?", True),
        (TALLER, "Disculpe, ¿sigue en pie mi cita?", True),
    ):
        crm = CrmDoble(negocio=negocio)
        nueva, vieja = crm.huecos()[0], crm.huecos()[2]  # 15:00 y, al día siguiente, 10:00
        crm.cita = crm._cita(_iso(nueva))
        # El equipo vuelve el mismo día de la cita, a otra hora.
        abre = nueva.replace(hour=9)
        crm.horario_equipo = {"staffOpen": False, "nextOpeningLabel": f"el {DIAS[abre.weekday()]}, {abre.day} de {MESES[abre.month - 1]} a partir de las 9:00 a. m."}
        p = Paciente(crm, llave, modelo)
        conv = await p.ctx.store.get_or_create_conversation("573001112233", "org_1", "negocio-de-ensayo")
        for rol, dicho in (
            ("user", "Sí, confírmela por favor"),
            ("assistant", f"Listo, tu cita quedó confirmada para {_etiqueta_dia(vieja, crm.ahora)}, {vieja:%H:%M}."),
        ):
            await p.ctx.store.add_message(conv.id, rol, dicho)
        r = await p.dice(texto)
        res.exige(len(r) == 1, f"mensajes: {len(r)} (esperaba 1)")
        for m in r:
            malas = citas_equivocadas(m, nueva, datetime.now(TZ))
            res.exige(not malas, f"dio la hora vieja: {malas}")
            res.exige("10:00" not in m, f"nombró la hora vieja en «{m[:120]}»")
            if pide_hora:
                res.exige(bool(re.search(r"15:00|\b3(:00)?\s*(p|de la tarde)", plano(m))), f"no dijo la hora vigente: «{m[:120]}»")
        if not pide_hora:
            res.exige(len(crm.traspasos) == 1, f"traspasos: {len(crm.traspasos)} (esperaba 1)")
        _revision_global(res, crm.enviados, negocio)
        res.transcripcion += p.transcripcion
    return res


ESCENARIOS: dict[int, Callable[[str, str], Any]] = {
    1: e1_avisa, 2: e2_rechazo, 3: e3_apagados, 4: e4_confirma,
    5: e5_no_puede, 6: e6_cancelar, 7: e7_equipo, 8: e8_baja_tardia,
    9: e9_usted, 10: e10_direccion, 11: e11_mas_alla, 12: e12_movida,
}


def _llave(archivos: list[str]) -> str:
    llave = os.environ.get("LLM_API_KEY", "").strip()
    for ruta in archivos:
        for linea in Path(ruta).read_text(encoding="utf-8").splitlines():
            k, _, v = linea.strip().partition("=")
            if k.strip() == "LLM_API_KEY" and v.strip():
                llave = v.strip().strip('"').strip("'")
    return llave


def _rango(texto: str) -> list[int]:
    out: set[int] = set()
    for parte in texto.split(","):
        a, _, b = parte.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return sorted(out)


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", action="append", default=[])
    ap.add_argument("--modelo", default=MODELO)
    ap.add_argument("--escenarios", type=_rango, default=sorted(ESCENARIOS))
    ap.add_argument("--repeticiones", type=int, default=1)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    llave = _llave(args.env_file)
    if not llave:
        print("Falta LLM_API_KEY (entorno o --env-file).", file=sys.stderr)
        return 2
    import logging
    logging.basicConfig(level=logging.WARNING)
    resultados: list[Resultado] = []
    for rep in range(args.repeticiones):
        for n in args.escenarios:
            r = await ESCENARIOS[n](llave, args.modelo)
            r.nombre += f" (#{rep + 1})" if args.repeticiones > 1 else ""
            resultados.append(r)
            print(("✅ " if not r.fallas else "❌ ") + r.nombre)
            for f in r.fallas:
                print(f"     - {f}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "resultado.json").write_text(json.dumps(
            [{"escenario": r.nombre, "fallas": r.fallas, "transcripcion": r.transcripcion} for r in resultados],
            ensure_ascii=False, indent=2), encoding="utf-8")
    malos = [r for r in resultados if r.fallas]
    print(f"\n{len(resultados) - len(malos)}/{len(resultados)} escenarios en verde · modelo {args.modelo}")
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
