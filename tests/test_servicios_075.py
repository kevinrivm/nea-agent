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
