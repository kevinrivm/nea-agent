"""Cliente httpx del API de servicio del CRM (bot gateway de vocero-crm).

Endpoints:
  GET  /api/bot/profile                               → agent profile + KB (404 = sin perfil)
  GET  /api/bot/context?conversationId=... (o ?waIdentity=...)
  POST /api/bot/messages   {conversationId, text}   → 409 ai_paused|window_closed
  PUT  /api/bot/ficha      {conversationId, ficha}
  POST /api/bot/handoff    {conversationId, reason}
  GET  /api/bot/availability?conversationId=&limit=&perDay=&days=
                              [&date=&agendaId=&servicioId=&cualquierProfesional=]
                                                    → huecos repartidos por día,
                                                      REGISTRADOS como la oferta
                                                      de esa conversación
  POST /api/bot/bookings   {conversationId, startUtc[, recordatoriosAceptados]}
                                                    → 409 slot_taken + slots frescos
  PATCH /api/bot/bookings  {conversationId, startUtc} → mueve la próxima cita
  POST /api/bot/images    {conversationId, albumId, cantidad}
                                                    → el CRM envía imágenes de un álbum (076)
  GET  /api/bot/media/{mediaId}                       → binario + content-type
  POST /api/bot/reset      {conversationId}           → reinicio de pruebas (002)
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger("nea.crm")


class CrmError(Exception):
    """Fallo genérico hablando con el CRM (red, 5xx, 401...)."""


class CrmUnreachable(CrmError):
    """El CRM no contestó: red caída, timeout, 5xx o 429.

    Es pasajero por definición y se distingue del 404 de verdad («no conozco
    esa identidad»): un turno que no alcanzó al CRM se reintenta
    (app/turn.py), uno al que el CRM le dijo que no, no.
    """


def es_caida(status_code: int) -> bool:
    """¿Este código dice «ahora no puedo» y no «no»?"""
    return status_code >= 500 or status_code == 429


class CrmConflict(CrmError):
    """409 tipado del CRM: ai_paused | window_closed | slot_taken."""

    def __init__(self, code: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.payload = payload or {}


class AgendaUnavailable(CrmError):
    """El CRM no tiene agenda (404 VACÍO en `/api/bot/availability|bookings`;
    ver `_agenda_apagada`).

    Vocero trae el motor de agendamiento detrás de una bandera de despliegue
    (`AGENDA`) y viene APAGADA por defecto: en una instancia así esos endpoints
    no existen. No es una caída ni un error de configuración de Nea — es una
    capacidad que ese CRM no ofrece, y el agente tiene que dejar de prometer
    citas en vez de reintentar contra una puerta que no está.
    """


class ConflictWithSlots(CrmConflict):
    """409 de agenda que viene con horarios para volver a ofrecer."""

    def __init__(self, code: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(code, payload)
        self.slots: list[dict[str, Any]] = list((payload or {}).get("slots") or [])


class SlotTaken(ConflictWithSlots):
    """El slot se ocupó entre oferta y confirmación; trae alternativas frescas."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        super().__init__("slot_taken", payload)


class SlotNotOffered(ConflictWithSlots):
    """El CRM no reconoce ese horario como ofrecido A ESTA conversación.

    Desde que Vocero bajó la garantía "solo se reserva lo que se ofreció" a su
    propio núcleo, la lista que manda aquí es la AUTORIDAD: si no coincide con
    la que tiene Nea, la de Nea está vieja y hay que resincronizar con esta.
    """

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        super().__init__("slot_not_offered", payload)


# vocero-crm 076 — `POST /api/bot/images` puede tardar: cada imagen espera
# hasta 75 s a WhatsApp (60 s la subida, 15 s el envío) y con tres son unos
# 3 min 45 s. Pero el worker del despacho corta el turno a los 240 s, y un
# fallo de esta herramienta nunca tumba el turno: la espera es este tope, y
# lo que queda (dos llamadas al modelo de 45 s y el envío) es para el texto.
# Si se agota, Nea no sabe qué salió y sigue con texto neutro.
TIEMPO_IMAGENES_S = 140.0


class ImagenesError(CrmError):
    """`POST /api/bot/images` no envió nada: el código y el mensaje del CRM.

    El `message` del CRM está escrito para que un modelo lo entienda. Un 404
    VACÍO (un CRM sin la ruta) llega como `sin_imagenes`.
    """

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"images devolvió {status} ({code})")
        self.status = status
        self.code = code
        self.message = message


def _payload(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _conflict_code(response: httpx.Response) -> str:
    """Código tipado de un 409.

    El CRM anida `{"error": {"code": ...}}`; la forma plana `{"code": ...}`
    solo vivía en los mocks, así que en producción TODO 409 se leía como
    "conflict" genérico y el camino de `slot_taken` (re-ofrecer alternativas
    frescas) nunca se activaba. Se toleran las dos formas.
    """
    payload = _payload(response)
    nested = payload.get("error")
    if isinstance(nested, dict) and nested.get("code"):
        return str(nested["code"])
    return str(payload.get("code") or "conflict")


def _booking_conflict(response: httpx.Response) -> CrmConflict:
    """409 de agenda: `slot_taken` viene con alternativas frescas adjuntas."""
    payload = _payload(response)
    code = _conflict_code(response)
    if code == "slot_taken":
        return SlotTaken(payload)
    if code == "slot_not_offered":
        return SlotNotOffered(payload)
    return CrmConflict(code, payload)


def _agenda_apagada(response: httpx.Response) -> bool:
    """¿Este 404 es el de la bandera `AGENDA` apagada?

    Vocero contesta 404 de dos maneras en su superficie de agenda, y no
    significan lo mismo:

    - con la bandera apagada, VACÍO (`new Response(null, {status: 404})`): el
      endpoint no existe en esa instancia;
    - con la agenda encendida, con el sobre de error del CRM
      (`{"error": {"code": "not_found"}}`, o `{"ok": false, "code": ...}` en
      `/api/brains`): no existe la conversación o la cita, el endpoint sí.

    Leer el segundo como el primero apagaba la agenda de todo el proceso por
    una conversación que no se encontró, y la sonda de cloud —que pregunta por
    una conversación inventada— concluía «apagada» justo con la agenda
    encendida. Un cuerpo que no es el JSON del CRM (la página HTML de un CRM
    viejo que no tiene la ruta) cuenta como apagada.
    """
    return response.status_code == 404 and not _payload(response)


def _404_de_agenda(response: httpx.Response, que: str) -> None:
    """Traduce el 404 de una ruta de agenda; no hace nada con otro código.

    Solo el de la bandera es `AgendaUnavailable` (el agente deja de ofrecer
    citas). El del sobre de error es un fallo normal de ESA petición.
    """
    if response.status_code != 404:
        return
    if _agenda_apagada(response):
        raise AgendaUnavailable("este CRM no tiene el motor de agenda encendido")
    raise CrmError(f"{que} devolvió 404 ({_conflict_code(response)})")


# Catálogo cerrado del CRM para handoff.reason (006). El LLM escribe motivos
# libres ("pidió humano", "duda técnica") — aquí se normalizan SIEMPRE:
# certificación 002 cazó en vivo que un reason fuera de catálogo era 422 y el
# handoff se perdía con la IA aún activa.
HANDOFF_REASONS = frozenset({"cliente", "modelo", "error", "ventana", "hostilidad"})


def canonical_handoff_reason(reason: str | None) -> str:
    r = (reason or "").strip().lower()
    if r in HANDOFF_REASONS:
        return r
    if "hostil" in r or "groser" in r or "insult" in r:
        return "hostilidad"
    if any(k in r for k in ("humano", "persona", "pidi", "lead_request", "hablar")):
        return "cliente"
    if "error" in r:
        return "error"
    return "modelo"


class CrmClient:
    media_path = "/api/bot/media/"
    # vocero-crm 070 — `POST /api/bot/bookings` acepta `recordatoriosAceptados`.
    # El cliente de Vocero Cloud no lo tiene: allá manda `reminderConsent`.
    recordatorios_por_cita = True
    # vocero-crm 076 — `POST /api/bot/images`. Vocero Cloud no lo tiene.
    envia_imagenes = True

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._http = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"X-API-Key": api_key},
            timeout=timeout,
        )
        # 031 — De qué conversación es cada identidad, según el despacho. Con
        # ella el contexto se pide por conversación y no por persona: es la
        # que el CRM despachó, aunque esa persona tenga otra.
        self._conversaciones: dict[str, str] = {}

    def registrar(self, identity: str, conversation_id: str) -> None:
        """Asocia una identidad con su conversación, desde el despacho."""
        self._conversaciones[identity] = conversation_id

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise CrmUnreachable(f"error de red hacia el CRM: {exc}") from exc

    async def get_context(self, wa_identity: str) -> dict[str, Any] | None:
        """Contexto conversacional; None si el CRM no la conoce (404).

        Por la conversación que trajo el despacho si la hay; si no (el
        seguimiento despierta horas después, sin despacho), por identidad.
        """
        conversation_id = self._conversaciones.get(wa_identity)
        params = (
            {"conversationId": conversation_id}
            if conversation_id
            else {"waIdentity": wa_identity}
        )
        resp = await self._request("GET", "/api/bot/context", params=params)
        if resp.status_code == 404:
            return None
        if es_caida(resp.status_code):
            raise CrmUnreachable(f"context devolvió {resp.status_code}")
        if resp.status_code != 200:
            raise CrmError(f"context devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def get_profile(self) -> dict[str, Any] | None:
        """Agent profile + knowledge base del negocio; None si el CRM no lo
        expone todavía (404) — el bot cae al brief local (app/profile.py)."""
        resp = await self._request("GET", "/api/bot/profile")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CrmError(f"profile devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            "/api/bot/messages",
            json={"conversationId": conversation_id, "text": text},
        )
        if resp.status_code == 409:
            raise CrmConflict(_conflict_code(resp))
        if resp.status_code != 200:
            raise CrmError(f"messages devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def put_ficha(
        self, conversation_id: str, ficha: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await self._request(
            "PUT",
            "/api/bot/ficha",
            json={"conversationId": conversation_id, "ficha": ficha},
        )
        if resp.status_code != 200:
            raise CrmError(f"ficha devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def move_stage(self, conversation_id: str, stage: str) -> dict[str, Any]:
        """038 — Mueve al lead a una etapa siguiente (`POST /api/bot/stage`).

        El 409 (`etapa_no_permitida`, `herramienta_apagada`, `ai_paused`) y el
        422 (`etapa_desconocida`) suben como `CrmConflict` con el sobre de
        error: su mensaje trae las etapas válidas, y es lo que el modelo
        necesita para corregirse en el mismo turno.
        """
        resp = await self._request(
            "POST",
            "/api/bot/stage",
            json={"conversationId": conversation_id, "stage": stage},
        )
        if resp.status_code in (409, 422):
            raise CrmConflict(_conflict_code(resp), _payload(resp))
        if resp.status_code != 200:
            raise CrmError(f"stage devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def post_handoff(self, conversation_id: str, reason: str | None = None) -> None:
        resp = await self._request(
            "POST",
            "/api/bot/handoff",
            json={
                "conversationId": conversation_id,
                "reason": canonical_handoff_reason(reason),
            },
        )
        if resp.status_code != 200:
            raise CrmError(f"handoff devolvió {resp.status_code}")

    async def get_availability(
        self,
        conversation_id: str,
        limit: int = 6,
        per_day: int | None = None,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        """Huecos libres, y a la vez la OFERTA de esta conversación.

        `conversationId` no es opcional: el CRM guarda contra esa conversación
        exactamente lo que devuelve aquí, y después solo acepta reservar uno de
        esos instantes. Pedir disponibilidad sin decir para quién es responde
        422 — y esa era la causa de que Nea no pudiera agendar contra un Vocero
        reciente.

        Con `per_day` el CRM reparte los huecos entre días distintos (si no,
        los primeros N se los come el día de hoy) y los devuelve con el día
        desambiguado en `dayLabel`.
        """
        params: dict[str, Any] = {
            "conversationId": conversation_id,
            "limit": limit,
        }
        if per_day:
            params["perDay"] = per_day
        if days:
            params["days"] = days
        resp = await self._request("GET", "/api/bot/availability", params=params)
        _404_de_agenda(resp, "availability")
        if resp.status_code != 200:
            raise CrmError(f"availability devolvió {resp.status_code}")
        slots = resp.json().get("slots") or []
        return list(slots)

    async def consultar_huecos(
        self,
        conversation_id: str,
        date: str | None = None,
        limit: int = 12,
        per_day: int | None = None,
        days: int | None = None,
        agenda_id: str | None = None,
        servicio_id: str | None = None,
        cualquier_profesional: bool = False,
    ) -> dict[str, Any]:
        """Huecos + `query`: hasta dónde llega lo consultado.

        vocero-crm 075 — `agenda_id` (`agendaId`: la persona pidió a quien
        atiende), `servicio_id` (`servicioId`: qué se agenda) y
        `cualquier_profesional` (`cualquierProfesional=true`: lo quiere antes
        y le da igual con quién). Solo viajan con valor: un CRM sin la 075
        recibe la petición de siempre (y los ignora si llegaran). Los ids
        salen de `booking.agendas` y `booking.servicios`, nunca del modelo.

        `query` es None contra un CRM que todavía no la manda; quien consume
        tiene que tratar entonces la lista como parcial. `date` lo ignora un
        CRM que no la conoce, y por eso tampoco se da por consultado ese día
        si no vuelve `query.date`.
        """
        params: dict[str, Any] = {"conversationId": conversation_id, "limit": limit}
        if per_day:
            params["perDay"] = per_day
        if days:
            params["days"] = days
        if date:
            params["date"] = date
        if agenda_id:
            params["agendaId"] = agenda_id
        if servicio_id:
            params["servicioId"] = servicio_id
        if cualquier_profesional:
            params["cualquierProfesional"] = "true"
        resp = await self._request("GET", "/api/bot/availability", params=params)
        _404_de_agenda(resp, "availability")
        if resp.status_code != 200:
            raise CrmError(f"availability devolvió {resp.status_code}")
        data = resp.json()
        return {"slots": list(data.get("slots") or []), "query": data.get("query")}

    async def sondear_agenda(self, timeout: float | None = None) -> bool | None:
        """¿Este CRM ofrece agenda? True/False, o None si no se pudo saber.

        Se pregunta SIN `conversationId` a propósito: con la agenda encendida
        el CRM responde 422 ("falta conversationId") y con ella apagada, 404
        vacío. Basta para distinguir, no ensucia la oferta de ninguna
        conversación y no necesita un endpoint nuevo del CRM.

        None = no se puede concluir (red caída, timeout, 5xx). Qué hacer con
        eso lo decide quien pregunta: al arrancar se asume que sí
        (`agenda_available`); al re-sondear se queda con lo último que supo
        (app/agenda.py). `timeout` corto para no dejar a un turno esperando.
        """
        extra: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
        try:
            resp = await self._request("GET", "/api/bot/availability", **extra)
        except CrmError:
            return None
        if resp.status_code >= 500:
            return None
        return not _agenda_apagada(resp)

    async def agenda_available(self) -> bool:
        """¿Este CRM ofrece agenda? La sonda, con la duda resuelta hacia el sí.

        Ante cualquier otra cosa que no sea el 404 de la bandera (red caída,
        5xx) se asume que SÍ hay agenda: equivocarse hacia "sí" solo cuesta un
        intento fallido más adelante, que ya degrada solo; equivocarse hacia
        "no" apagaría el agendamiento de una instancia que sí lo tiene.
        """
        resultado = await self.sondear_agenda()
        return True if resultado is None else resultado

    async def create_booking(
        self,
        conversation_id: str,
        start_utc: str,
        *,
        recordatorios_aceptados: bool | None = None,
    ) -> dict[str, Any]:
        """Reserva un horario ofrecido.

        `recordatorios_aceptados=False` (070): el lead no quiere
        recordatorios de ESTA cita. Solo viaja ese `false`: omitido, el CRM
        los manda según los ajustes del negocio, y un CRM anterior a la 070
        no recibe un campo que no conoce.
        """
        body: dict[str, Any] = {"conversationId": conversation_id, "startUtc": start_utc}
        if recordatorios_aceptados is False:
            body["recordatoriosAceptados"] = False
        resp = await self._request("POST", "/api/bot/bookings", json=body)
        if resp.status_code == 409:
            raise _booking_conflict(resp)
        _404_de_agenda(resp, "bookings")
        # El CRM real responde 201 Created (REST); los mocks viejos daban 200.
        if resp.status_code not in (200, 201):
            raise CrmError(f"bookings devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def reschedule_booking(
        self, conversation_id: str, start_utc: str
    ) -> dict[str, Any]:
        """Mueve la PRÓXIMA cita activa del lead a otro horario ofrecido.

        Antes esto no existía y el agente tenía que hacer handoff: la IA se
        pausaba y el lead quedaba sin nadie del otro lado.
        """
        resp = await self._request(
            "PATCH",
            "/api/bot/bookings",
            json={"conversationId": conversation_id, "startUtc": start_utc},
        )
        if resp.status_code == 409:
            raise _booking_conflict(resp)
        if resp.status_code == 404:
            # Ojo con este 404: puede ser "no hay cita que mover" (agenda
            # encendida) o "aquí no hay agenda". Los distingue el cuerpo: el
            # primero trae el sobre de error del CRM; el segundo viene vacío.
            if not _agenda_apagada(resp):
                raise CrmConflict("no_booking", _payload(resp))
            raise AgendaUnavailable("este CRM no tiene el motor de agenda encendido")
        if resp.status_code != 200:
            raise CrmError(f"reschedule devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def enviar_imagenes(
        self,
        conversation_id: str,
        album_id: str,
        cantidad: int,
        timeout: float = TIEMPO_IMAGENES_S,
    ) -> dict[str, Any]:
        """076 — El CRM envía `cantidad` imágenes del álbum a la conversación.

        200 → `{enviadas: [{imagenId, messageId, pie}], fallidas, restantes,
        motivo}` (en cuanto sale una, es 200). Lo demás sube como
        `ImagenesError` con el código del CRM; un 5xx sin sobre o la red caída,
        como `CrmUnreachable`. Espera `timeout` (como mucho
        `TIEMPO_IMAGENES_S`, lo que le queda al turno): quien llama no sabe qué
        salió si se corta, y no debe volver a pedir.
        """
        resp = await self._request(
            "POST",
            "/api/bot/images",
            json={"conversationId": conversation_id, "albumId": album_id, "cantidad": cantidad},
            timeout=min(timeout, TIEMPO_IMAGENES_S),
        )
        payload = _payload(resp)
        if resp.status_code == 200:
            return payload
        error = payload.get("error")
        if isinstance(error, dict) and error.get("code"):
            raise ImagenesError(resp.status_code, str(error["code"]), str(error.get("message") or ""))
        if resp.status_code == 404:
            raise ImagenesError(404, "sin_imagenes")
        if es_caida(resp.status_code):
            raise CrmUnreachable(f"images devolvió {resp.status_code}")
        raise CrmError(f"images devolvió {resp.status_code}")

    async def post_typing(self, conversation_id: str) -> None:
        """Marca leído + "escribiendo…" (007). Best-effort: sin reintentos."""
        resp = await self._request(
            "POST",
            "/api/bot/typing",
            json={"conversationId": conversation_id},
            timeout=8.0,
        )
        if resp.status_code != 200:
            raise CrmError(f"typing devolvió {resp.status_code}")

    async def post_reset(self, conversation_id: str) -> None:
        """Reinicio de pruebas (spec 002): ficha limpia + IA reactivada + etapa
        al inicio en el CRM. Solo lo dispara el comando /reset de la allowlist."""
        resp = await self._request(
            "POST", "/api/bot/reset", json={"conversationId": conversation_id}
        )
        if resp.status_code != 200:
            raise CrmError(f"reset devolvió {resp.status_code}")

    async def get_media(self, media_id: str) -> tuple[bytes, str]:
        """Descarga un binario de Meta A TRAVÉS del CRM (el token vive allá).

        Devuelve (bytes, mime). Timeout amplio: los adjuntos pueden pesar.
        """
        limit = 16 * 1024 * 1024
        try:
            async with self._http.stream("GET", f"{self.media_path}{media_id}", timeout=30.0) as resp:
                if resp.status_code != 200:
                    raise CrmError(f"media devolvió {resp.status_code}")
                data = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise CrmError("media exceeds 16 MB")
                    data.extend(chunk)
                return bytes(data), resp.headers.get("content-type") or "application/octet-stream"
        except httpx.HTTPError as exc:
            raise CrmUnreachable("error de red descargando media") from exc

    async def aclose(self) -> None:
        await self._http.aclose()
