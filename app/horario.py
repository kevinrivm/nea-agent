"""Horario del seguimiento: el empujón no sale de madrugada.

Sin `FOLLOWUP_HORARIO`, el seguimiento sale a las `FOLLOWUP_HOURS` en punto,
como siempre. Con un horario ("09:00-20:00", en la zona del negocio), la hora
se acomoda al agendarla:

1. Si cae dentro del horario (y dentro de la ventana de 24 h de WhatsApp), no
   se toca.
2. Si cae fuera, se mueve al siguiente inicio del horario, si eso todavía cabe
   en la ventana.
3. Si no cabe, se adelanta al último cierre del horario antes de esa hora, si
   queda al menos una hora después de la respuesta.
4. Si ninguno cabe, no hay seguimiento: mejor ninguno que uno de madrugada.

La ventana se cuenta desde la respuesta que agenda el seguimiento (llega
segundos después del mensaje del lead) y se le resta un margen, para que un
reintento no la deje cerrada.
"""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone, tzinfo

logger = logging.getLogger("nea.horario")

VENTANA_WHATSAPP = timedelta(hours=24)
MARGEN_VENTANA = timedelta(minutes=30)
SEPARACION_MINIMA = timedelta(hours=1)


def leer_horario(texto: str | None) -> tuple[time, time] | None:
    """"09:00-20:00" → (09:00, 20:00). Vacío o mal escrito → None (sin horario)."""
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        desde, hasta = (parte.strip() for parte in texto.split("-", 1))
        inicio = datetime.strptime(desde, "%H:%M").time()
        fin = datetime.strptime(hasta, "%H:%M").time()
    except ValueError:
        logger.warning("FOLLOWUP_HORARIO inválido %r — se ignora", texto)
        return None
    if inicio >= fin:
        logger.warning(
            "FOLLOWUP_HORARIO %r: el inicio debe ser antes del fin — se ignora", texto
        )
        return None
    return inicio, fin


def hora_del_seguimiento(
    objetivo: datetime,
    ahora: datetime,
    horario: tuple[time, time] | None,
    tz: tzinfo,
) -> datetime | None:
    """La hora a la que debe salir el seguimiento, o None si no debe salir.

    `objetivo` es la hora de siempre (`ahora` + FOLLOWUP_HOURS). Sin horario se
    devuelve tal cual: el comportamiento de antes no cambia.
    """
    if horario is None:
        return objetivo
    inicio, fin = horario
    limite = ahora + VENTANA_WHATSAPP - MARGEN_VENTANA
    objetivo = min(objetivo, limite)

    local = objetivo.astimezone(tz)
    if inicio <= local.time() <= fin:
        return objetivo.astimezone(timezone.utc)

    dia = local.date()
    # Lo más cercano después: el siguiente inicio del horario.
    dia_siguiente = dia if local.time() < inicio else dia + timedelta(days=1)
    siguiente = datetime.combine(dia_siguiente, inicio, tzinfo=tz)
    if siguiente <= limite:
        return siguiente.astimezone(timezone.utc)

    # Lo más cercano antes: el último cierre del horario.
    dia_anterior = dia if local.time() > fin else dia - timedelta(days=1)
    anterior = datetime.combine(dia_anterior, fin, tzinfo=tz)
    if anterior >= ahora + SEPARACION_MINIMA:
        return anterior.astimezone(timezone.utc)

    return None
