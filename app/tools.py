"""Herramientas del LLM: update_ficha, move_stage, propose_slots, book_session, route_out, handoff.

Solo se reserva lo que se ofreció, y **quien manda sobre eso es el CRM**:
Vocero guarda la oferta contra la conversación y rechaza cualquier otro
instante. La tabla `offered_slots` de Nea es un ESPEJO de esa oferta, no una
segunda fuente de verdad: sirve para etiquetar con el día en palabras y para
frenar una alucinación antes de gastar un viaje de red. Si el CRM dice que un
horario no se ofreció, el espejo está viejo y se resincroniza con lo que él
mande.

Un fallo del CRM dentro de una tool regresa `{"ok": false, ...}` al LLM —
nunca tumba el turno.
"""
from __future__ import annotations

import copy
import logging
import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.crm import (
    AgendaUnavailable,
    CrmConflict,
    CrmError,
    SlotNotOffered,
    SlotTaken,
)
from app.dias import nombra_un_dia
from app.profile import BusinessProfile
from app.stall import FICHA_CIERRE
from app.state import AppContext, Conversation, OfferedSlot

logger = logging.getLogger("nea.tools")

# Cuántos huecos quedan RESERVABLES tras un propose_slots. El agente muestra 3
# a la vez (regla del prompt), pero guardar solo 3 lo dejaba sin nada que
# ofrecer cuando el lead pedía otro día: el catálogo reservable es más ancho
# que el menú que se enseña.
MAX_OFFERED = 12
# Con `fecha`, el CRM ofrece TODAS las horas de ese día (hasta 24). El espejo
# tiene que guardarlas todas: si guardara 12, Nea rechazaría por su cuenta la
# hora 13 que el CRM sí ofreció.
MAX_OFFERED_DIA = 24
# Reparto pedido al CRM: hasta 3 huecos por día, en 5 días distintos.
OFFER_PER_DAY = 3
OFFER_DAYS = 5

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "update_ficha",
            "description": (
                "Guarda o actualiza la ficha del lead en el CRM (merge: solo los "
                "campos que mandes). Llámala en cuanto descubras un dato nuevo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "rubro": {"type": "string"},
                    "rol": {
                        "type": "string",
                        "description": "dueno | hijo_del_dueno | empleado | otro",
                    },
                    "tamano_aprox": {"type": "string"},
                    "sistemas": {"type": "string"},
                    "dolor_principal": {"type": "string"},
                    "geo": {"type": "string"},
                    "calificado": {"type": "boolean"},
                    "resultado": {
                        "type": "string",
                        "description": "agendo | dio_diy | handoff | sin_respuesta",
                    },
                    "notas": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_slots",
            "description": (
                "Consulta la disponibilidad real de la agenda del negocio. Sin "
                "fecha te regresa un REPARTO: unas horas de cada uno de los "
                "próximos días, con su día en palabras (hoy/mañana/nombre del "
                "día). Con fecha te regresa TODAS las horas libres de ese día, "
                "o por qué no hay (cerrado, lleno, aún sin agenda). Si el lead "
                "pide un día u hora que no viene en el reparto, consúltalo con "
                "fecha antes de contestar. SOLO los horarios de la última "
                "consulta con resultados serán reservables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profesional": {
                        "type": "string",
                        "description": (
                            "Opcional, solo si el negocio tiene PROFESIONALES "
                            "en el contexto: el nombre de con quién quiere el "
                            "lead. Sin él te doy los horarios de todos, cada "
                            "uno dice con quién es."
                        ),
                    },
                    "fecha": {
                        "type": "string",
                        "description": (
                            "Opcional, y SOLO si el lead nombró un día (\"el "
                            "jueves\", \"mañana\", \"el 20\"). En AAAA-MM-DD, "
                            "calculado con la fecha de hoy del contexto (\"el "
                            "jueves de la próxima semana\" → su fecha). Si solo "
                            "pregunta cuándo se puede, va SIN fecha: el reparto "
                            "ya empieza hoy."
                        ),
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_session",
            "description": (
                "Reserva la cita en uno de los horarios previamente ofrecidos. "
                "start_utc debe ser EXACTAMENTE el start_utc de un slot ofrecido "
                "en esta conversación. Llámala SOLO después de haber nombrado el "
                "día completo y de que el lead lo aceptara sin ambigüedad."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del slot elegido, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": (
                            "Lo que el lead escribió para aceptar ESE día concreto. "
                            "Si no puedes citarlo, todavía no confirmó: pregunta "
                            "en vez de reservar."
                        ),
                    },
                },
                "required": ["start_utc", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_session",
            "description": (
                "Mueve la cita YA agendada del lead a otro horario ofrecido. "
                "Mismo protocolo que book_session: primero propose_slots, luego "
                "confirmas el día completo, y hasta entonces mueves."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del nuevo slot, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": "Lo que el lead escribió para aceptar ESE día",
                    },
                },
                "required": ["start_utc", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "route_out",
            "description": (
                "Marca al lead como no calificado (hoy). Después despídete con "
                "honestidad, compartiendo los recursos alternativos del negocio "
                "si existen, puerta abierta."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff",
            "description": (
                "Pasa la conversación a un humano del negocio y pausa la IA. Tu "
                "mensaje de despedida se envía ANTES de la pausa — salvo en el "
                "handoff por hostilidad, donde cierras sobrio sin anunciarlo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Motivo breve (p.ej. 'pidió humano', 'duda fuera del conocimiento')",
                    }
                },
            },
        },
    },
]


# 038 — Mover al lead de etapa. No va en TOOL_SCHEMAS: solo existe cuando el
# contexto del turno trae `lead.nextStages` con algo (un CRM sin
# `POST /api/bot/stage`, como cloud o un raíz anterior, no manda la llave), y
# así el modelo no puede pedir una etapa que el CRM no le dio.
MOVE_STAGE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "move_stage",
        "description": (
            "Avanza al lead en el pipeline del negocio. Llámala en el MISMO "
            "turno en que contestas (junto con tus otras herramientas) en "
            "cuanto el lead dijo qué necesita o para qué lo quiere, o pidió "
            "avanzar: precio, contratar, empezar, agendar o una cita. No la "
            "llames por un saludo, un «ok» ni una duda suelta sin intención. "
            "Solo a una de las etapas que el contexto dice que puedes usar: la "
            "que por su nombre mejor describa dónde va el lead. Es interno: no "
            "se lo anuncies al lead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "etapa": {
                    "type": "string",
                    "description": "Nombre de la etapa, tal cual aparece en el contexto",
                }
            },
            "required": ["etapa"],
        },
    },
}


def profesionales_del_contexto(context: dict[str, Any] | None) -> list[dict[str, str]]:
    """vocero-cloud 233: los profesionales de `booking.agendas`; vacía con una sola agenda."""
    booking = (context or {}).get("booking")
    crudas = booking.get("agendas") if isinstance(booking, dict) else None
    if not isinstance(crudas, list):
        return []
    out: list[dict[str, str]] = []
    for a in crudas:
        if not isinstance(a, dict):
            continue
        id_, name = a.get("id"), a.get("name")
        if isinstance(id_, str) and id_ and isinstance(name, str) and name.strip():
            desc = a.get("description")
            out.append({"id": id_, "name": name.strip(), "description": desc.strip() if isinstance(desc, str) else ""})
    return out


# vocerocrm-cloud 243 — Fuentes de consulta: el catálogo o la lista de precios
# del negocio, que no cabe en el conocimiento. El CRM las manda en
# `sources` del contexto (solo las encendidas); sin ellas la herramienta no
# existe y el turno es el de siempre.
MAX_CONSULTAS_FUENTE = 3


def fuentes_del_contexto(context: dict[str, Any] | None) -> list[dict[str, str]]:
    """`sources` del contexto: `[{id, name, whenToUse, ifNotFound}]`."""
    crudas = (context or {}).get("sources")
    if not isinstance(crudas, list):
        return []
    out: list[dict[str, str]] = []
    for f in crudas:
        if not isinstance(f, dict):
            continue
        id_, name = f.get("id"), f.get("name")
        if not (isinstance(id_, str) and id_ and isinstance(name, str) and name.strip()):
            continue
        cuando = f.get("whenToUse")
        si_no = f.get("ifNotFound")
        out.append(
            {
                "id": id_,
                "name": name.strip(),
                "whenToUse": cuando.strip() if isinstance(cuando, str) else "",
                "ifNotFound": si_no if si_no in ("say", "handoff") else "say",
            }
        )
    return out


def schema_consultar_fuente(fuentes: list[dict[str, str]]) -> dict[str, Any]:
    lista = "\n".join(
        f"- {f['id']}: {f['name']}" + (f" — {f['whenToUse']}" if f["whenToUse"] else "")
        for f in fuentes
    )
    return {
        "type": "function",
        "function": {
            "name": "consultar_fuente",
            "description": (
                "Busca en una fuente de consulta del negocio (su catálogo, lista "
                "de precios o existencias) y devuelve lo que encontró. Úsala ANTES "
                "de contestar si el cliente pregunta si tienen algo, su precio o "
                "sus datos y la fuente lo cubre: lo que no está en la fuente no lo "
                "afirmes. Fuentes:\n" + lista
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fuente": {
                        "type": "string",
                        "enum": [f["id"] for f in fuentes],
                        "description": "El id de la fuente",
                    },
                    "consulta": {
                        "type": "string",
                        "description": (
                            "SOLO el nombre, modelo o código de lo que pide, como "
                            "aparecería en la fuente: sin «tienen», «precio de» ni "
                            "saludos. Si la fuente está en otro idioma (p. ej. "
                            "nombres de juegos en inglés), tradúcelo: «pokemon "
                            "amarillo» → «pokemon yellow». Respeta los números: "
                            "«metal slug 6»."
                        ),
                    },
                },
                "required": ["fuente", "consulta"],
            },
        },
    }


def con_consultar_fuente(
    schemas: list[dict[str, Any]], fuentes: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """El catálogo del turno más `consultar_fuente` si el negocio tiene fuentes."""
    return schemas + [schema_consultar_fuente(fuentes)] if fuentes else schemas


# vocerocrm-cloud 248 — Documentos que manda el agente. El CRM pone el tope de
# verdad (2 por despacho); este evita gastar llamadas que va a rechazar.
MAX_DOCUMENTOS_POR_TURNO = 2


def documentos_del_contexto(context: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`documents` del contexto: `[{id, name, whenToUse, departures}]`."""
    crudos = (context or {}).get("documents")
    if not isinstance(crudos, list):
        return []
    out: list[dict[str, Any]] = []
    for d in crudos:
        if not isinstance(d, dict):
            continue
        id_, name = d.get("id"), d.get("name")
        if not (isinstance(id_, str) and id_ and isinstance(name, str) and name.strip()):
            continue
        cuando = d.get("whenToUse")
        salidas = d.get("departures")
        out.append(
            {
                "id": id_,
                "name": name.strip(),
                "whenToUse": cuando.strip() if isinstance(cuando, str) else "",
                "departures": [x for x in salidas if isinstance(x, str) and x.strip()][:10]
                if isinstance(salidas, list)
                else [],
            }
        )
    return out


def schema_enviar_documento(documentos: list[dict[str, Any]]) -> dict[str, Any]:
    lineas = []
    for d in documentos:
        linea = f"- {d['id']}: {d['name']}"
        if d["whenToUse"]:
            linea += f" — {d['whenToUse']}"
        if d["departures"]:
            linea += f" (salidas: {'; '.join(d['departures'])})"
        lineas.append(linea)
    return {
        "type": "function",
        "function": {
            "name": "enviar_documento",
            "description": (
                "Le manda al cliente por WhatsApp un PDF del negocio (folleto, "
                "itinerario, lista de precios). Úsala cuando el cliente pide "
                "información de algo que un documento cubre, según «cuándo "
                "mandarlo». Llámala ANTES de escribir tu respuesta: el PDF sale "
                "primero y tu texto después. Solo si devolvió ok puedes decir en "
                "tu texto que se lo mandaste, sin pegar enlaces. Documentos:\n"
                + "\n".join(lineas)
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "documento": {
                        "type": "string",
                        "enum": [d["id"] for d in documentos],
                        "description": "El id del documento",
                    },
                    "reenviar": {
                        "type": "boolean",
                        "description": (
                            "true solo si el cliente pide que se lo mandes OTRA "
                            "vez (no le llegó, lo perdió)"
                        ),
                    },
                },
                "required": ["documento"],
            },
        },
    }


def con_enviar_documento(
    schemas: list[dict[str, Any]], documentos: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """El catálogo del turno más `enviar_documento` si el negocio tiene documentos."""
    return schemas + [schema_enviar_documento(documentos)] if documentos else schemas


# vocerocrm-cloud 259 — Respuestas rápidas que manda el agente TAL CUAL. El
# texto (y la imagen) los guardó el dueño y los manda el CRM: el modelo nunca
# los ve ni los escribe. El CRM pone el tope de verdad (1 por despacho); este
# evita gastar llamadas que va a rechazar.
MAX_RESPUESTAS_POR_TURNO = 1


def respuestas_del_contexto(context: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`quickReplies` del contexto: `[{id, name, whenToUse, hasImage}]`.

    El texto de la respuesta no viaja (contrato §2.9): si un CRM lo mandara
    igual, aquí se descarta para que no llegue al prompt.
    """
    crudos = (context or {}).get("quickReplies")
    if not isinstance(crudos, list):
        return []
    out: list[dict[str, Any]] = []
    for r in crudos:
        if not isinstance(r, dict):
            continue
        id_, name = r.get("id"), r.get("name")
        if not (isinstance(id_, str) and id_ and isinstance(name, str) and name.strip()):
            continue
        cuando = r.get("whenToUse")
        out.append(
            {
                "id": id_,
                "name": name.strip().lstrip("/"),
                "whenToUse": cuando.strip() if isinstance(cuando, str) else "",
                "hasImage": r.get("hasImage") is True,
            }
        )
    return out


def schema_enviar_respuesta_rapida(respuestas: list[dict[str, Any]]) -> dict[str, Any]:
    lineas = []
    for r in respuestas:
        linea = f"- {r['id']}: {r['name']}"
        if r["whenToUse"]:
            linea += f" — {r['whenToUse']}"
        if r["hasImage"]:
            linea += " (con imagen)"
        lineas.append(linea)
    return {
        "type": "function",
        "function": {
            "name": "enviar_respuesta_rapida",
            "description": (
                "Le manda al cliente una respuesta rápida que guardó el negocio "
                "(por ejemplo los datos para pagar), TAL CUAL: el CRM manda su "
                "texto y su imagen, tú nunca escribes su contenido ni lo "
                "repites. Úsala cuando el momento coincide con «cuándo "
                "enviarla». Llámala ANTES de escribir tu texto del turno: la "
                "respuesta sale primero y tu texto después. Una por turno. "
                "Respuestas:\n" + "\n".join(lineas)
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "respuesta": {
                        "type": "string",
                        "enum": [r["id"] for r in respuestas],
                        "description": "El id de la respuesta rápida",
                    },
                    "reenviar": {
                        "type": "boolean",
                        "description": (
                            "true solo si el cliente pide que se la mandes OTRA "
                            "vez (no le llegó, la perdió)"
                        ),
                    },
                },
                "required": ["respuesta"],
            },
        },
    }


def con_enviar_respuesta_rapida(
    schemas: list[dict[str, Any]], respuestas: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """El catálogo del turno más `enviar_respuesta_rapida` si el negocio tiene respuestas."""
    return schemas + [schema_enviar_respuesta_rapida(respuestas)] if respuestas else schemas


# vocerocrm-cloud 308 — Campos de ficha que define cada negocio. El CRM los
# manda en `fichaFields` del contexto (`[{key, label, hint}]`, hasta 12) y Nea
# los guarda con el `update_ficha` de siempre, con `key` como nombre del
# argumento. Sin ellos la herramienta y el prompt son los de siempre.
MAX_CAMPOS_FICHA = 12
# El CRM descarta sin error una clave de ficha de más de 60 caracteres
# (`normalizeFicha`): ofrecerla dejaría al modelo creyendo que la guardó.
MAX_CLAVE_CAMPO = 60
MAX_ETIQUETA_CAMPO = 80
MAX_PISTA_CAMPO = 200
_CLAVE_DE_CAMPO = re.compile(r"[a-z0-9_]+")


def _claves_fijas_de_ficha() -> frozenset[str]:
    ficha = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "update_ficha")
    return frozenset(ficha["function"]["parameters"]["properties"]) | {FICHA_CIERRE}


# Las claves de ficha que ya significan algo: las fijas de `update_ficha`
# (`calificado` dispara la conversión en el CRM, `resultado` la escriben
# book_session y route_out) y la del candado de cierre. Un campo del negocio
# con una de ellas pisaría esas escrituras.
CLAVES_FIJAS_FICHA = _claves_fijas_de_ficha()


def _una_linea(valor: Any, tope: int) -> str:
    """Texto en una sola línea y acotado: un salto no abre otra sección del prompt."""
    if not isinstance(valor, str):
        return ""
    plano = " ".join(valor.split())
    return plano if len(plano) <= tope else plano[:tope].rstrip() + "…"


def campos_ficha_del_contexto(context: Any) -> list[dict[str, str]]:
    """`fichaFields` del contexto: `[{key, label, hint}]`, ya limpios.

    Nunca lanza: un contexto raro equivale a no tener campos. Se descarta la
    entrada que no es objeto; la `key` vacía, de más de 60 caracteres o con
    algo más que minúsculas, números y guion bajo; la que choca con una clave
    fija (`CLAVES_FIJAS_FICHA`); la que repite una anterior (gana la primera),
    y todo lo que pase de los primeros 12 campos válidos.
    """
    crudos = context.get("fichaFields") if isinstance(context, dict) else None
    if not isinstance(crudos, list):
        return []
    out: list[dict[str, str]] = []
    vistas: set[str] = set()
    for c in crudos:
        if len(out) >= MAX_CAMPOS_FICHA:
            break
        if not isinstance(c, dict):
            continue
        key = c.get("key")
        if not (
            isinstance(key, str)
            and len(key) <= MAX_CLAVE_CAMPO
            and _CLAVE_DE_CAMPO.fullmatch(key)
        ):
            continue
        if key in CLAVES_FIJAS_FICHA or key in vistas:
            continue
        vistas.add(key)
        out.append(
            {
                "key": key,
                "label": _una_linea(c.get("label"), MAX_ETIQUETA_CAMPO) or key,
                "hint": _una_linea(c.get("hint"), MAX_PISTA_CAMPO),
            }
        )
    return out


def con_campos_de_ficha(
    schemas: list[dict[str, Any]], campos: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """El catálogo del turno con los campos del negocio dentro de `update_ficha`.

    Sin campos regresa la MISMA lista, sin tocar. Con campos copia solo
    `update_ficha`: `TOOL_SCHEMAS` es global y lo comparten todos los
    negocios, y mutarlo dejaría los campos de uno en el turno del siguiente.
    Ninguno va en `required`: un campo obligatorio es una pregunta que el
    modelo le va a hacer al lead. Con `update_ficha` apagada no hay dónde
    ponerlos y el catálogo queda igual.
    """
    if not campos:
        return schemas
    out: list[dict[str, Any]] = []
    for tool in schemas:
        if tool.get("function", {}).get("name") == "update_ficha":
            tool = copy.deepcopy(tool)
            props = tool["function"]["parameters"]["properties"]
            for c in campos:
                props[c["key"]] = {
                    "type": "string",
                    "description": f"{c['label']}: {c['hint']}" if c["hint"] else c["label"],
                }
        out.append(tool)
    return out


def _sin_acentos(texto: str) -> str:
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFD", texto.casefold()) if unicodedata.category(c) != "Mn"
    )


def resolver_profesional(valor: Any, profesionales: list[dict[str, str]]) -> dict[str, str] | None:
    """El profesional que pidió el modelo, por id o por nombre («Dra. Pérez», «perez»)."""
    if not isinstance(valor, str) or not valor.strip():
        return None
    v = valor.strip()
    for p in profesionales:
        if p["id"] == v:
            return p
    buscado = _sin_acentos(v).replace(".", "").strip()
    exactos = [p for p in profesionales if _sin_acentos(p["name"]).replace(".", "").strip() == buscado]
    if len(exactos) == 1:
        return exactos[0]
    parciales = [p for p in profesionales if buscado and buscado in _sin_acentos(p["name"]).replace(".", "")]
    return parciales[0] if len(parciales) == 1 else None


def etapas_siguientes(context: dict[str, Any] | None) -> list[str]:
    """Los nombres de `lead.nextStages` del contexto (038); vacía si no vienen."""
    lead = (context or {}).get("lead") or {}
    crudas = lead.get("nextStages")
    if not isinstance(crudas, list):
        return []
    return [
        e["name"].strip()
        for e in crudas
        if isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"].strip()
    ]


def con_mover_etapa(schemas: list[dict[str, Any]], etapas: list[str]) -> list[dict[str, Any]]:
    """El catálogo del turno más `move_stage` si hay a dónde mover."""
    return schemas + [MOVE_STAGE_SCHEMA] if etapas else schemas


# Recordatorios de la cita: SOLO los manda la agenda v2 de Vocero Cloud. El
# CRM raíz no tiene recordatorios, y con este campo obligatorio en su
# book_session el modelo, para llenarlo, le preguntaba al lead «¿te mando un
# recordatorio antes de la sesión?» — una promesa que nadie iba a cumplir
# (e2e contra raíz, escenario 4). Sin la capacidad, el campo no existe.
RECORDATORIOS_ACEPTADOS = {
    "type": "boolean",
    "description": (
        "true SOLO si el lead autorizó explícitamente recibir "
        "recordatorios de ESTA cita. Reservar o confirmar el "
        "horario no implica permiso. Si no lo dijo o lo rechazó, false."
    ),
}

AGENDA_V2_SCHEMAS = [
    {"type": "function", "function": {"name": "list_bookings", "description": "Consulta las citas activas de esta conversación. Solo hace falta si el cliente tiene VARIAS: con una sola, cancel_session y reschedule_session la toman solas. Nunca inventes una selección.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "cancel_session", "description": "Cancela la cita del cliente cuando pide cancelarla y te CONFIRMA que sí (confirmation=true). Si tiene una sola cita no necesitas selection_token; si tiene varias, usa el de list_bookings de la que eligió.", "parameters": {"type": "object", "properties": {"selection_token": {"type": "string", "description": "Solo si tiene varias citas: el de list_bookings de la que eligió"}, "confirmation": {"type": "boolean", "description": "true solo si el cliente confirmó que quiere cancelar"}}, "required": ["confirmation"]}}},
]

# CTI 27-nov: «quiero mover mi cita» acabó en una cita NUEVA. Reservar con una
# cita ya por delante la MUEVE; solo con este campo se crea otra de más.
CITA_ADICIONAL = {
    "type": "boolean",
    "description": (
        "true SOLO si el cliente pidió OTRA cita además de la que ya tiene "
        "(p. ej. para otra persona). Si quiere cambiar o mover su cita, NO: "
        "usa reschedule_session."
    ),
}

# Herramientas que solo tienen sentido si el CRM agenda.
AGENDA_TOOLS = frozenset({"propose_slots", "book_session", "reschedule_session"})

# 034 — De qué clave del catálogo del CRM es cada herramienta. Una que no esté
# aquí no se puede apagar desde el CRM.
CLAVE_DE_HERRAMIENTA = {
    "update_ficha": "ficha",
    "move_stage": "etapa",
    "propose_slots": "agendar",
    "book_session": "agendar",
    "list_bookings": "agendar",
    "cancel_session": "agendar",
    "coordination_consent": "agendar",
    "reschedule_session": "reprogramar",
    "route_out": "salida",
    "handoff": "escalar",
}


def solo_encendidas(schemas: list[dict[str, Any]], profile: Any) -> list[dict[str, Any]]:
    """Las herramientas que el perfil deja encendidas (034)."""
    permite = getattr(profile, "permite", None)
    if not callable(permite):
        return schemas
    return [
        t
        for t in schemas
        if permite(CLAVE_DE_HERRAMIENTA.get(t.get("function", {}).get("name", ""), "escalar"))
    ]


def tool_schemas(agenda_enabled: bool = True, agenda_v2: bool = False, coordination: bool = False) -> list[dict[str, Any]]:
    """El catálogo que se le ofrece al modelo en ESTE turno.

    Contra un CRM sin agenda no se le enseñan las herramientas de agendar: si
    se le enseñan, las llama, fallan todas y el lead recibe evasivas en vez de
    un handoff limpio. Que no exista la herramienta es más claro que pedirle al
    prompt que se acuerde de no usarla.
    """
    if agenda_enabled:
        if agenda_v2:
            import copy
            schemas = copy.deepcopy(TOOL_SCHEMAS)
            for tool in schemas:
                if tool["function"]["name"] == "book_session":
                    params = tool["function"]["parameters"]
                    params["properties"]["recordatorios_aceptados"] = dict(RECORDATORIOS_ACEPTADOS)
                    params["required"].append("recordatorios_aceptados")
                    params["properties"]["cita_adicional"] = dict(CITA_ADICIONAL)
                if tool["function"]["name"] == "reschedule_session":
                    params = tool["function"]["parameters"]
                    # Opcional: con UNA cita se toma sola. Obligatorio, el
                    # modelo se saltaba list_bookings y reservaba otra (CTI).
                    params["properties"]["selection_token"] = {"type": "string", "description": "Solo si el cliente tiene VARIAS citas: el token de list_bookings de la que eligió. Con una sola, omítelo"}
            return schemas + AGENDA_V2_SCHEMAS + ([{"type": "function", "function": {"name": "coordination_consent", "description": "Registra consentimiento EXPLÍCITO para un único recordatorio de coordinación tras 24 horas sin reservar. Nunca deduzcas consentimiento por pedir una cita. consent=false si rechaza seguimiento. Solo tras ofrecer horarios.", "parameters": {"type": "object", "properties": {"consent": {"type": "boolean"}}, "required": ["consent"]}}}] if coordination else [])
        return TOOL_SCHEMAS
    return [
        t
        for t in TOOL_SCHEMAS
        if t.get("function", {}).get("name") not in AGENDA_TOOLS
    ]


def _meeting(result: dict[str, Any]) -> tuple[str | None, bool]:
    """Enlace de la reunión y si el CRM lo dejó pendiente.

    Vocero devuelve `meetingLink` desde que la entrega de la reunión es un
    conector (puede ser Zoom, Google Meet o la sala fija del negocio); antes
    era `zoomJoinUrl`, y ese nombre se sigue aceptando para no romper un CRM
    viejo. Leer solo el viejo hacía que el enlace llegara SIEMPRE vacío contra
    un Vocero actual: la cita se creaba bien y el lead se quedaba sin por dónde
    entrar.

    `linkPending` es lo que evita prometer de más: la cita existe pero el
    proveedor todavía no entregó el enlace, así que se confirma la cita y se
    dice que el enlace llega en un momento.
    """
    link = result.get("meetingLink") or result.get("zoomJoinUrl")
    pending = bool(result.get("linkPending"))
    return (str(link) if link else None), pending


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _label_of(raw: dict[str, Any], start: datetime) -> str:
    """Etiqueta con el día en palabras: "hoy viernes 7 de agosto, 10:30".

    La corta del CRM ("vie 7 ago, 10:30") se presta a que el lead entienda
    otro día: basta que conteste "10:30, de mañana" a una oferta de HOY para
    agendar mal. Si el CRM no manda `dayLabel` (respuestas sin reparto, p. ej.
    las alternativas de un slot_taken), se cae a la corta.
    """
    day_label = str(raw.get("dayLabel") or "").strip()
    time = str(raw.get("time") or "").strip()
    if day_label and time:
        # vocero-cloud 233: con varios profesionales, el horario dice con
        # quién es. Sin esto el lead acepta «el martes a las 10» sin saber
        # con quién, y se presenta a otra consulta.
        agenda = raw.get("agenda")
        nombre = agenda.get("name") if isinstance(agenda, dict) else None
        con = f" con {nombre.strip()}" if isinstance(nombre, str) and nombre.strip() else ""
        return f"{day_label}, {time}{con}"
    return str(raw.get("label") or _iso_z(start))


def _fecha_pedida(value: Any) -> str | None:
    """AAAA-MM-DD válida, o None. El modelo a veces manda "jueves" o "17/09"."""
    texto = str(value or "").strip()
    try:
        return date.fromisoformat(texto).isoformat() if len(texto) == 10 else None
    except ValueError:
        return None


def _cobertura(query: dict[str, Any] | None) -> dict[str, Any]:
    """Qué decirle al modelo de lo que NO viene en el reparto.

    Antes se le decía "esta es TODA la agenda: los días que no aparecen NO
    tienen agenda". No era cierto —el reparto son unas horas de unos cuantos
    días— y en Tobaxis sonó así: "la próxima semana jueves o viernes ya no
    tienen agenda" (no se habían consultado) y "el jueves a las 11 no hay"
    (solo veía las 3 primeras horas del día).
    """
    base = (
        "Ofrécele máximo 3, con su etiqueta tal cual (día incluido), los que "
        "embonen con lo que pidió. Esta lista es un REPARTO, no toda la agenda: "
        "si pide un día u hora que no ves aquí, llama propose_slots con "
        "fecha=AAAA-MM-DD ANTES de contestarle. Nunca digas que un día u hora "
        "no tiene agenda sin haber consultado ese día."
    )
    if not query:
        return {"instrucciones": base}
    out: dict[str, Any] = {"instrucciones": base}
    if query.get("coveredUntil"):
        out["revisado_hasta"] = query["coveredUntil"]
        out["instrucciones"] += (
            f" Los días posteriores al {query['coveredUntil']} NO se revisaron."
        )
    if query.get("perDay"):
        out["instrucciones"] += (
            f" De cada día solo ves hasta {query['perDay']} horas; puede haber más."
        )
    if query.get("horizonEnd"):
        out["se_agenda_hasta"] = query["horizonEnd"]
    return out


def _slots_from_payload(
    conversation_id: int,
    raw_slots: list[dict[str, Any]],
    limit: int = MAX_OFFERED,
) -> list[OfferedSlot]:
    """Convierte slots del CRM ({startUtc,endUtc,label}) a OfferedSlot, tolerante."""
    out: list[OfferedSlot] = []
    for raw in raw_slots[:limit]:
        start = _parse_utc(str(raw.get("startUtc") or ""))
        if start is None:
            continue
        end = _parse_utc(str(raw.get("endUtc") or "")) if raw.get("endUtc") else None
        out.append(
            OfferedSlot(
                conversation_id=conversation_id,
                start_utc=start,
                end_utc=end,
                label=_label_of(raw, start),
            )
        )
    return out


def _zona_del_negocio(ctx: AppContext) -> ZoneInfo:
    """La zona de AGENT_TIMEZONE, o CDMX si no es válida.

    Es el respaldo: el turno le pasa a `ToolRuntime` la zona que el CRM manda
    para ese negocio (`zona_del_negocio`, app/prompt.py).
    """
    try:
        return ZoneInfo(getattr(ctx.settings, "agent_timezone", "") or "America/Mexico_City")
    except Exception:
        return ZoneInfo("America/Mexico_City")


def _slots_for_llm(slots: list[OfferedSlot]) -> list[dict[str, str]]:
    return [{"start_utc": _iso_z(s.start_utc), "label": s.label} for s in slots]


class ToolRuntime:
    """Ejecuta las tool-calls de UN turno y acumula sus efectos."""

    def __init__(
        self,
        ctx: AppContext,
        conv: Conversation,
        crm_conversation_id: str,
        profile: BusinessProfile | None = None,
        tz: ZoneInfo | None = None,
        conversacion_reciente: str | None = None,
        etapas: list[str] | None = None,
        profesionales: list[dict[str, str]] | None = None,
        fuentes: list[dict[str, str]] | None = None,
        documentos: list[dict[str, Any]] | None = None,
        respuestas: list[dict[str, Any]] | None = None,
        campos_ficha: list[dict[str, str]] | None = None,
    ) -> None:
        self._ctx = ctx
        # vocerocrm-cloud 308 — los campos de ficha del negocio que suma
        # `update_ficha` en este turno (`fichaFields` del contexto). Guardarlos
        # es el `_update_ficha` de siempre: no cambia.
        self.campos_ficha: list[dict[str, str]] = list(campos_ficha or [])
        # vocerocrm-cloud 259 — qué respuestas rápidas puede mandar tal cual
        # (`quickReplies` del contexto).
        self.respuestas: list[dict[str, Any]] = list(respuestas or [])
        self.respuestas_enviadas: list[str] = []
        # vocerocrm-cloud 248 — qué PDFs puede mandar (`documents` del contexto).
        self.documentos: list[dict[str, Any]] = list(documentos or [])
        self.documentos_enviados: list[str] = []
        # vocerocrm-cloud 243 — dónde puede buscar (`sources` del contexto).
        self.fuentes: list[dict[str, str]] = list(fuentes or [])
        self.consultas_fuente = 0
        # Una consulta sin resultado con «si no encuentra: pasar al equipo»
        # (o una fuente que no respondió) deja aquí el traspaso pendiente;
        # otra consulta que sí encuentra lo quita. turn.py lo vuelve handoff
        # si el modelo no lo hizo: esa regla es del dueño, no del modelo.
        self.fuente_pide_equipo: str | None = None
        # vocero-cloud 233 — con quién se puede agendar (`booking.agendas`).
        self.profesionales: list[dict[str, str]] = list(profesionales or [])
        # 038 — A qué etapas puede mover al lead (`lead.nextStages`).
        self.etapas: list[str] = list(etapas or [])
        # Lo último que se dijo en la conversación (app/dias.py). None ⇒ no
        # se sabe, y la fecha del modelo pasa sin revisar.
        self._conversacion_reciente = conversacion_reciente
        self._conv = conv
        self._crm_conv_id = crm_conversation_id
        self._profile = profile or BusinessProfile()
        self._tz = tz or _zona_del_negocio(ctx)
        # Efectos observables por turn.py:
        self.handoff_reason: str | None = None  # se ejecuta DESPUÉS de la despedida
        self.booked = False
        self.booking_confirmation: dict[str, Any] | None = None
        self.routed_out = False
        self.proposed = False
        self.etapa_movida: str | None = None

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "coordination_consent" and getattr(self._ctx.crm, "supports_coordination", False):
                if not isinstance(args.get("consent"), bool):
                    return {"ok": False, "error": "explicit_consent_required"}
                return await self._ctx.crm.set_coordination_consent(self._crm_conv_id, args["consent"])
            if name == "list_bookings" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                return {"ok": True, "bookings": await self._ctx.crm.list_bookings(self._crm_conv_id)}
            if name == "cancel_session" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                return await self._cancel_session(args)
            if name == "update_ficha":
                return await self._update_ficha(args)
            if name == "move_stage":
                return await self._move_stage(args)
            if name == "propose_slots":
                return await self._propose_slots(args)
            if name == "book_session":
                return await self._book_session(args)
            if name == "reschedule_session":
                return await self._reschedule_session(args)
            if name == "route_out":
                return await self._route_out()
            if name == "handoff":
                return self._handoff(args)
            if name == "consultar_fuente" and self.fuentes:
                return await self._consultar_fuente(args)
            if name == "enviar_documento" and self.documentos:
                return await self._enviar_documento(args)
            if name == "enviar_respuesta_rapida" and self.respuestas:
                return await self._enviar_respuesta_rapida(args)
            logger.warning("tools: herramienta desconocida %r", name)
            return {"ok": False, "error": f"herramienta desconocida: {name}"}
        except CrmError as exc:
            logger.warning("tools: %s falló contra el CRM: %s", name, exc)
            return {
                "ok": False,
                "error": "crm_error",
                "detalle": "no pude completar la acción; continúa la conversación o haz handoff",
            }

    async def _update_ficha(self, args: dict[str, Any]) -> dict[str, Any]:
        # Tolera el drift del LLM: manda lo que haya, el CRM normaliza flojo.
        ficha = {k: v for k, v in args.items() if v is not None}
        if not ficha:
            return {"ok": True, "nota": "sin campos nuevos"}
        await self._ctx.crm.put_ficha(self._crm_conv_id, ficha)
        return {"ok": True}

    async def _move_stage(self, args: dict[str, Any]) -> dict[str, Any]:
        etapa = str(args.get("etapa") or "").strip()
        if not etapa:
            return {"ok": False, "error": "falta_etapa", "etapas": self.etapas}
        try:
            data = await self._ctx.crm.move_stage(self._crm_conv_id, etapa)
        except CrmConflict as exc:
            # El CRM manda la regla (solo hacia adelante, herramienta
            # encendida): su mensaje dice a dónde sí, y con eso se corrige.
            error = exc.payload.get("error")
            detalle = error.get("message") if isinstance(error, dict) else None
            return {"ok": False, "error": exc.code, "detalle": detalle or "no se movió"}
        movida = ((data or {}).get("lead") or {}).get("stageName") or etapa
        self.etapa_movida = movida
        return {"ok": True, "etapa": movida, "nota": "hecho; no se lo anuncies al lead"}

    async def _propose_slots(self, args: dict[str, Any]) -> dict[str, Any]:
        fecha = _fecha_pedida(args.get("fecha"))
        if args.get("fecha") and fecha is None:
            return {
                "ok": False,
                "error": "fecha_invalida",
                "detalle": "fecha va como AAAA-MM-DD (p. ej. 2026-09-17); vuelve a llamar",
            }
        profesional = resolver_profesional(args.get("profesional"), self.profesionales)
        if args.get("profesional") and self.profesionales and profesional is None:
            return {
                "ok": False,
                "error": "profesional_desconocido",
                "detalle": "usa el nombre o el id de uno de estos, o llama sin profesional para ver a todos",
                "profesionales": [{"id": p["id"], "nombre": p["name"]} for p in self.profesionales],
            }
        fecha_ignorada: str | None = None
        if (
            fecha
            and self._conversacion_reciente is not None
            and not nombra_un_dia(self._conversacion_reciente)
        ):
            # Nadie nombró un día: el reparto empieza hoy. Ver app/dias.py.
            logger.info(
                "tools: propose_slots con fecha=%s sin que el lead nombrara un "
                "día — consulto el reparto",
                fecha,
            )
            fecha_ignorada, fecha = fecha, None
        # La conversación va SIEMPRE: es contra ella que el CRM registra la
        # oferta, y sin ella no hay nada reservable después.
        try:
            consulta = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
                **({"agenda_id": profesional["id"]} if profesional else {}),
            )
        except AgendaUnavailable:
            return self._sin_agenda()
        query = consulta.get("query") if isinstance(consulta.get("query"), dict) else None
        if fecha:
            return await self._huecos_del_dia(fecha, consulta["slots"], query)

        slots = _slots_from_payload(self._conv.id, consulta["slots"])
        if not slots:
            return {
                "ok": False,
                "error": "sin_disponibilidad",
                "detalle": "no hay horarios abiertos; ofrece handoff para coordinar directo",
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        resultado = {
            "ok": True,
            "slots": _slots_for_llm(slots),
            "dias_con_agenda": sorted(
                {s.label.rsplit(",", 1)[0].strip() for s in slots}
            ),
            **_cobertura(query),
        }
        if fecha_ignorada:
            resultado["fecha_no_consultada"] = fecha_ignorada
            resultado["instrucciones"] = (
                f"No consulté el {fecha_ignorada}: el lead no pidió un día. Este "
                "es el reparto desde HOY. Ofrécele los más próximos, empezando "
                "por hoy si hay. " + resultado["instrucciones"]
            )
        return resultado

    async def _huecos_del_dia(
        self, fecha: str, raw: list[dict[str, Any]], query: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Un día concreto: todas sus horas, o por qué no hay ninguna.

        Un CRM que no conoce `date` la ignora y devuelve el reparto de
        siempre; eso se nota porque no regresa `query.date`. Entonces el día
        NO se consultó, y decirle al lead "ese día no hay" sería mentirle.
        """
        if not query or query.get("date") != fecha:
            return await self._dia_no_consultado(fecha, raw)
        status = query.get("status")
        slots = _slots_from_payload(self._conv.id, raw, limit=MAX_OFFERED_DIA)
        if status == "available" and slots:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in slots]
            await self._ctx.store.replace_offered_slots(self._conv.id, slots)
            self.proposed = True
            return {
                "ok": True,
                "fecha": fecha,
                # La lista corta de horas va aparte a propósito: en la
                # autoprueba, con las 11:00 dentro de `slots`, el modelo
                # contestó "a las 11 no tengo espacio". Leer "11:00" en una
                # lista de horas no se presta a esa confusión.
                "horas_libres": horas,
                "slots": _slots_for_llm(slots),
                "instrucciones": (
                    f"horas libres del {fecha} (hora del negocio): "
                    f"{', '.join(horas)}. Si la hora que pidió ESTÁ en esa "
                    "lista, SÍ está libre: ofrécesela. Si no está, dilo y "
                    "ofrécele las más cercanas de esa lista, con su etiqueta tal "
                    "cual. Máximo 3. Para reservar usa el start_utc del slot "
                    "(viene en UTC, no se lo digas al lead)."
                ),
            }
        # Sin horas ese día. La oferta anterior se conserva (igual que en el
        # CRM): lo que ya se le ofreció sigue siendo reservable.
        motivo = {
            "closed": f"el {fecha} el negocio no abre",
            "full": f"el {fecha} ya no quedan horarios libres",
            "past": f"el {fecha} ya pasó; confirma qué día quiso decir",
            "beyond_horizon": (
                f"todavía no se abre agenda para el {fecha} (se agenda hasta el "
                f"{query.get('horizonEnd')}). Dilo así — no es que esté lleno — y "
                "ofrécele lo más lejano que sí haya o que te escriba más cerca de la fecha"
            ),
        }.get(str(status), f"el {fecha} no tiene horarios libres")
        return {
            "ok": False,
            "error": "dia_sin_horarios",
            "fecha": fecha,
            "estado": status,
            "detalle": (
                f"{motivo}. Díselo derecho y ofrécele otro día — NUNCA acomodes "
                "su petición en otro día como si fuera lo mismo."
            ),
        }

    async def _dia_no_consultado(
        self, fecha: str, raw: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """El CRM ignoró `fecha` (un raíz de antes de la consulta por día).

        Contestó con el reparto de siempre —unas horas de unos cuantos días—
        y lo registró como la oferta de esta conversación. En el e2e contra
        raíz, con solo las mañanas a la vista, el agente le dijo al lead
        «mañana solo tengo por la mañana»: eso no lo sabe nadie. Se le da lo
        que SÍ ve, dicho como lo que es (una parte), y el espejo queda igual
        que la oferta que el CRM acaba de registrar.
        """
        tz = self._tz
        del_dia: list[OfferedSlot] = []
        otros: list[OfferedSlot] = []
        for crudo in raw[:MAX_OFFERED]:
            convertido = _slots_from_payload(self._conv.id, [crudo])
            if not convertido:
                continue
            slot = convertido[0]
            dia = str(crudo.get("dayIso") or "") or slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
            (del_dia if dia == fecha else otros).append(slot)
        slots = del_dia + otros
        if not slots:
            return {
                "ok": False,
                "error": "consulta_por_dia_no_disponible",
                "fecha": fecha,
                "detalle": (
                    f"No pude revisar el {fecha} y ahora no veo horarios. NO digas "
                    "que ese día no hay agenda ni que está lleno: no lo sabes. "
                    "Ofrécele que el equipo le confirme el horario (handoff)."
                ),
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        if del_dia:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in del_dia]
            visto = (
                f"Del {fecha} veo {', '.join(horas)}, pero son solo ALGUNAS horas: "
                "puede haber más libres ese día que no veo. "
            )
        else:
            horas = []
            visto = (
                f"Del {fecha} no veo ninguna hora en esta lista, y eso NO quiere "
                "decir que no haya. "
            )
        return {
            "ok": True,
            "fecha": fecha,
            "consulta_por_dia": "no_disponible",
            "horas_que_veo_de_ese_dia": horas,
            "slots": _slots_for_llm(slots),
            "instrucciones": (
                f"No pude revisar el {fecha} completo: solo veo unas horas "
                "sueltas de unos cuantos días, NO toda la agenda. "
                + visto
                + "Dile qué horarios SÍ ves (máximo 3, con su etiqueta tal cual; "
                "primero los de ese día) y pregúntale si le acomoda alguno. Si "
                "pidió una hora o una franja que no está en la lista (la tarde, "
                "por ejemplo), NO des a entender que ese día no la hay —ni «solo "
                "hay en la mañana», ni «¿prefieres otro día para la tarde?»—: "
                "ofrécele que el equipo le confirme esa hora (handoff) o revisar "
                "otro día. NUNCA digas que ese día solo hay mañana o tarde, que a "
                "cierta hora no hay, ni que está lleno: no lo sabes."
            ),
        }

    async def _resolve_offered(
        self, args: dict[str, Any], accion: str
    ) -> tuple[OfferedSlot | None, dict[str, Any] | None]:
        """Slot elegido, o el error listo para devolverle al LLM.

        Validación server-side por epoch exacto: solo lo ofrecido es reservable.
        """
        wanted = _parse_utc(str(args.get("start_utc") or ""))
        offered = await self._ctx.store.get_offered_slots(self._conv.id)
        if wanted is None:
            return None, {
                "ok": False,
                "error": "start_utc_invalido",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        chosen = next(
            (
                s
                for s in offered
                if int(s.start_utc.timestamp()) == int(wanted.timestamp())
            ),
            None,
        )
        if chosen is None:
            logger.info(
                "tools: %s rechazado — %s no está entre los ofrecidos",
                accion,
                args.get("start_utc"),
            )
            return None, {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": "solo puedes agendar un horario que ya ofreciste",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        # Deja rastro de sobre qué frase del lead se tomó la decisión: cuando
        # una cita sale mal, esto dice si hubo confirmación o se asumió.
        logger.info(
            "tools: %s a %s (el lead confirmó con: %r)",
            accion,
            chosen.label,
            str(args.get("dia_confirmado") or "")[:120],
        )
        return chosen, None

    def _sin_agenda(self) -> dict[str, Any]:
        """Este CRM no tiene agenda: dejar de prometer citas, no reintentar.

        No es para siempre. La bandera AGENDA se enciende y se apaga en el CRM
        sin avisarle a Nea: se apaga en este turno y en la sonda, que vuelve a
        preguntar cuando vence su TTL (app/agenda.py). Antes se quedaba
        apagada hasta reiniciar el proceso. Solo llega aquí el 404 VACÍO de la
        bandera; el que trae el sobre de error del CRM es un fallo normal de
        la petición (ver `_agenda_apagada` en app/crm.py).
        """
        self._ctx.agenda_enabled = False
        sonda = getattr(self._ctx, "agenda_sonda", None)
        if sonda is not None:
            sonda.marcar_apagada()
        logger.info(
            "tools: el CRM no expone agenda — agendamiento desactivado hasta la próxima sonda"
        )
        return {
            "ok": False,
            "error": "sin_agenda",
            "detalle": (
                "este negocio no agenda por aquí; no ofrezcas horarios ni "
                "prometas cita — resuelve lo que puedas y haz handoff"
            ),
        }

    async def _resync_offer(
        self, exc: SlotNotOffered, accion: str
    ) -> dict[str, Any]:
        """El CRM no reconoce ese horario: su lista manda, la nuestra se tira.

        Pasa cuando el espejo local quedó viejo — por ejemplo si el CRM
        reemplazó la oferta por su cuenta. Antes esto caía en el `except
        CrmError` genérico y el agente solo decía "no pude"; ahora vuelve a
        ofrecer lo que el CRM sí tiene registrado.
        """
        fresh = _slots_from_payload(self._conv.id, exc.slots)
        await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
        logger.info(
            "tools: %s rechazado por el CRM (no ofrecido) — oferta resincronizada a %d",
            accion,
            len(fresh),
        )
        if not fresh:
            return {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": (
                    "el CRM no tiene horarios ofrecidos en esta conversación; "
                    "vuelve a llamar propose_slots antes de agendar"
                ),
            }
        return {
            "ok": False,
            "error": "slot_no_ofrecido",
            "detalle": (
                "ese horario ya no está ofrecido; ofrécele estos, que son los "
                "que el negocio tiene reservados para esta conversación"
            ),
            "slots": _slots_for_llm(fresh),
        }

    async def _elegir_cita(
        self, token: Any, citas: list[dict[str, Any]] | None = None
    ) -> tuple[str | None, dict[str, Any] | None]:
        """El `selectionToken` de la cita a mover o cancelar (agenda v2).

        Con el que mandó el modelo, ese. Sin él, si el cliente tiene UNA sola
        cita por delante, la suya: pedirle al modelo que primero llame
        list_bookings y luego copie un token es justo el paso que se saltaba
        (CTI 27-nov: en vez de mover, reservó otra). Con varias, se le
        devuelven para que pregunte cuál.
        """
        if token:
            return str(token), None
        if citas is None:
            citas = await self._ctx.crm.list_bookings(self._crm_conv_id)
        if len(citas) == 1 and citas[0].get("selectionToken"):
            return str(citas[0]["selectionToken"]), None
        if not citas:
            return None, {"ok": False, "error": "sin_cita", "detalle": "el cliente no tiene ninguna cita por delante"}
        return None, {
            "ok": False,
            "error": "varias_citas",
            "detalle": "tiene varias citas: pregúntale cuál, nombrando día y hora, y vuelve a llamar con su selection_token",
            "citas": [
                {"selection_token": c.get("selectionToken"), "label": c.get("label") or c.get("startUtc")}
                for c in citas
            ],
        }

    async def _cancel_session(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("confirmation") is not True:
            return {
                "ok": False,
                "error": "confirmation_required",
                "detalle": "pregúntale si confirma que quiere cancelar, nombrando día y hora; llama de nuevo con confirmation=true cuando diga que sí",
            }
        token, error = await self._elegir_cita(args.get("selection_token"))
        if error is not None or token is None:
            return error or {"ok": False, "error": "sin_cita"}
        try:
            await self._ctx.crm.cancel_booking(self._crm_conv_id, token, True)
        except CrmConflict as exc:
            if exc.code in ("selection_expired", "stale_booking", "no_booking"):
                return {
                    "ok": False,
                    "error": exc.code,
                    "detalle": "la cita cambió; vuelve a llamar cancel_session (sin selection_token si tiene una sola)",
                }
            raise
        return {
            "ok": True,
            "cancelada": True,
            "instrucciones": "dile que su cita quedó cancelada y ofrécele agendar otra cuando quiera",
        }

    async def _book_session(self, args: dict[str, Any]) -> dict[str, Any]:
        chosen, error = await self._resolve_offered(args, "book_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            consent = args.get("recordatorios_aceptados") is True
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                adicional = args.get("cita_adicional") is True
                try:
                    result = await self._ctx.crm.create_booking(
                        self._crm_conv_id,
                        _iso_z(chosen.start_utc),
                        reminder_consent=consent,
                        **({"additional": True} if adicional else {}),
                    )
                except CrmConflict as exc:
                    if exc.code != "ya_tiene_cita":
                        raise
                    return await self._mover_en_vez_de_reservar(chosen, exc.payload)
            else:
                result = await self._ctx.crm.create_booking(
                    self._crm_conv_id, _iso_z(chosen.start_utc)
                )
        except SlotTaken as exc:
            # El slot se ocupó entre oferta y elección: alternativas frescas.
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "book_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        meeting_url, link_pending = _meeting(result)
        self.booking_confirmation = {
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "link_pending": link_pending,
            "reminder_consent": bool(result.get("reminderConsent", False)),
        }
        try:
            await self._ctx.crm.put_ficha(
                self._crm_conv_id, {"calificado": True, "resultado": "agendo"}
            )
        except CrmError as exc:  # best-effort: la cita ya existe
            logger.warning("tools: no pude actualizar ficha tras booking: %s", exc)
        return {
            "ok": True,
            # La etiqueta del slot ofrecido trae el día en palabras; la del
            # CRM es la corta. Se repite ESTA para que el lead lea el día.
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "enlace_pendiente": link_pending,
            "recordatorios_activados": bool(result.get("reminderConsent", False)),
            "instrucciones": (
                "confirma el día COMPLETO y la hora tal cual dice label, "
                "comparte meeting_url si viene y menciona lo que el negocio "
                "pida para llegar preparado. Si enlace_pendiente es true, la "
                "cita SÍ quedó: di que el enlace le llega por aquí en un "
                "momento, no prometas uno que no tienes"
            ),
        }

    def finalize_reply(self, text: str) -> str:
        """Booking confirmation is authoritative, not left to model wording.

        El enlace se nombra neutro: la reunión la entrega un conector (Zoom,
        Google Meet o la sala fija del negocio) y ninguno de los dos CRM dice
        cuál — `/api/bot/bookings` manda `meetingLink` a secas y
        `/api/brains/agenda/book` tampoco trae el proveedor del enlace (los
        `deliveryStates` del contrato v2 son la sincronización con calendario
        y Zoom, no de dónde es el enlace). Decir "Zoom" a quien le llegó un
        Meet es justo la clase de dato inventado que el agente no dice.
        """
        data = self.booking_confirmation
        if not data:
            return text
        label = data.get("label") or "el horario acordado"
        parts = [f"Listo, tu cita quedó confirmada para {label}."]
        if data.get("meeting_url"):
            parts.append(f"Enlace de la reunión: {data['meeting_url']}")
        elif data.get("link_pending"):
            parts.append("El enlace de la videollamada te llegará por aquí en un momento.")
        if data.get("reminder_consent"):
            parts.append("También quedaron activados los recordatorios que autorizaste.")
        return "\n\n".join(parts)

    async def _mover_en_vez_de_reservar(
        self, chosen: OfferedSlot, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """`book_session` sobre una cita viva: casi siempre es «muévela».

        El CRM no la duplica (409 `ya_tiene_cita`, con las citas y su token).
        Con UNA, se mueve ahí mismo al horario elegido y el modelo confirma
        «quedó movida»: el cliente lo lee y, si de verdad quería otra cita
        además, lo dice. Con varias, se le pregunta cuál.
        """
        citas = [c for c in (payload.get("bookings") or []) if isinstance(c, dict)]
        token, eleccion = await self._elegir_cita(None, citas)
        if eleccion is not None or token is None:
            return {
                **(eleccion or {"ok": False}),
                "error": "ya_tiene_cita",
                "detalle": (
                    "el cliente YA tiene citas: si quiere MOVER una, pregúntale "
                    "cuál y usa reschedule_session con su selection_token; si "
                    "de verdad pidió una cita ADICIONAL, vuelve a llamar "
                    "book_session con cita_adicional=true"
                ),
            }
        logger.info("tools: book_session con cita viva — se mueve en vez de duplicar")
        try:
            result = await self._ctx.crm.reschedule_booking(
                self._crm_conv_id, _iso_z(chosen.start_utc), selection_token=token
            )
        except SlotTaken as exc:
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "reschedule_session")
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        anterior = citas[0].get("label") or citas[0].get("startUtc")
        return {
            "ok": True,
            "movida": True,
            "antes": anterior,
            "label": chosen.label or result.get("label"),
            "meeting_url": _meeting(result)[0],
            "enlace_pendiente": _meeting(result)[1],
            "instrucciones": (
                "ya tenía una cita, así que NO se creó otra: se MOVIÓ. Dile que "
                "su cita de «antes» quedó movida al día COMPLETO y la hora de "
                "label. Si en realidad quería una cita adicional, que te lo diga"
            ),
        }

    async def _reschedule_session(self, args: dict[str, Any]) -> dict[str, Any]:
        chosen, error = await self._resolve_offered(args, "reschedule_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                token, eleccion = await self._elegir_cita(args.get("selection_token"))
                if eleccion is not None or token is None:
                    if (eleccion or {}).get("error") == "sin_cita":
                        return {"ok": False, "error": "sin_cita", "detalle": "el lead no tiene cita por delante; usa book_session"}
                    return eleccion or {"ok": False, "error": "sin_cita"}
                result = await self._ctx.crm.reschedule_booking(self._crm_conv_id, _iso_z(chosen.start_utc), selection_token=token)
            else:
                result = await self._ctx.crm.reschedule_booking(self._crm_conv_id, _iso_z(chosen.start_utc))
        except SlotTaken as exc:
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "reschedule_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": "el lead no tiene cita por delante; usa book_session",
                }
            raise
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        return {
            "ok": True,
            "label": chosen.label or result.get("label"),
            "meeting_url": _meeting(result)[0],
            "enlace_pendiente": _meeting(result)[1],
            "instrucciones": (
                "confirma que quedó movida, con el día COMPLETO y la hora tal "
                "cual dice label; el link de la videollamada sigue siendo el "
                "mismo salvo que aquí venga otro"
            ),
        }

    async def _route_out(self) -> dict[str, Any]:
        # "dio_diy" es el valor del enum `resultado` en el gateway del CRM
        # (006); el nombre de la herramienta es genérico, el cable no cambia.
        await self._ctx.crm.put_ficha(
            self._crm_conv_id, {"calificado": False, "resultado": "dio_diy"}
        )
        self.routed_out = True
        out: dict[str, Any] = {"ok": True}
        if self._profile.resources:
            out["recursos"] = self._profile.resources
            out["instrucciones"] = "comparte estos recursos al despedirte, puerta abierta"
        return out

    async def _consultar_fuente(self, args: dict[str, Any]) -> dict[str, Any]:
        """vocerocrm-cloud 243 — `POST /api/brains/fuentes/buscar`.

        El resultado va con una indicación corta de qué hacer, porque lo que
        se le pide al modelo depende de la regla del dueño (`ifNotFound`).
        Si la fuente no responde, el modelo NO puede decir que algo no
        existe: no lo consultó.
        """
        fuente = next((f for f in self.fuentes if f["id"] == args.get("fuente")), None)
        if fuente is None:
            return {
                "ok": False,
                "error": "fuente_desconocida",
                "fuentes": [f["id"] for f in self.fuentes],
            }
        consulta = str(args.get("consulta") or "").strip()[:200]
        if not consulta:
            return {"ok": False, "error": "consulta_vacia", "detalle": "manda el nombre de lo que pide el cliente"}
        if self.consultas_fuente >= MAX_CONSULTAS_FUENTE:
            return {
                "ok": False,
                "error": "limite_de_consultas",
                "detalle": "ya buscaste varias veces en este turno: contesta con lo que encontraste o pasa al equipo",
            }
        self.consultas_fuente += 1
        buscar = getattr(self._ctx.crm, "buscar_en_fuente", None)
        try:
            if buscar is None:
                raise CrmError("este CRM no tiene fuentes")
            r = await buscar(self._crm_conv_id, fuente["id"], consulta)
        except CrmError as exc:
            logger.warning("consultar_fuente %s: la fuente no respondió: %s", fuente["id"], exc)
            self.fuente_pide_equipo = "modelo"
            return {
                "ok": False,
                "error": "fuente_no_disponible",
                "detalle": (
                    "la fuente no respondió. NO digas que lo tienen ni que no lo "
                    "tienen: dile al cliente con naturalidad que lo confirmas con "
                    "el equipo y llama handoff."
                ),
            }
        if not isinstance(r, dict):
            r = {}
        encontrados = r.get("found")
        if isinstance(encontrados, list) and encontrados:
            self.fuente_pide_equipo = None
            r["indicacion"] = "contesta con estos datos y nada más; no agregues lo que no viene aquí"
        elif fuente["ifNotFound"] == "handoff":
            self.fuente_pide_equipo = "modelo"
            r["indicacion"] = (
                "no apareció en la fuente. Dile al cliente que no lo encontraste "
                "en el catálogo y que lo confirmas con el equipo, y llama handoff. "
                "NO digas que no lo tienen ni que no existe: lo decide el equipo."
            )
        else:
            r["indicacion"] = (
                "no está en la fuente: dile al cliente que no lo tienen, sin "
                "«probablemente». Si hay `similar`, puedes ofrecerlos como "
                "alternativa, aclarando que no son lo que pidió. Si crees que lo "
                "escribió distinto, puedes buscar una variante una vez más."
            )
        return r

    async def _enviar_documento(self, args: dict[str, Any]) -> dict[str, Any]:
        """vocerocrm-cloud 248 — `POST /api/brains/documentos/enviar`.

        El CRM manda el PDF por el canal de la conversación ANTES de que salga
        el texto del turno. Lo que vuelve le dice al modelo si puede decir
        «te lo mandé»: si no salió, no puede.
        """
        doc = next((d for d in self.documentos if d["id"] == args.get("documento")), None)
        if doc is None:
            return {
                "ok": False,
                "error": "documento_desconocido",
                "documentos": [d["id"] for d in self.documentos],
            }
        if doc["id"] in self.documentos_enviados:
            return {"ok": True, "nota": "ya lo mandaste en este turno; no lo repitas"}
        if len(self.documentos_enviados) >= MAX_DOCUMENTOS_POR_TURNO:
            return {
                "ok": False,
                "error": "limite_de_documentos",
                "detalle": "ya mandaste dos documentos; contesta con lo que hay",
            }
        enviar = getattr(self._ctx.crm, "enviar_documento", None)
        if enviar is None:
            return {
                "ok": False,
                "error": "sin_documentos",
                "detalle": "no puedes mandar archivos aquí; NO digas que lo mandaste",
            }
        try:
            await enviar(self._crm_conv_id, doc["id"], reenviar=args.get("reenviar") is True)
        except CrmConflict as exc:
            if exc.code == "ya_enviado":
                return {
                    "ok": False,
                    "error": "ya_enviado",
                    "detalle": (
                        "ese documento ya le llegó hace poco: no lo mandes otra vez; "
                        "dile que lo tiene arriba en el chat. Solo si el cliente pide "
                        "que se lo reenvíes, vuelve a llamar con reenviar=true"
                    ),
                }
            logger.warning("enviar_documento %s: el CRM no lo mandó (%s)", doc["id"], exc.code)
            return {
                "ok": False,
                "error": exc.code or "no_enviado",
                "detalle": "no salió el documento: NO digas que lo mandaste; contesta con texto",
            }
        except CrmError as exc:
            logger.warning("enviar_documento %s: falló contra el CRM: %s", doc["id"], exc)
            return {
                "ok": False,
                "error": "no_enviado",
                "detalle": "no salió el documento: NO digas que lo mandaste; contesta con texto",
            }
        self.documentos_enviados.append(doc["id"])
        return {
            "ok": True,
            "enviado": doc["name"],
            "nota": "ya le llegó el PDF; en tu mensaje preséntalo en una frase, sin enlaces",
        }

    async def _enviar_respuesta_rapida(self, args: dict[str, Any]) -> dict[str, Any]:
        """vocerocrm-cloud 259 — `POST /api/brains/respuestas-rapidas/enviar`.

        El CRM manda la respuesta tal cual la guardó el dueño (con imagen, la
        imagen con el texto de pie) ANTES del texto del turno. El modelo nunca
        ve su contenido: lo que vuelve solo le dice si puede decir que la
        mandó. Si no salió, no puede.
        """
        resp = next((r for r in self.respuestas if r["id"] == args.get("respuesta")), None)
        if resp is None:
            return {
                "ok": False,
                "error": "respuesta_desconocida",
                "respuestas": [r["id"] for r in self.respuestas],
            }
        if resp["id"] in self.respuestas_enviadas:
            return {"ok": True, "nota": "ya la mandaste en este turno; no la repitas"}
        if len(self.respuestas_enviadas) >= MAX_RESPUESTAS_POR_TURNO:
            return {
                "ok": False,
                "error": "limite_de_respuestas",
                "detalle": "ya mandaste una respuesta rápida en este turno; contesta con texto",
            }
        enviar = getattr(self._ctx.crm, "enviar_respuesta_rapida", None)
        if enviar is None:
            return {
                "ok": False,
                "error": "sin_respuestas_rapidas",
                "detalle": "no puedes mandar respuestas rápidas aquí; NO digas que la mandaste",
            }
        no_salio = (
            "no salió la respuesta: NO digas que la mandaste; contesta con texto "
            "o pasa a una persona (handoff) si el cliente necesita esos datos"
        )
        try:
            await enviar(self._crm_conv_id, resp["id"], reenviar=args.get("reenviar") is True)
        except CrmConflict as exc:
            if exc.code == "ya_enviado":
                return {
                    "ok": False,
                    "error": "ya_enviado",
                    "detalle": (
                        "esa respuesta ya le llegó hace poco: no la mandes otra vez; "
                        "dile que la tiene arriba en el chat. Solo si el cliente pide "
                        "que se la reenvíes, vuelve a llamar con reenviar=true"
                    ),
                }
            logger.warning("enviar_respuesta_rapida %s: el CRM no la mandó (%s)", resp["id"], exc.code)
            if exc.code == "canal_sin_adjuntos":
                return {
                    "ok": False,
                    "error": "canal_sin_adjuntos",
                    "detalle": (
                        "por este canal no se puede mandar y no le llegó nada: NO "
                        "digas que la mandaste ni escribas tú esos datos; si el "
                        "cliente los necesita, pásalo a una persona (handoff)"
                    ),
                }
            return {"ok": False, "error": exc.code or "no_enviada", "detalle": no_salio}
        except CrmError as exc:
            logger.warning("enviar_respuesta_rapida %s: falló contra el CRM: %s", resp["id"], exc)
            return {"ok": False, "error": "no_enviada", "detalle": no_salio}
        self.respuestas_enviadas.append(resp["id"])
        return {
            "ok": True,
            "enviada": resp["name"],
            "nota": (
                "ya le llegó; NO repitas su contenido (ni datos de pago); si hace "
                "falta acompáñala con una línea corta"
            ),
        }

    def _handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        self.handoff_reason = str(args.get("reason") or "lead_request")
        return {
            "ok": True,
            "nota": (
                "el pase a humano se ejecutará después de tu mensaje de despedida"
            ),
        }
