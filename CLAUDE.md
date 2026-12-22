# Nea — Guía para Claude

Microservicio FastAPI del agente de agendamiento. El CRM
([vocero-crm](https://github.com/kevinrivm/vocero-crm)) recibe los mensajes de
WhatsApp, Instagram, Messenger y TikTok y se los **despacha** a Nea firmados
(`POST /vocero/dispatch`); Nea conversa vía el modelo y contesta **siempre a
través del API del CRM**, nunca directo a Meta ni a Zernio. Desde la 2.0 (spec
031 de vocero-crm) el despacho es la única entrada: Nea ya no recibe el webhook
de Meta ni lo reenvía.

## Stack

Python 3.11 · FastAPI + uvicorn (:8000, `/health`) · asyncpg + migraciones SQL
idempotentes al arranque · httpx (CRM y OpenAI) · pytest + respx · Docker
(python:3.11-slim).

## Mapa del código

| Quieres cambiar… | Toca… |
|---|---|
| El chasis conductual del agente | `app/prompt.py` (NO relajar los NUNCA) |
| La capa de persona del negocio | `app/profile.py` (CRM → brief local → mínimo) |
| Las acciones del bot | `app/tools.py` + orquestación en `app/turn.py` |
| El contrato con el CRM | `app/crm.py` (espejo del bot gateway de vocero) · prueba gemela del despacho en `tests/test_despacho_raiz.py` |
| La entrada (despacho del CRM, los dos modos) | `app/dispatch.py` · cola durable `app/dispatch_store.py` + `app/dispatch_worker.py` |
| Con qué piensa (llave propia o la del CRM por `/api/bot/llm`) | `app/llm.py` (`LlmPorElCrm`) · elección al arranque en `app/main.py` (`_llm_del_arranque`) |
| Vocero multitenant (modo cloud) | `app/crm_brains.py` (salida por `/api/brains/*`) |
| Atender a VARIOS negocios a la vez | `app/multiorg.py` |
| El ensayo: el dueño prueba a su agente sin WhatsApp (cloud) | `app/ensayo.py` — el turno de siempre sobre un CRM que solo lee y una memoria que muere con la petición |
| El webhook de Meta que ya no se recibe (503) | `app/webhook_retirado.py` |
| Seguimiento | `app/followup.py` |
| Recordatorios de la cita que manda Vocero raíz (070): avisar al agendar, entender a quien contesta uno | `app/recordatorios.py` · líneas en `app/prompt.py` (`_linea_recordatorios`, `_linea_recordatorio_enviado`) · confirmación fija en `ToolRuntime.finalize_reply` |
| Servicio, quién atiende y dónde (vocero-crm 075: `booking.servicios`, `servicioId`, `cualquierProfesional`, `motivoVacio`, `agenda`/`lugar` en cada hora) | `con_servicios`, `_propose_slots`, `_motivo_vacio` y `_quien_y_donde` en `app/tools.py` · `consultar_huecos` en `app/crm.py` · `_lineas_servicios` en `app/prompt.py` |
| Mandar fotos de los álbumes del negocio (vocero-crm 076: `POST /api/bot/images`) | `enviar_imagenes` en `app/tools.py` · `CrmClient.enviar_imagenes` en `app/crm.py` · `imagenes` del perfil en `app/profile.py` · `_lineas_imagenes` en `app/prompt.py` |
| El horario del equipo en el traspaso (`routing` → `handoff`, vocero-crm 068) | `ToolRuntime._handoff` en `app/tools.py` |
| Lo que dijo el equipo mientras la IA estaba en pausa (`humanAttention`, vocerocrm-cloud 238) | `app/atencion_humana.py` — sin el campo el prompt no cambia |
| Lo que el lead ve en WhatsApp (Markdown → WhatsApp) | `app/formato.py` |
| La cita que el equipo movió en el CRM: que no salga la hora vieja (`booking.next` manda) | `citas_equivocadas` en `app/candados.py` + `_cita_equivocada` en `app/turn.py` · línea en `app/prompt.py` (`_booking_lines`) |
| El candado de cierre (conversación sin rumbo) | `app/stall.py` + gate 1.5 de `app/turn.py` |
| `/health` (versión, commit, modo, `llm`, webhook de Meta) | `app/main.py` · `app/version.py` |
| Tablas en un esquema propio (`DATABASE_SCHEMA`) | `app/db.py` (`PgStore.connect`) |
| Tablas | `migrations/*.sql` (idempotentes, aplican al boot) |

## Reglas duras

- **El bot NUNCA llama a graph.facebook.com para enviar.** Todo por
  `POST {CRM}/api/bot/messages`.
- **Los NUNCA del chasis** (inventar, fingir humano, jerga, datos sensibles,
  seguir vendiendo a un hostil) viven en `app/prompt.py` — cualquier cambio
  de prompt re-corre una verificación de comportamiento end-to-end.
- **`ALLOWED_WA_IDS`**: con valor, solo se responde a esas identidades. No la
  vacíes sin decisión explícita del dueño de la instancia.
- **Multi-organización** (`VOCERO_MODE=cloud` + `CRM_ORGANIZATION` vacía): una
  Nea atiende a varios negocios. Tres reglas que no se negocian:
  1. **La conversación es de (organización, identidad)**, nunca de la
     identidad sola. La misma persona puede escribirle a dos negocios, y con
     la clave global el historial de uno entraba en el prompt del otro.
  2. **Quien piensa es el CRM**, no Nea. El cliente del modelo apunta a
     `/api/brains/llm` con la credencial derivada, y el CRM le pone la llave
     del miembro al reenviar. Si el CRM no ofrece pensar, NO se piensa — ni en
     el turno ni en el seguimiento: caer a `LLM_API_KEY` del entorno le
     cobraría al dueño de la plataforma el consumo de todos sus miembros.
  2b. **Sin modelo que OIGA no se transcribe.** Caer al que conversa devuelve
     una alucinación con pinta de transcripción, y quien la lee no tiene cómo
     saber que es falsa.
  3. **`ctx.crm` y `ctx.llm` se arman por turno.** El del arranque es un
     centinela que revienta al usarse: un camino que se olvide de armarlos
     tiene que fallar, no escribirle al negocio equivocado.
- **Junto a Vocero raíz, `LLM_API_KEY` es opcional** (vocero-crm 036). Vacía,
  Nea piensa por el CRM: `OpenAiLlm` apunta a `{CRM_BASE_URL}/api/bot/llm`
  con `CRM_BOT_API_KEY` y el modelo del perfil (`llm.model`; `LLM_MODEL` si
  no trae). El modelo se relee con el perfil (TTL), sin reiniciar. Un 402
  `sin_credencial` del CRM es un fallo del proveedor más: silencio + handoff
  `error`. No aplica en cloud: allá manda `app/multiorg.py`.
- **La credencial derivada es un contrato con el otro repositorio.** La cadena
  `vocero:cerebro:v1` y el base64url sin relleno están fijados en pruebas a
  ambos lados; desviarse un byte da 401 mudo en todo.
- **Se deduplica por despacho Y por mensaje** (raíz y cloud). El `dispatchId` cubre
  los reintentos del mismo despacho; `messages[].id` cubre el mensaje que el
  CRM repite en un despacho distinto (la ráfaga completa viaja cada vez). El
  id se anota cuando el mensaje ENTRA al historial (`_anotar_leidos`), no al
  recibir el despacho: un turno que un gate calló no leyó nada, y si esos
  mensajes vuelven hay que leerlos.
- **Degradación silenciosa**: LLM/CRM fallando jamás rompe el despacho ni manda
  texto roto; tras reintentos → silencio + handoff `error`.
- **Nunca calla sin rastro** (vocerocrm-cloud 237): si el modelo no escribe
  nada (vacío o rondas agotadas) o escribe algo que no puede salir, se le pide
  UNA corrección; si sigue mal, acuse corto + handoff `sin_respuesta`. Solo se
  calla ante un cierre (`app/cierres.py`, gemelo del CRM). Un `409
  dispatch_superado` NO es un fallo: el cliente escribió otra vez y contesta el
  despacho siguiente — silencio, sin handoff y sin guardar la respuesta.
- **Un turno sin CRM no se reintenta aquí.** Si el gate 2 no alcanza al CRM,
  `TurnoSinCrm` sube a la cola del despacho, que le pasa la conversación a una
  persona (handoff `error`) en cuanto el CRM conteste. Nunca se repite un
  turno que ya pensó o escribió: sería contestarle dos veces al lead.
- **Todo lo que sale a WhatsApp pasa por `app/formato.py`** (turno y
  seguimiento), y el historial guarda lo convertido: WhatsApp no pinta
  Markdown, y si el modelo se ve escribiéndolo lo sigue escribiendo. Las URL y
  los correos no se tocan nunca.
- **El candado de cierre no es para siempre.** Tras la despedida, el relleno
  (`es_relleno`) se contesta con silencio durante `STALL_COOLDOWN_HOURS`; un
  mensaje con contenido reabre en el acto, la fase vuelve a descubrimiento y
  los contadores cuentan desde `stall_since_message_id`. El cierre se anota en
  la ficha del CRM (`cierre_sin_rumbo`) y se borra al reabrir.
- **La identidad va en la forma del CRM**, tal como llega en el despacho
  (`contact.identity`): el teléfono canónico, `bsuid:<id>`, `ig:<id>`,
  `fb:<id>` o `tt:<id>`. No se reescribe: con otra forma, `/api/bot/context`
  da 404 y el lead nunca recibe respuesta.
- **`/health` da 200 mientras la base conteste.** `webhookDeMeta` es
  información para quien instala, no motivo para que Docker reinicie el
  contenedor. Y no lleva secretos ni URLs.
- **El webhook de Meta contesta 503, no 404** (`app/webhook_retirado.py`): una
  instalación que actualiza sin devolverle el webhook al CRM no pierde
  mensajes, porque Meta reintenta.
- **La agenda la manda el CRM.** Vocero registra la oferta contra la
  conversación (por eso `conversationId` va SIEMPRE en `get_availability`) y
  decide qué es reservable. `offered_slots` de Nea es un ESPEJO: sirve para
  etiquetar con el día en palabras y frenar alucinaciones antes del viaje de
  red. Si el CRM responde `slot_not_offered`, su lista gana y el espejo se
  resincroniza — no se discute.
- **La agenda puede no existir.** En Vocero va detrás de la bandera `AGENDA`,
  apagada por defecto: esos endpoints responden 404 **vacío** (un 404 con el
  sobre de error del CRM es otra cosa: no existe la conversación o la cita).
  Se sondea al arrancar y la respuesta caduca cada `AGENDA_PROBE_TTL_SECONDS`
  (`app/agenda.py`): encender o apagar la bandera en el CRM llega sin
  reiniciar Nea. Sin agenda no se le enseñan al modelo las herramientas de
  agendar y el prompt se lo dice.
- **No se ofrece lo que no hay con qué hacer.** Los recordatorios de la cita
  existen de dos maneras. Con la agenda v2 de Vocero Cloud
  (`supports_agenda_v2`) se piden por cita (`recordatorios_aceptados`
  obligatorio). Con Vocero raíz 070 los manda el CRM y Nea solo AVISA
  (`app/recordatorios.py`): se prometen únicamente con
  `agenda.recordatorios.activos: true` en el perfil,
  `contact.sinRecordatorios: false` en el contexto (que falte no basta),
  conversación de WhatsApp y cliente raíz — y solo los tiempos que todavía
  alcanzan antes de ESA cita. Ahí `recordatorios_aceptados` es opcional y
  solo sirve para el «no los quiero» (`recordatoriosAceptados: false`). Sin
  nada de eso, el prompt dice que no hay recordatorios. Un campo obligatorio
  en una herramienta es una pregunta que el modelo le va a hacer al lead.
- **Nea nunca manda un recordatorio.** Los manda el CRM (origen
  `automatico`). Quien contesta uno se entiende por
  `booking.next.recordatoriosEnviados` + `sede`: confirma → gracias; no
  puede → horarios y mover; cancelar sin fecha → el equipo (handoff).
- **Servicio y profesional los decide el CRM** (075). Sin `booking.servicios`
  en el contexto, `propose_slots` no pide servicio y todo queda como antes. Con
  servicios, `servicio_id` solo acepta ids de esa lista (otro → error sin
  llamar al CRM); un servicio que agenda el equipo (`bookable: false` o
  `motivoVacio=servicio_solo_personal`) pasa a una persona aunque el modelo se
  olvide del handoff. Con quién y dónde salen de la respuesta del CRM, nunca
  del modelo.
- **Las imágenes las manda el CRM** (076), y solo de los álbumes del perfil con
  `imagenes` encendida en `tools` (optativa: `tools` ausente no la enciende).
  `POST /api/bot/images` puede tardar minutos, pero el worker corta el turno a
  los 240 s: las esperas de un turno suman como mucho `TIEMPO_IMAGENES_S`
  (140 s) y con menos de `MINIMO_PARA_IMAGENES_S` por delante no se pide. Un
  error, una espera agotada o una respuesta en duda nunca tumban el turno: el
  modelo recibe qué decir (sin afirmar lo que no se sabe), no vuelve a pedir
  imágenes en ese turno y no hay traspaso. En Vocero Cloud no se ofrece.

## Definición de Hecho

Typecheck + pytest verdes son el piso. "Hecho" = self-test de comportamiento
end-to-end: conversación real multi-turno, camino feliz e infeliz, iterando
hasta verde. Prohibido delegar la prueba al dueño.

## Credenciales

Nuevas variables → `.env.example` con placeholder `REEMPLAZA_...` y guía
inline. Jamás secretos en el repo ni en logs.
