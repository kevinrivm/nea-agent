"""Horario del seguimiento: el empujón no sale de madrugada (app/horario.py)."""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from app.horario import hora_del_seguimiento, leer_horario

from app.main import create_app
from tests.conftest import despachar, make_ctx, make_settings, mock_crm_basics

JUAREZ = ZoneInfo("America/Ciudad_Juarez")
HORARIO = (time(9, 0), time(20, 0))


def local(año, mes, dia, hora, minuto=0) -> datetime:
    return datetime(año, mes, dia, hora, minuto, tzinfo=JUAREZ)


def en_juarez(momento: datetime | None) -> datetime | None:
    return None if momento is None else momento.astimezone(JUAREZ)


# --- leer_horario ------------------------------------------------------------


def test_leer_horario_valido():
    assert leer_horario("09:00-20:00") == (time(9, 0), time(20, 0))
    assert leer_horario(" 9:30 - 19:45 ") == (time(9, 30), time(19, 45))


def test_leer_horario_vacio_es_sin_horario():
    assert leer_horario("") is None
    assert leer_horario("   ") is None
    assert leer_horario(None) is None


@pytest.mark.parametrize(
    "texto",
    ["nueve a ocho", "09:00", "25:00-26:00", "20:00-09:00", "09:00-09:00"],
)
def test_leer_horario_mal_escrito_avisa(texto):
    with pytest.raises(ValueError, match="FOLLOWUP_HORARIO"):
        leer_horario(texto)


# --- se revisa una sola vez, al leer la configuración --------------------------


def test_config_rechaza_un_horario_mal_escrito():
    # Nea no arranca con un horario que no entiende, en vez de ignorarlo en
    # silencio y dejar un aviso en el log en cada respuesta.
    with pytest.raises(ValidationError, match="HH:MM-HH:MM"):
        make_settings(followup_horario="9 a 8")
    with pytest.raises(ValidationError, match="inicio debe ser antes del fin"):
        make_settings(followup_horario="20:00-09:00")


def test_config_lee_el_horario():
    settings = make_settings(followup_horario=" 09:00-20:00 ")
    assert settings.followup_horario == "09:00-20:00"
    assert settings.horario_de_seguimiento == (time(9, 0), time(20, 0))


def test_config_sin_horario():
    assert make_settings().horario_de_seguimiento is None
    assert make_settings(followup_horario="").horario_de_seguimiento is None


# --- hora_del_seguimiento ----------------------------------------------------


def test_sin_horario_no_cambia_nada():
    ahora = local(2026, 12, 3, 2, 51)
    objetivo = ahora + timedelta(hours=23)
    assert hora_del_seguimiento(objetivo, ahora, None, JUAREZ) == objetivo


def test_dentro_del_horario_no_se_mueve():
    ahora = local(2026, 12, 3, 11, 0)  # escribió a las 11:00
    objetivo = ahora + timedelta(hours=21)  # 08:00 del día siguiente… fuera
    # 08:00 cae antes del inicio: pasa a las 09:00, que sigue en la ventana.
    assert en_juarez(hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)) == local(
        2026, 12, 4, 9, 0
    )

    ahora = local(2026, 12, 3, 15, 0)
    objetivo = ahora + timedelta(hours=21)  # 12:00 del día siguiente
    assert en_juarez(hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)) == local(
        2026, 12, 4, 12, 0
    )


def test_madrugada_se_adelanta_a_la_tarde_anterior():
    # El caso real: escribió a las 2:51 a. m.; con 21 h el empujón caía a las
    # 23:51 y el inicio siguiente (9:00) ya no cabe en la ventana.
    ahora = local(2026, 12, 3, 2, 51)
    objetivo = ahora + timedelta(hours=21)
    assert en_juarez(hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)) == local(
        2026, 12, 3, 20, 0
    )


def test_con_23_horas_tambien_se_adelanta():
    ahora = local(2026, 12, 3, 2, 51)
    objetivo = ahora + timedelta(hours=23)  # 01:51 del día siguiente
    assert en_juarez(hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)) == local(
        2026, 12, 3, 20, 0
    )


def test_noche_pasa_a_la_manana_si_cabe_en_la_ventana():
    ahora = local(2026, 12, 3, 19, 50)
    objetivo = ahora + timedelta(hours=4)  # 23:50
    assert en_juarez(hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)) == local(
        2026, 12, 4, 9, 0
    )


def test_nunca_se_pasa_de_la_ventana_de_24_horas():
    ahora = local(2026, 12, 3, 12, 0)
    objetivo = ahora + timedelta(hours=30)  # mal configurado: fuera de la ventana
    resultado = hora_del_seguimiento(objetivo, ahora, HORARIO, JUAREZ)
    assert resultado is not None
    assert resultado <= ahora + timedelta(hours=24) - timedelta(minutes=30)
    assert time(9, 0) <= en_juarez(resultado).time() <= time(20, 0)


def test_sin_hueco_en_el_horario_no_hay_seguimiento():
    # Horario de media hora (21:00-21:30). Escribió a las 21:10 con 3 h: cae a
    # las 00:10. El siguiente inicio (21:00 del día siguiente) queda después
    # del límite de la ventana (20:40) y el cierre anterior (21:30 de hoy)
    # llega antes de una hora: mejor ningún seguimiento.
    ahora = local(2026, 12, 3, 21, 10)
    objetivo = ahora + timedelta(hours=3)
    horario_corto = (time(21, 0), time(21, 30))
    assert hora_del_seguimiento(objetivo, ahora, horario_corto, JUAREZ) is None


def test_devuelve_utc():
    ahora = local(2026, 12, 3, 2, 51)
    resultado = hora_del_seguimiento(ahora + timedelta(hours=21), ahora, HORARIO, JUAREZ)
    assert resultado.tzinfo == timezone.utc


# --- el turno usa el horario ---------------------------------------------------


async def test_turno_sin_horario_programa_como_siempre(ctx, client, respx_mock):
    mock_crm_basics(respx_mock)
    antes = datetime.now(timezone.utc)
    await despachar(client, ctx, text="hola")
    await asyncio.sleep(0.2)
    conv = next(iter(ctx.store.conversations.values()))
    esperado = antes + timedelta(hours=ctx.settings.followup_hours)
    assert abs(conv.followup_due_at - esperado) < timedelta(seconds=30)


async def test_turno_con_horario_respeta_el_horario(respx_mock):
    ctx = make_ctx(make_settings(followup_horario="09:00-20:00", followup_hours=21.0))
    app = create_app(ctx=ctx)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bot.test") as client:
        mock_crm_basics(respx_mock)
        antes = datetime.now(timezone.utc)
        await despachar(client, ctx, text="hola")
        await asyncio.sleep(0.2)
    conv = next(iter(ctx.store.conversations.values()))
    tz = ZoneInfo(ctx.settings.agent_timezone)
    esperado = hora_del_seguimiento(
        antes + timedelta(hours=21), antes, (time(9, 0), time(20, 0)), tz
    )
    if esperado is None:
        assert conv.followup_due_at is None
        return
    assert conv.followup_due_at is not None
    assert time(9, 0) <= conv.followup_due_at.astimezone(tz).time() <= time(20, 0)
    assert abs(conv.followup_due_at - esperado) < timedelta(minutes=1)
