"""LLM_TRANSCRIBE_BASE_URL: las notas de voz van a un servicio propio."""
import httpx

from app.config import Settings
from app.llm import LlmPorElCrm, OpenAiLlm

VOZ = "http://whisper:8080/v1"


async def test_la_nota_va_al_servicio_propio_sin_la_llave_del_crm(respx_mock):
    ruta = respx_mock.post(f"{VOZ}/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": " Quiero una página. "})
    )
    llm = LlmPorElCrm(
        "http://crm.test", "llave-del-crm", None, model="m", transcribe_base_url=VOZ
    )
    assert await llm.transcribe(b"OggS", "audio/ogg") == "Quiero una página."
    assert "llave-del-crm" not in ruta.calls[0].request.headers["authorization"]


def test_sin_la_variable_el_audio_sigue_por_el_chat():
    llm = OpenAiLlm("k", "m", base_url="http://p.test/v1")
    assert llm._audio_por_chat is True
    assert llm._audio_client is llm._client


def test_con_servicio_propio_whisper_1_es_valido():
    por_chat = Settings(llm_api_key="", llm_transcribe_base_url="")
    propio = Settings(llm_api_key="", llm_transcribe_base_url=VOZ)
    assert por_chat.modelo_de_transcripcion != "whisper-1"
    assert propio.modelo_de_transcripcion == "whisper-1"
