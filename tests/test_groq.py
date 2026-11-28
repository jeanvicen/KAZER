"""Groq como KAZ 1.1: o esforço escolhido troca o modelo, e só o servidor decide qual.

Um servidor HTTP local imita `/chat/completions` (SSE) e registra o que recebeu:
o teste prova modelo por nível, cabeçalho de autorização, raciocínio escondido,
reserva quando um modelo some, e que a chave nunca vaza.
"""

import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from kazer.brain.model_provider import (
    CancelToken,
    GenerationRequest,
    GroqProvider,
    Part,
    ProviderError,
    ToolCall,
    ToolDef,
    Turn,
    build_provider,
    parse_tier,
)
from kazer.chat.documents import render_pdf
from kazer.config.settings import Settings
from kazer.security.secrets import SecretProvider
from tests.test_chat import Env, send

KEY = "gsk_test_chave_que_nunca_pode_vazar"


class Groq(BaseHTTPRequestHandler):
    """Imita a API da Groq. `gone` lista modelos que respondem como aposentados."""

    seen: list[dict[str, Any]] = []
    auth: list[str] = []
    gone: set[str] = set()
    busy: set[str] = set()
    too_large: set[str] = set()
    tool_fail: set[str] = set()  # 400 tool_use_failed (enquanto houver ferramentas)
    stream_fail: set[str] = set()  # 200 e depois erro no meio do stream
    extra_headers: dict[str, str] = {}
    status: int = 200

    def log_message(self, *args: Any) -> None:  # noqa: D102
        pass

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        Groq.seen.append(body)
        Groq.auth.append(self.headers.get("authorization", ""))
        if Groq.status != 200 or body["model"] in Groq.busy:
            self.send_response(Groq.status if Groq.status != 200 else 429)
            self.send_header("Retry-After", "7")
            self.end_headers()
            return
        if body["model"] in Groq.tool_fail and body.get("tool_choice") != "none":
            payload = json.dumps({"error": {"code": "tool_use_failed", "message": "x"}})
            self.send_response(400)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload.encode())
            return
        if body["model"] in Groq.stream_fail:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            error = {"error": {"code": "tool_use_failed", "message": "Failed to call a function"}}
            self.wfile.write(f"data: {json.dumps(error)}\n\n".encode())
            return
        if body["model"] in Groq.too_large:
            payload = json.dumps(
                {"error": {"message": "Request too large for model on tokens per minute (TPM):"
                           " Limit 6000, Requested 34087, please reduce your message size"}}
            )
            self.send_response(413)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload.encode())
            return
        if body["model"] in Groq.gone:
            payload = json.dumps({"error": {"code": "model_decommissioned", "message": "x"}})
            self.send_response(400)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload.encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        for name, value in Groq.extra_headers.items():
            self.send_header(name, value)
        self.end_headers()
        chunks = [
            {"choices": [{"delta": {"reasoning": "segredo do raciocínio"}}]},
            {"choices": [{"delta": {"content": f"resposta de {body['model']}"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def groq_url() -> Iterator[str]:
    Groq.seen, Groq.auth, Groq.gone, Groq.status = [], [], set(), 200
    Groq.busy, Groq.too_large, Groq.extra_headers = set(), set(), {}
    Groq.tool_fail, Groq.stream_fail = set(), set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Groq)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/openai/v1"
    finally:
        server.shutdown()
        server.server_close()


def provider(url: str, **kwargs: Any) -> GroqProvider:
    defaults: dict[str, Any] = {
        "base_url": url,
        "api_key": KEY,
        "tiers": {
            "baixo": "small-model",
            "medio": "mid-model:medium",
            "alto": "big-model,backup-model:high",
            "max": "huge-model:high",
        },
        "vision_model": "",
        "max_tokens": 0,
        "timeout": 10.0,
    }
    return GroqProvider(**{**defaults, **kwargs})


def ask(p: GroqProvider, effort: str, *parts: Part) -> str:
    request = GenerationRequest(
        system="s",
        turns=(Turn("user", parts or (Part("text", "oi"),)),),
        effort=effort,
    )
    events = list(p.stream(request, CancelToken()))
    return "".join(e.text for e in events if e.kind == "text")


# ---------- Esforço troca o modelo ----------


def test_each_effort_picks_its_own_model(groq_url: str) -> None:
    p = provider(groq_url)
    assert ask(p, "low") == "resposta de small-model"
    assert ask(p, "medium") == "resposta de mid-model"
    assert ask(p, "high") == "resposta de big-model"
    assert ask(p, "max") == "resposta de huge-model"
    models = [b["model"] for b in Groq.seen]
    assert models == ["small-model", "mid-model", "big-model", "huge-model"]


def test_unknown_or_disabled_effort_falls_to_the_lowest(groq_url: str) -> None:
    p = provider(groq_url)
    # "xhigh" não está na tabela do ambiente: cai no mais baixo, nunca em erro.
    assert ask(p, "xhigh") == "resposta de small-model"


def test_reasoning_is_requested_but_never_shown(groq_url: str) -> None:
    p = provider(groq_url)
    turn = Turn("user", (Part("text", "oi"),))
    request = GenerationRequest(system="s", turns=(turn,), effort="medium")
    events = list(p.stream(request, CancelToken()))
    body = Groq.seen[-1]
    assert body["reasoning_effort"] == "medium"
    # Pede ao provedor para não devolver o raciocínio cru.
    assert body["include_reasoning"] is False
    assert body["stream"] is True
    # Modelo sem nível de raciocínio não recebe parâmetro que ele pode recusar.
    ask(p, "low")
    assert "reasoning_effort" not in Groq.seen[-1]
    assert events  # a resposta chegou
    # O servidor de teste manda o raciocínio mesmo assim: o KAZER o descarta.
    assert all(e.kind != "thinking" for e in events)
    assert "segredo do raciocínio" not in "".join(e.text for e in events)


def test_the_key_goes_in_the_header_only(groq_url: str) -> None:
    p = provider(groq_url)
    ask(p, "low")
    assert Groq.auth[-1] == f"Bearer {KEY}"
    assert KEY not in json.dumps(Groq.seen[-1])
    assert KEY not in repr(p) and KEY not in str(p.__dict__.get("_tiers"))


# ---------- Modelo aposentado ----------


def test_a_retired_model_falls_back_to_the_next_in_the_chain(groq_url: str) -> None:
    Groq.gone = {"big-model"}
    p = provider(groq_url)
    assert ask(p, "high") == "resposta de backup-model"
    assert [b["model"] for b in Groq.seen] == ["big-model", "backup-model"]


def test_when_the_whole_chain_is_gone_the_error_is_generic(groq_url: str) -> None:
    Groq.gone = {"small-model"}
    p = provider(groq_url)
    with pytest.raises(ProviderError) as caught:
        ask(p, "low")
    assert caught.value.code == "model_error"


def test_rate_limit_tries_the_rest_of_the_chain_then_keeps_its_wait(groq_url: str) -> None:
    Groq.status = 429
    p = provider(groq_url)
    p.busy_wait = 0  # espera maior que o teto: avisa já, sem prender a pessoa
    with pytest.raises(ProviderError) as caught:
        ask(p, "high")
    assert (caught.value.code, caught.value.retry_after) == ("model_busy", 7.0)
    assert [b["model"] for b in Groq.seen] == ["big-model", "backup-model"]


# ---------- Governador de limites ----------


def test_a_model_that_said_429_is_skipped_until_it_cools_down(groq_url: str) -> None:
    Groq.busy = {"big-model"}
    p = provider(groq_url)
    assert ask(p, "high") == "resposta de backup-model"
    Groq.seen.clear()
    # Na próxima mensagem o KAZER nem bate no modelo cheio: vai direto ao livre.
    assert ask(p, "high") == "resposta de backup-model"
    assert [b["model"] for b in Groq.seen] == ["backup-model"]


def test_the_answer_size_fits_the_models_tokens_per_minute(groq_url: str) -> None:
    Groq.extra_headers = {"x-ratelimit-limit-tokens": "5000"}
    p = provider(groq_url, tiers={"baixo": "openai/gpt-oss-120b"})
    ask(p, "low")
    first = Groq.seen[-1]["max_completion_tokens"]
    assert first <= 8_000 - 300  # TPM grátis conhecido do modelo
    ask(p, "low")
    # Depois de ler o cabeçalho, o teto segue o limite real (5000) e nunca o estoura.
    assert Groq.seen[-1]["max_completion_tokens"] <= 5000 - 300


def test_request_too_large_moves_on_and_learns_the_limit(groq_url: str) -> None:
    Groq.too_large = {"big-model"}
    p = provider(groq_url)
    assert ask(p, "high") == "resposta de backup-model"
    assert p.governor.tpm("big-model") == 6000


def test_light_chat_starts_on_models_with_spare_quota(groq_url: str) -> None:
    p = provider(
        groq_url,
        tiers={"baixo": "openai/gpt-oss-120b:auto,meta-llama/llama-4-scout-17b-16e-instruct"},
    )
    assert ask(p, "low") == "resposta de meta-llama/llama-4-scout-17b-16e-instruct"
    request = GenerationRequest(
        system="s",
        turns=(Turn("user", (Part("text", "Crie um jogo de carro completo em HTML"),)),),
    )
    out = "".join(e.text for e in p.stream(request, CancelToken()) if e.kind == "text")
    assert out == "resposta de openai/gpt-oss-120b"


def test_background_tasks_use_the_small_model(groq_url: str) -> None:
    p = provider(groq_url)
    request = GenerationRequest(
        system="s", turns=(Turn("user", (Part("text", "título"),)),), light=True
    )
    list(p.stream(request, CancelToken()))
    assert Groq.seen[-1]["model"] == "llama-3.1-8b-instant"
    assert Groq.seen[-1]["max_completion_tokens"] <= 160


def test_rate_limit_durations_are_parsed() -> None:
    from kazer.brain.groq_limits import parse_duration

    assert parse_duration("2m59.56s") == pytest.approx(179.56)
    assert parse_duration("7.66s") == pytest.approx(7.66)
    assert parse_duration("450ms") == pytest.approx(0.45)
    assert parse_duration("1h2m") == pytest.approx(3720)
    assert parse_duration("12") == 12
    assert parse_duration("lixo") == 0


def test_a_busy_model_falls_to_the_next_one_without_an_error(groq_url: str) -> None:
    Groq.busy = {"big-model"}
    p = provider(groq_url)
    assert ask(p, "high") == "resposta de backup-model"


# ---------- Imagem ----------


def test_images_use_the_vision_model_only_when_configured(groq_url: str) -> None:
    image = Part("image", media_type="image/png", data=b"\x89PNG")
    with_vision = provider(groq_url, vision_model="eyes-model")
    assert ask(with_vision, "low", Part("text", "veja"), image) == "resposta de eyes-model"
    assert with_vision.capabilities.images is True
    assert provider(groq_url).capabilities.images is False


# ---------- Montagem ----------


def test_tier_parsing_ignores_garbage() -> None:
    assert parse_tier("a:low, b ,, bad model, c:weird") == [
        ("a", {"reasoning_effort": "low", "include_reasoning": False}),
        ("b", {}),
        ("c", {}),
    ]


class Env2(SecretProvider):
    def __init__(self, **values: str) -> None:
        self.values = values

    def get_secret(self, name: str, *, scope: str) -> str:
        if name not in self.values or scope != "model":
            raise LookupError(name)
        return self.values[name]


def test_build_provider_needs_the_key_not_a_model_name() -> None:
    settings = Settings(environment="test", model_provider="groq")
    assert settings.model_blockers == []
    assert build_provider(settings, Env2()) is None
    built = build_provider(settings, Env2(GROQ_API_KEY=KEY))
    assert isinstance(built, GroqProvider)
    assert built.capabilities.efforts == ("baixo",)
    assert KEY not in repr(built)


def test_environment_overrides_a_single_tier() -> None:
    settings = Settings(
        environment="test", model_provider="groq", groq_tiers={"alto": "outro-modelo:low"}
    )
    built = build_provider(settings, Env2(GROQ_API_KEY=KEY))
    assert isinstance(built, GroqProvider)
    chain = built._tiers["alto"]
    assert chain[0][0] == "outro-modelo"
    # Os outros níveis continuam com o padrão.
    assert built._tiers["max"][0][0].startswith("openai/gpt-oss-120b")


# ---------- Pelo chat ----------


@pytest.fixture
def make_env(tmp_path: Path) -> Callable[..., Env]:
    def build(prov: Any, **kwargs: Any) -> Env:
        return Env(tmp_path, prov, **kwargs)

    return build


def test_the_browser_only_sees_the_efforts_the_server_offers(
    groq_url: str, make_env: Callable[..., Env]
) -> None:
    env = make_env(provider(groq_url))
    with env.client() as client:
        env.signed_in(client, "ana@example.com")
        config = client.get("/api/chat/config").json()
        assert [e["id"] for e in config["efforts"]] == ["baixo"]

        # Esforço fora da oferta é recusado no servidor, não só escondido.
        bad = client.post(
            "/api/chat", json={"client_id": "abcdefgh1", "content": "oi", "effort": "medio"}
        )
        assert (bad.status_code, bad.json()["error"]) == (400, "invalid_effort")
        # E o navegador nunca escolhe um modelo por fora.
        sneaky = client.post(
            "/api/chat",
            json={"client_id": "abcdefgh2", "content": "oi", "model": "huge-model"},
        )
        assert sneaky.json()["error"] == "invalid_model"


def test_kaz_1_1_uses_only_the_low_effort_model(
    groq_url: str, make_env: Callable[..., Env]
) -> None:
    env = make_env(provider(groq_url))
    with env.client() as client:
        env.signed_in(client, "ana@example.com")
        stream = send(client, "pergunta leve", effort="baixo")
        assert stream[-1]["reply"]["content"] == "resposta de small-model"
        # O raciocínio cru nunca chegou à tela.
        assert "segredo do raciocínio" not in json.dumps(stream)



# ---------- Erros reais da Groq em pesquisa ----------

SEARCH_TOOL = ToolDef(name="buscar_web", description="busca", schema={"type": "object"})


def _search_request(**kwargs: Any) -> GenerationRequest:
    return GenerationRequest(
        system="s",
        turns=(Turn("user", (Part("text", "pesquisa o preço do iphone 17"),)),),
        tools=(SEARCH_TOOL,),
        **kwargs,
    )


def _answer(p: GroqProvider, request: GenerationRequest) -> str:
    return "".join(e.text for e in p.stream(request, CancelToken()) if e.kind == "text")


def test_a_tool_call_error_in_the_middle_of_the_stream_switches_model(groq_url: str) -> None:
    Groq.stream_fail = {"big-model"}
    p = provider(groq_url)
    assert _answer(p, _search_request(effort="high")) == "resposta de backup-model"


def test_malformed_tool_calls_everywhere_still_get_an_answer(groq_url: str) -> None:
    Groq.tool_fail = {"big-model", "backup-model"}
    p = provider(groq_url)
    assert _answer(p, _search_request(effort="high")) == "resposta de big-model"
    assert Groq.seen[-1]["tool_choice"] == "none"


def test_after_searching_it_thinks_little_and_writes(groq_url: str) -> None:
    p = provider(groq_url, tiers={"baixo": "openai/gpt-oss-120b:auto"})
    call = ToolCall(id="c1", name="buscar_web", arguments={"q": "iphone"})
    request = GenerationRequest(
        system="s",
        turns=(
            Turn("user", (Part("text", "pesquisa o preço do iphone 17 e explica tudo"),)),
            Turn("assistant", (), calls=(call,)),
            Turn("user", (), results=(("c1", "R$ 7.999"),)),
        ),
        tools=(SEARCH_TOOL,),
    )
    _answer(p, request)
    assert Groq.seen[-1]["reasoning_effort"] == "low"


def test_a_prompt_too_big_for_thinking_room_goes_to_a_roomier_model(groq_url: str) -> None:
    p = provider(
        groq_url,
        tiers={"baixo": "openai/gpt-oss-120b:high,meta-llama/llama-4-scout-17b-16e-instruct"},
    )
    big = GenerationRequest(
        system="x" * 16_000, turns=(Turn("user", (Part("text", "Crie um app completo"),)),)
    )
    assert _answer(p, big) == "resposta de meta-llama/llama-4-scout-17b-16e-instruct"



def test_chat_upload_falls_back_to_local_pdf_text_before_groq(
    groq_url: str, tmp_path: Path
) -> None:
    """PDF aceito e extraído antes do pedido; Groq nunca recebe documento bruto."""
    from tests.test_chat import PNG

    p = provider(groq_url, tiers={"baixo": "pdf-fallback-integration"})
    env = Env(tmp_path, p)
    pdf = render_pdf("# Relatório\nO dado é 42%.")
    with env.client() as client:
        env.signed_in(client, "pdf-reader@example.com")
        uploaded = client.post(
            "/api/attachments",
            content=pdf,
            headers={"Content-Type": "application/pdf", "X-File-Name": "relatorio.pdf"},
        )
        assert uploaded.status_code == 201, uploaded.text
        attachment = uploaded.json()["attachment"]

        # A correção de PDF não enfraquece a checagem de imagens.
        image = client.post(
            "/api/attachments",
            content=PNG,
            headers={"Content-Type": "image/png", "X-File-Name": "foto.png"},
        )
        assert (image.status_code, image.json()["error"]) == (415, "images_unavailable")

        response = client.post(
            "/api/chat",
            json={
                "content": "Resuma o PDF",
                "client_id": "pdf-fallback-integration-1",
                "attachments": [attachment["id"]],
            },
        )
        assert response.status_code == 200, response.text
        chat_body = next(
            body
            for body in reversed(Groq.seen)
            if any(
                message.get("role") == "user"
                and "O dado é 42%." in str(message.get("content"))
                for message in body["messages"]
            )
        )
        prompt = json.dumps(chat_body["messages"], ensure_ascii=False)
        assert "O dado é 42%." in prompt
        assert "application/pdf" not in prompt
