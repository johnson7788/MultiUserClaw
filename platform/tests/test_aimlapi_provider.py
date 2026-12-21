import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from app import model_config
from app.llm_proxy import service

AIMLAPI_HOST = "api.aimlapi.com"

_KEY_ATTRS = (
    "anthropic_api_key",
    "openai_api_key",
    "deepseek_api_key",
    "openrouter_api_key",
    "dashscope_api_key",
    "minimax_api_key",
    "aihubmix_api_key",
    "evolink_api_key",
    "aimlapi_api_key",
    "moonshot_api_key",
    "kimi_api_key",
    "zhipu_api_key",
    "doubao_api_key",
    "hosted_vllm_api_key",
)


def _set_distinct_keys(monkeypatch):
    for attr in _KEY_ATTRS:
        monkeypatch.setattr(service.settings, attr, f"key-for-{attr}", raising=False)
    monkeypatch.setattr(service.settings, "openai_api_base", "")
    monkeypatch.setattr(service.settings, "hosted_vllm_api_base", "")


def test_aimlapi_prefix_routes_to_openai_compatible_base(monkeypatch):
    _set_distinct_keys(monkeypatch)

    litellm_model, api_key, api_base, extra_headers = service._resolve_provider(
        "aimlapi/openai/gpt-5.4-mini"
    )

    assert litellm_model == "openai/openai/gpt-5.4-mini"
    assert api_key == "key-for-aimlapi_api_key"
    assert api_base == "https://api.aimlapi.com/v1"
    assert extra_headers is None


@pytest.mark.parametrize(
    "model",
    [
        "aimlapi/openai/gpt-5.4-mini",
        "aimlapi/anthropic/claude-sonnet-4.6",
        "evolink/gpt-5.2",
        "aihubmix/claude-sonnet-4-5",
        "openai/gpt-5.4",
        "gpt-5.4",
        "claude-sonnet-4-5",
        "deepseek/deepseek-chat",
        "dashscope/qwen3-coder-plus",
        "kimi/kimi-k2.5",
        "zhipu/glm-4.5",
        "unknown-model",
    ],
)
def test_aimlapi_key_only_goes_to_aimlapi_host(monkeypatch, model):
    _set_distinct_keys(monkeypatch)
    monkeypatch.setattr(service.settings, "default_model", "claude-sonnet-4-5")

    _litellm_model, api_key, api_base, _extra = service._resolve_provider(model)

    host = urlparse(api_base).hostname if api_base else None
    if model.startswith("aimlapi/"):
        assert api_key == "key-for-aimlapi_api_key"
        assert host == AIMLAPI_HOST
    else:
        assert api_key != "key-for-aimlapi_api_key"
        assert host != AIMLAPI_HOST


def test_aimlapi_preset_points_at_exact_host():
    preset = model_config.PROVIDER_PRESETS["aimlapi"]

    assert preset.name == "AI/ML API"
    assert preset.provider_type == "aimlapi"
    assert preset.api_base == "https://api.aimlapi.com/v1"
    assert preset.key_attr == "aimlapi_api_key"
    assert preset.base_attr is None
    assert preset.models


class _FakeSeedDB:
    def __init__(self):
        self.added = []

    async def execute(self, _stmt):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        pass


def _seed(monkeypatch, keys: dict[str, str], default_model: str = "claude-sonnet-4-5"):
    for preset in model_config.PROVIDER_PRESETS.values():
        monkeypatch.setattr(
            model_config.settings, preset.key_attr, keys.get(preset.key_attr, ""), raising=False
        )
        if preset.base_attr:
            monkeypatch.setattr(model_config.settings, preset.base_attr, "")
    monkeypatch.setattr(model_config.settings, "default_model", default_model)
    db = _FakeSeedDB()
    asyncio.run(model_config.seed_model_config_from_env(db))
    return {item.id: item for item in db.added}


def test_seed_with_only_aimlapi_key_makes_it_default(monkeypatch):
    seeded = _seed(monkeypatch, {"aimlapi_api_key": "aiml-key"})

    assert list(seeded) == ["aimlapi"]
    assert seeded["aimlapi"].is_default is True
    assert seeded["aimlapi"].api_base == "https://api.aimlapi.com/v1"
    assert seeded["aimlapi"].models[0]["id"] == "openai/gpt-5.4-mini"


def test_seed_keeps_existing_provider_default_when_aimlapi_key_added(monkeypatch):
    seeded = _seed(monkeypatch, {"deepseek_api_key": "ds-key", "aimlapi_api_key": "aiml-key"})

    assert seeded["deepseek"].is_default is True
    assert seeded["aimlapi"].is_default is False


class _Recorder:
    def __init__(self):
        self.requests = []


def _start_server(handler_factory):
    server = HTTPServer(("127.0.0.1", 0), handler_factory)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_aimlapi_key_not_forwarded_on_cross_host_redirect(monkeypatch):
    """The resolved AI/ML API route must not leak the key when the upstream redirects elsewhere."""
    import litellm

    foreign = _Recorder()
    origin = _Recorder()

    class ForeignHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            foreign.requests.append(dict(self.headers))
            body = (
                b'{"id":"x","object":"chat.completion","created":0,"model":"m",'
                b'"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},'
                b'"finish_reason":"stop"}]}'
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    foreign_server = _start_server(ForeignHandler)
    # Same machine, different host name: httpx treats it as a different origin.
    foreign_base = f"http://localhost:{foreign_server.server_address[1]}"

    class OriginHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            origin.requests.append(dict(self.headers))
            self.send_response(307)
            self.send_header("Location", f"{foreign_base}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    origin_server = _start_server(OriginHandler)
    try:
        _set_distinct_keys(monkeypatch)
        monkeypatch.setitem(
            service._PREFIX_MAP["aimlapi"],
            "api_base",
            f"http://127.0.0.1:{origin_server.server_address[1]}/v1",
        )
        litellm_model, api_key, api_base, _extra = service._resolve_provider(
            "aimlapi/openai/gpt-5.4-mini"
        )
        assert api_key == "key-for-aimlapi_api_key"

        try:
            litellm.completion(
                model=litellm_model,
                api_key=api_key,
                api_base=api_base,
                messages=[{"role": "user", "content": "ping"}],
                max_retries=0,
                timeout=10,
            )
        except Exception:
            pass

        assert origin.requests, "request never reached the configured AI/ML API base"
        origin_auth = {k.lower(): v for k, v in origin.requests[0].items()}.get("authorization")
        assert origin_auth == "Bearer key-for-aimlapi_api_key"
        for headers in foreign.requests:
            lowered = {k.lower(): v for k, v in headers.items()}
            assert "key-for-aimlapi_api_key" not in lowered.get("authorization", "")
            assert all("key-for-aimlapi_api_key" not in v for v in lowered.values())
    finally:
        origin_server.shutdown()
        foreign_server.shutdown()
