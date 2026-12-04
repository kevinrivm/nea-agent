"""CTI (Rocko Salón), 27-nov y 3-dic: mover, cancelar y mover de etapa en cloud.

- «Quiero mover mi cita» acabó en una cita NUEVA: el modelo llamó
  book_session y el CRM la creó encima de la que ya había.
- Cancelar nunca pasó: exigía list_bookings + copiar un token + confirmar.
- `move_stage` no existía en cloud: no había ruta ni `lead.nextStages`.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from app.crm import CrmConflict
from app.crm_brains import BrainsCrmClient
from app.ensayo import CrmDeEnsayo
from app.state import OfferedSlot
from app.tools import ToolRuntime, tool_schemas
from tests.conftest import CRM_CONV_ID, IDENTITY, make_ctx

NUEVO_ISO = "2026-12-02T16:00:00Z"
NUEVO_DT = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
VIEJA = {"selectionToken": "sel-vieja-" + "x" * 20, "label": "lunes 30 de noviembre, 09:00", "startUtc": "2026-11-30T15:00:00Z"}
OTRA = {"selectionToken": "sel-otra-" + "y" * 20, "label": "jueves 3 de diciembre, 11:00", "startUtc": "2026-12-03T17:00:00Z"}


class CrmFalso:
    """Lo justo de la agenda v2 del CRM, con la regla de la cita viva."""

    supports_agenda_v2 = True

    def __init__(self, citas: list[dict[str, Any]]) -> None:
        self.citas = citas
        self.llamadas: list[tuple[str, Any]] = []

    async def list_bookings(self, conversation_id: str) -> list[dict[str, Any]]:
        self.llamadas.append(("list", None))
        return list(self.citas)

    async def create_booking(self, conversation_id: str, start_utc: str, reminder_consent: bool = False, additional: bool = False):
        self.llamadas.append(("book", {"start": start_utc, "additional": additional}))
        if self.citas and not additional:
            raise CrmConflict("ya_tiene_cita", {"ok": False, "code": "ya_tiene_cita", "bookings": list(self.citas)})
        return {"id": "bk_nueva", "label": "miércoles 2 de diciembre, 10:00"}

    async def reschedule_booking(self, conversation_id: str, start_utc: str, selection_token: str | None = None):
        self.llamadas.append(("move", {"start": start_utc, "token": selection_token}))
        return {"id": "bk_vieja", "label": "miércoles 2 de diciembre, 10:00"}

    async def cancel_booking(self, conversation_id: str, selection_token: str, confirmation: bool):
        self.llamadas.append(("cancel", {"token": selection_token, "confirmation": confirmation}))
        return {"ok": True}

    async def put_ficha(self, conversation_id: str, ficha: dict[str, Any]) -> dict[str, Any]:
        return {"ficha": ficha}


@pytest.fixture
async def armar():
    async def _armar(citas):
        ctx = make_ctx()
        await ctx.crm.aclose()
        ctx.crm = CrmFalso(citas)
        conv = await ctx.store.get_or_create_conversation(IDENTITY)
        await ctx.store.replace_offered_slots(
            conv.id,
            [OfferedSlot(conversation_id=conv.id, start_utc=NUEVO_DT, end_utc=None, label="miércoles 2 de diciembre, 10:00")],
        )
        return ToolRuntime(ctx, conv, CRM_CONV_ID), ctx.crm

    return _armar


def _schema(nombre: str) -> dict[str, Any]:
    return next(t for t in tool_schemas(True, True) if t["function"]["name"] == nombre)["function"]["parameters"]


def test_esquemas_v2_sin_token_obligatorio():
    assert "selection_token" not in _schema("reschedule_session")["required"]
    assert _schema("cancel_session")["required"] == ["confirmation"]
    book = _schema("book_session")
    assert "cita_adicional" in book["properties"] and "cita_adicional" not in book["required"]
    # El raíz no cambia.
    legado = next(t for t in tool_schemas(True) if t["function"]["name"] == "book_session")
    assert "cita_adicional" not in legado["function"]["parameters"]["properties"]


async def test_reservar_con_cita_viva_la_mueve(armar):
    runtime, crm = await armar([VIEJA])
    r = await runtime.execute("book_session", {"start_utc": NUEVO_ISO, "dia_confirmado": "10 am esta bien", "recordatorios_aceptados": False})
    assert r["ok"] is True and r["movida"] is True and r["antes"] == VIEJA["label"]
    assert ("move", {"start": NUEVO_ISO, "token": VIEJA["selectionToken"]}) in crm.llamadas
    # El texto final no dice «quedó confirmada» como si fuera nueva.
    assert runtime.booking_confirmation is None


async def test_reservar_con_varias_citas_pregunta_cual(armar):
    runtime, crm = await armar([VIEJA, OTRA])
    r = await runtime.execute("book_session", {"start_utc": NUEVO_ISO, "dia_confirmado": "sí", "recordatorios_aceptados": False})
    assert r["ok"] is False and r["error"] == "ya_tiene_cita"
    assert [c["label"] for c in r["citas"]] == [VIEJA["label"], OTRA["label"]]
    assert not any(n == "move" for n, _ in crm.llamadas)


async def test_cita_adicional_a_proposito_si_se_crea(armar):
    runtime, crm = await armar([VIEJA])
    r = await runtime.execute(
        "book_session",
        {"start_utc": NUEVO_ISO, "dia_confirmado": "sí, otra para mi hija", "recordatorios_aceptados": False, "cita_adicional": True},
    )
    assert r["ok"] is True and "movida" not in r
    assert ("book", {"start": NUEVO_ISO, "additional": True}) in crm.llamadas


async def test_mover_sin_token_con_una_cita(armar):
    runtime, crm = await armar([VIEJA])
    r = await runtime.execute("reschedule_session", {"start_utc": NUEVO_ISO, "dia_confirmado": "10 am esta bien"})
    assert r["ok"] is True
    assert ("move", {"start": NUEVO_ISO, "token": VIEJA["selectionToken"]}) in crm.llamadas


async def test_mover_sin_cita_manda_a_reservar(armar):
    runtime, _ = await armar([])
    r = await runtime.execute("reschedule_session", {"start_utc": NUEVO_ISO, "dia_confirmado": "sí"})
    assert r["error"] == "sin_cita" and "book_session" in r["detalle"]


async def test_cancelar_sin_token_con_una_cita(armar):
    runtime, crm = await armar([VIEJA])
    r = await runtime.execute("cancel_session", {"confirmation": True})
    assert r["ok"] is True and r["cancelada"] is True
    assert ("cancel", {"token": VIEJA["selectionToken"], "confirmation": True}) in crm.llamadas


async def test_cancelar_sin_confirmar_no_cancela(armar):
    runtime, crm = await armar([VIEJA])
    r = await runtime.execute("cancel_session", {"confirmation": False})
    assert r["error"] == "confirmation_required"
    assert not any(n == "cancel" for n, _ in crm.llamadas)


async def test_cancelar_con_varias_pide_elegir(armar):
    runtime, crm = await armar([VIEJA, OTRA])
    r = await runtime.execute("cancel_session", {"confirmation": True})
    assert r["error"] == "varias_citas" and len(r["citas"]) == 2
    r = await runtime.execute("cancel_session", {"confirmation": True, "selection_token": OTRA["selectionToken"]})
    assert r["ok"] is True
    assert ("cancel", {"token": OTRA["selectionToken"], "confirmation": True}) in crm.llamadas


def _cliente():
    c = BrainsCrmClient("https://crm.test", "synthetic", "org-a")
    c.registrar_despacho("cv-a", "dispatch-a")
    c.registrar_envelope("cv-a", {"dispatchId": "dispatch-a", "brainGeneration": 4, "capabilities": ["agenda_v2"]})
    return c


async def test_cable_cita_adicional_con_otra_clave(respx_mock):
    c = _cliente()
    ruta = respx_mock.post("https://crm.test/api/brains/agenda/book").mock(
        return_value=httpx.Response(201, json={"ok": True, "booking": {"id": "bk"}})
    )
    await c.create_booking("cv-a", NUEVO_ISO)
    await c.create_booking("cv-a", NUEVO_ISO, additional=True)
    normal, adicional = (json.loads(x.request.content) for x in ruta.calls)
    assert "additional" not in normal and adicional["additional"] is True
    assert normal["idempotencyKey"] != adicional["idempotencyKey"]
    await c.aclose()


async def test_cable_ya_tiene_cita_es_conflicto(respx_mock):
    c = _cliente()
    respx_mock.post("https://crm.test/api/brains/agenda/book").mock(
        return_value=httpx.Response(409, json={"ok": False, "code": "ya_tiene_cita", "bookings": [VIEJA]})
    )
    with pytest.raises(CrmConflict) as exc:
        await c.create_booking("cv-a", NUEVO_ISO)
    assert exc.value.code == "ya_tiene_cita" and exc.value.payload["bookings"][0]["selectionToken"] == VIEJA["selectionToken"]
    await c.aclose()


async def test_cable_mover_etapa_en_cloud(respx_mock):
    c = _cliente()
    ruta = respx_mock.post("https://crm.test/api/brains/stage").mock(
        return_value=httpx.Response(200, json={"ok": True, "changed": True, "lead": {"id": "ld", "stageName": "Interesado"}})
    )
    r = await c.move_stage("cv-a", "Interesado")
    assert json.loads(ruta.calls[0].request.content) == {"conversationId": "cv-a", "stage": "Interesado"}
    assert r["lead"]["stageName"] == "Interesado"
    await c.aclose()


async def test_ensayo_no_duplica_la_cita_del_contexto():
    class Lectura:
        async def aclose(self):
            return None

    contexto = {"booking": {"next": {"id": "bk_real", "startUtc": VIEJA["startUtc"], "label": VIEJA["label"]}}}
    crm = CrmDeEnsayo(contexto, Lectura(), ["agenda_v2"])
    with pytest.raises(CrmConflict) as exc:
        await crm.create_booking("cv", NUEVO_ISO)
    assert exc.value.code == "ya_tiene_cita"
    token = exc.value.payload["bookings"][0]["selectionToken"]
    movida = await crm.reschedule_booking("cv", NUEVO_ISO, selection_token=token)
    assert movida["id"] == "bk_real" and movida["startUtc"] == NUEVO_ISO
    assert len(await crm.list_bookings("cv")) == 1
