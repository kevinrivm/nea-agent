"""Configuración tipada del bot (pydantic-settings).

Todas las variables se documentan en `.env.example`. Los defaults permiten
importar el módulo sin entorno (los tests inyectan valores explícitos);
la validación de lo obligatorio ocurre al arranque real.
"""
from __future__ import annotations

import re

from datetime import time

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.horario import leer_horario


def canonical_identity(wa_id: str) -> str:
    """Canonicaliza una identidad de WhatsApp para comparaciones.

    México: Meta a veces reporta `521XXXXXXXXXX` (13 dígitos con el "1" de
    móvil) y a veces `52XXXXXXXXXX` — son la misma persona. Los BSUID y otros
    identificadores pasan tal cual.
    """
    s = wa_id.strip()
    if s.startswith("521") and len(s) == 13 and s.isdigit():
        return "52" + s[3:]
    return s


# Un BSUID tal como lo manda Meta: país, punto y el identificador
# (`US.13491208655302741918`). El CRM lo guarda como `bsuid:<id>`.
_BSUID_PELON = re.compile(r"^[A-Za-z]{2}\.[A-Za-z0-9]+$")
_TELEFONO_ESCRITO = re.compile(r"^\+?[\d\s().-]{7,}$")

# El que oye las notas de voz cuando el audio viaja dentro del chat (por el CRM
# o por un proveedor compatible) y nadie eligió otro. `whisper-1` solo existe
# en OpenAI: por esa vía hacía fallar TODA nota de voz. Medido el 22-oct-2026
# por OpenRouter con una nota en español: transcripción literal en 1.9 s, una
# diezmilésima de dólar.
MODELO_QUE_OYE = "google/gemini-3.5-flash-lite"


def _identidad_de_lista(parte: str) -> str:
    """Una entrada de ALLOWED_WA_IDS / TESTER_WA_IDS, en la forma del CRM.

    Las identidades llegan como las manda el CRM en el despacho: el BSUID
    con su prefijo `bsuid:`. En la lista vale escribirlo como lo enseña el
    CRM o pelón, como sale en el payload de Meta.
    """
    # Un teléfono se escribe como uno quiera: «+52 1 462 …», «52-462-…». La
    # identidad del CRM es solo dígitos (521… → 52…), y con el «+» la lista
    # no coincidía nunca: Nea no le contestaba ni al dueño en modo prueba
    # (ensayo del starter 3.0.0, 2026-10-21).
    if _TELEFONO_ESCRITO.match(parte.strip()):
        parte = re.sub(r"\D", "", parte)
    s = canonical_identity(parte)
    return f"bsuid:{s}" if _BSUID_PELON.match(s) else s


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Los campos se pueden dar por su nombre además de por su alias: es lo
        # que deja construir Settings(llm_api_key=…) en las pruebas.
        populate_by_name=True,
    )

    # CRM (vocero-crm, bot gateway /api/bot/*)
    #
    # Desde la 2.0 Nea no recibe el webhook de Meta: lo recibe el CRM, que le
    # DESPACHA la ráfaga firmada (app/dispatch.py). Contra Vocero raíz la
    # firma es esta misma llave, la que autentica lo que Nea le manda al CRM.
    crm_base_url: str = "http://localhost:3000"
    crm_bot_api_key: str = ""

    # Perfil del negocio (capa de persona; ver app/profile.py)
    agent_name: str = "Nea"  # se usa si el CRM no define nombre
    # IANA. Respaldo: la zona de cada negocio la manda el CRM con sus citas
    # (`zona_del_negocio`); esta solo cuenta si el CRM no la dice.
    agent_timezone: str = "America/Mexico_City"
    brief_path: str = ""  # markdown local, fallback si el CRM no tiene perfil

    # LLM
    # El proveedor del modelo no tiene por qué ser OpenAI, así que las
    # variables no llevan su nombre: llamarlas OPENAI_* apuntando a OpenRouter
    # es decir una cosa y hacer otra.
    #
    # Los nombres viejos SIGUEN funcionando. Renombrar a secas habría roto a
    # toda instalación existente en su siguiente redespliegue, y una variable
    # que deja de leerse no avisa: el bot arranca y se queda mudo.
    llm_api_key: str = Field(
        default="", validation_alias=AliasChoices("LLM_API_KEY", "OPENAI_API_KEY")
    )
    llm_model: str = Field(
        default="gpt-4o-mini",
        validation_alias=AliasChoices("LLM_MODEL", "OPENAI_MODEL"),
    )
    # Proveedor del modelo. Vacío = OpenAI, como siempre.
    #
    # Cualquier API compatible con OpenAI vale: OpenRouter, un modelo propio,
    # lo que sea. Con OpenRouter va `https://openrouter.ai/api/v1` y el modelo
    # lleva su prefijo (`anthropic/claude-sonnet-4.5`).
    #
    # OJO CON LAS NOTAS DE VOZ: transcribir es una API propia de OpenAI, no
    # parte de lo compatible. Apuntando a otro proveedor, un audio del cliente
    # no se transcribe — Nea lo dice y pide que se lo escriban, en vez de
    # callarse. Si necesitas notas de voz, deja este campo vacío y usa OpenAI.
    llm_base_url: str = Field(
        default="", validation_alias=AliasChoices("LLM_BASE_URL", "OPENAI_BASE_URL")
    )
    # Notas de voz → texto. Con OpenAI es whisper. Con un proveedor propio NO
    # hay endpoint de transcripción: hay que poner aquí un modelo que ACEPTE
    # AUDIO, y el audio viaja dentro del chat.
    #
    # No tiene por qué ser el mismo que conversa: hoy los GLM, por ejemplo, no
    # oyen. Uno conversa y otro escucha, con la misma clave.
    llm_transcribe_model: str = Field(
        default="whisper-1",
        validation_alias=AliasChoices(
            "LLM_TRANSCRIBE_MODEL", "OPENAI_TRANSCRIBE_MODEL"
        ),
    )

    # Esfuerzo de razonamiento del modelo. "minimal" lo baja al mínimo.
    #
    # El razonamiento se cobra en segundos que el cliente pasa mirando
    # "escribiendo…". Medido en huaraches-nea el 7-sep contra GLM 5.3 Flash:
    # con razonamiento, 150 tokens PENSANDO por cada 146 caracteres de
    # respuesta y 4.4 s; con "minimal", 2.0 s y cero. El mismo modelo y la
    # misma respuesta.
    #
    # Vacía = no se manda el parámetro y decide el proveedor. Un modelo que no
    # entienda `reasoning` lo ignora: va por `extra_body`, fuera del contrato
    # de OpenAI. Y si alguno se quejara, la llamada se reintenta sin él (ver
    # `llm.py`) — bajar el tiempo no puede costar una respuesta.
    llm_reasoning_effort: str = Field(
        default="minimal", validation_alias=AliasChoices("LLM_REASONING_EFFORT")
    )

    # A qué proveedor de OpenRouter ir. "throughput" = al más rápido.
    #
    # La misma llamada tardaba 5.4 s o 19.6 s según a quién la ruteara: la
    # varianza entre proveedores era MAYOR que cualquier optimización del
    # prompt. Vacía = decide OpenRouter, que ordena por precio.
    llm_provider_sort: str = Field(
        default="throughput", validation_alias=AliasChoices("LLM_PROVIDER_SORT")
    )

    # Cuánto se espera al proveedor del modelo en CADA intento, en segundos.
    # Vale para conversar y para transcribir notas de voz (es el mismo cliente).
    #
    # Sin esto el SDK esperaba hasta 600 s por intento y además reintentaba
    # dos veces por su cuenta, encima de los reintentos de Nea (llm.py): un
    # proveedor colgado dejaba al lead mirando "escribiendo…" media hora larga
    # antes de llegar al handoff `error`. Ahora el SDK no reintenta —ya lo
    # hace Nea, con su backoff— y un intento que se pasa de este tope cuenta
    # como fallido: tras los reintentos, silencio + handoff `error`.
    llm_timeout_seconds: float = Field(
        default=45.0,
        gt=0,
        validation_alias=AliasChoices("LLM_TIMEOUT_SECONDS"),
    )

    # NO hay tope de tokens de salida, y es una decisión, no un olvido.
    #
    # En huaraches se puso uno el 8-sep con un banco que prometía partir a la
    # mitad el peor caso. En producción hizo lo contrario: el modelo gastaba
    # los tokens razonando, chocaba con la pared y había que repetir la
    # llamada entera. Un turno de 53 s. El tope convertía UNA llamada lenta en
    # DOS. Se quitó el mismo día.

    history_window: int = 10

    # Cada cuántos segundos, como mucho, se le vuelve a preguntar al CRM si
    # agenda (la bandera AGENDA de Vocero). Antes se preguntaba solo al
    # arrancar: encenderla exigía reiniciar Nea. La pregunta la hace el primer
    # turno que llega con la respuesta vencida, con timeout corto; si el CRM no
    # contesta, se queda la última respuesta. 0 = en cada turno.
    agenda_probe_ttl_seconds: float = Field(default=60.0, ge=0)

    # Guardarraíles y tiempos
    allowed_wa_ids: str = ""
    # Identidades que pueden usar el comando /reset. Va SEPARADA de
    # allowed_wa_ids a propósito: en producción esa lista va vacía (el agente
    # atiende a todos los leads), y cuando el /reset colgaba de ella el
    # comando quedaba muerto justo donde hace falta — para correr una ronda
    # de pruebas en vivo había que cerrarle la puerta a los leads reales.
    tester_wa_ids: str = ""  # CSV; vacía = responde a todos (Constitución V)
    followup_hours: float = 4.0
    # Horario en que el seguimiento PUEDE salir, en la zona del negocio
    # ("09:00-20:00"). Vacío = como siempre: a las FOLLOWUP_HOURS en punto,
    # aunque caiga de madrugada. Ver app/horario.py. Se revisa al arrancar:
    # mal escrito, Nea no arranca y dice por qué.
    followup_horario: str = ""
    # Candado de cierre (app/stall.py): cuándo Nea se despide de una
    # conversación que no va a ningún lado y cuánto calla después. Los
    # valores por defecto son los de siempre; 0 apaga ese disparador.
    stall_max_turns: int = Field(default=14, ge=0)
    stall_filler_streak: int = Field(default=3, ge=0)
    # Tras el cierre, el relleno ("gracias", "ok", un emoji) se contesta con
    # silencio durante este tiempo; un mensaje con contenido reabre siempre.
    stall_cooldown_hours: float = Field(default=24.0, ge=0)

    # ── Modo cloud (Vocero multitenant) ───────────────────────────────
    #
    # En los dos modos el CRM recibe el mensaje y se lo DESPACHA a Nea
    # firmado. Lo que cambia es contra qué CRM y por dónde se contesta:
    #
    # Vacío = Vocero raíz: firma con `CRM_BOT_API_KEY`, contesta por
    # `/api/bot/*`.
    #
    # `cloud` = Nea vive detrás de un Vocero multitenant: firma con
    # `CRM_BRAIN_SECRET`, contesta por `/api/brains/*`. Su personalidad y su
    # conocimiento vienen de SU CRM.
    #
    # Con `crm_organization` puesta atiende a ESE negocio y a nadie más: un
    # despacho de otra organización viene firmado con otro secreto y se
    # rechaza con 401.
    #
    # Con `crm_organization` vacía atiende a todos los que el CRM le suscriba
    # (ver `multi_org` más abajo). Entonces `llm_api_key` no se usa: la llave
    # es de cada miembro y la pone el CRM, no viaja hasta aquí.
    vocero_mode: str = ""

    # Secreto del cerebro, el que genera el CRM en Ajustes → Cerebro. Firma lo
    # que llega y autentica lo que sale: el mismo secreto en las dos
    # direcciones, como en el contrato.
    crm_brain_secret: str = ""

    # Slug de la organización. Solo se usa para acompañar al secreto; el CRM
    # verifica que coincidan, así que no sirve de nada acertar uno sin el otro.
    #
    # **VACÍA en modo cloud = multi-organización.** Entonces esta Nea no
    # sirve a un negocio sino a todos los que el CRM le suscriba: cada
    # despacho dice de quién es, y la credencial para contestar se DERIVA del
    # secreto del despliegue (app/multiorg.py). Es lo que evita levantar un
    # contenedor por negocio.
    crm_organization: str = ""

    # Infra
    database_url: str = ""
    # Esquema de Postgres donde viven las tablas de Nea. Vacío = `public`, como
    # siempre. Con un nombre (`nea`), Nea lo crea si no existe y guarda ahí
    # todo lo suyo: así puede compartir la base del CRM sin pisarse con él, y
    # instalar el par no pide una segunda base.
    database_schema: str = Field(default="", pattern=r"^[a-z_][a-z0-9_]{0,62}$|^$")
    port: int = 8000

    # Desarrollo: loguear el JSON crudo de mensajes no-texto entrantes para
    # capturar los formatos reales de Meta (spec 002). Apagar al terminar.
    capture_payloads: bool = False

    @field_validator("followup_horario")
    @classmethod
    def _horario_bien_escrito(cls, valor: str) -> str:
        leer_horario(valor)  # ValueError con el porqué si está mal escrito
        return valor.strip()

    @property
    def horario_de_seguimiento(self) -> tuple[time, time] | None:
        """FOLLOWUP_HORARIO ya leído; None = sin horario."""
        return leer_horario(self.followup_horario)

    @property
    def modelo_de_transcripcion(self) -> str:
        """El modelo que transcribe de verdad.

        Es `LLM_TRANSCRIBE_MODEL`, salvo que siga en `whisper-1` y el audio
        viaje por el chat: ahí `whisper-1` no existe, así que se usa
        `MODELO_QUE_OYE`. Quien quiera otro lo pone en la variable.
        """
        if self.audio_mal_configurado:
            return MODELO_QUE_OYE
        return self.llm_transcribe_model

    @property
    def audio_mal_configurado(self) -> bool:
        """¿Proveedor propio con el modelo de audio de OpenAI?

        `whisper-1` no existe fuera de OpenAI, así que esta combinación hace
        que TODA nota de voz falle. Se detecta al arrancar y se avisa una vez,
        en vez de dejar que se descubra con un cliente esperando respuesta.
        """
        # Pensando por el CRM también hay proveedor propio: el proxy reenvía el
        # chat, y el audio viaja dentro del chat (app/llm.py).
        por_chat = bool(self.llm_base_url) or self.piensa_por_el_crm
        return por_chat and self.llm_transcribe_model == "whisper-1"

    @property
    def piensa_por_el_crm(self) -> bool:
        """¿El modelo se llama a través del CRM y no con una llave propia?

        Spec 036 (D6) de vocero-crm: junto a Vocero raíz, la llave del modelo
        vive en Ajustes → IA del CRM y `/api/bot/llm` la pone al reenviar. Nea
        entra con `CRM_BOT_API_KEY`, la misma que ya escribe en la bandeja.

        Solo contra la raíz y solo con `LLM_API_KEY` vacía. Con llave, Nea
        sigue con su proveedor (cerebro propio), como siempre. En cloud no
        aplica: allá un negocio usa su llave y varios piensan por
        `/api/brains/llm` (app/multiorg.py), que es otro contrato.
        """
        return not self.cloud_mode and not self.llm_api_key.strip()

    @property
    def multi_org(self) -> bool:
        """¿Esta Nea atiende a varias organizaciones?

        Cloud + sin slug fijo. Se pide la ausencia de `crm_organization` y no
        una bandera nueva porque las dos cosas se contradicen: un slug fijo
        significa «solo este negocio», y una bandera aparte permitiría
        pedir las dos a la vez y dejar sin definir cuál gana.
        """
        return self.cloud_mode and not self.crm_organization.strip()

    @property
    def cloud_mode(self) -> bool:
        """¿Nea corre detrás de un Vocero multitenant?

        Se compara en minúsculas y sin espacios para que un `Cloud ` copiado
        de una consola no deje a nadie preguntándose por qué no arrancó en el
        modo que pidió.
        """
        return self.vocero_mode.strip().lower() == "cloud"

    @property
    def dispatch_secret(self) -> str:
        """Con qué llave se verifica la firma de un despacho.

        La misma que autentica lo que Nea le manda a ese CRM: el secreto del
        cerebro en cloud, la llave de `/api/bot/*` contra la raíz. Así no hay
        un secreto más que copiar entre los dos.
        """
        return self.crm_brain_secret if self.cloud_mode else self.crm_bot_api_key

    @staticmethod
    def _identities(csv: str) -> frozenset[str]:
        return frozenset(
            _identidad_de_lista(part) for part in csv.split(",") if part.strip()
        )

    @property
    def allowed_identities(self) -> frozenset[str]:
        """Allowlist canonicalizada; vacía = sin restricción."""
        return self._identities(self.allowed_wa_ids)

    @property
    def tester_identities(self) -> frozenset[str]:
        """Quién puede correr /reset. Vacía = comando apagado."""
        return self._identities(self.tester_wa_ids)
