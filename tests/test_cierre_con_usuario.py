"""Claude sube los `system`: la petición no puede terminar en el asistente."""
from types import SimpleNamespace

from app.llm import OpenAiLlm, cerrar_con_usuario


def test_la_correccion_tras_el_asistente_viaja_como_usuario():
    original = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "hola"},
        {"role": "assistant", "content": "borrador"},
        {"role": "system", "content": "corrige"},
    ]
    out = cerrar_con_usuario(original)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "user"]
    assert "corrige" in out[-1]["content"]
    assert original[-1]["role"] == "system"  # la lista de quien llama no se toca


def test_las_demas_conversaciones_salen_identicas():
    for final in (
        [{"role": "user", "content": "hola"}],
        [{"role": "user", "content": "hola"}, {"role": "system", "content": "alerta"}],
        [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "{}"},
        ],
        [{"role": "system", "content": "solo"}],
    ):
        assert cerrar_con_usuario(final) == final


async def test_complete_manda_la_conversacion_cerrada(monkeypatch):
    visto = {}

    async def create(**kw):
        visto.update(kw)
        msg = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    llm = OpenAiLlm("k", "m")
    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    await llm.complete(
        [{"role": "assistant", "content": "a"}, {"role": "system", "content": "b"}]
    )
    assert visto["messages"][-1]["role"] == "user"
