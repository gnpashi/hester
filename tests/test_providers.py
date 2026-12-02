"""Model providers besides OpenRouter: Anthropic directly, OpenAI, Ollama, any OpenAI-compatible server."""

from types import SimpleNamespace

import pytest

from agent.models import (AnthropicClient, ModelConfig, OpenAICompatibleClient, OpenRouterClient, Reader,
                          anthropic_model_id, make_client)
from agent.schemas import ModelOutputError

TRIAGE = '{"summary": "s", "needs_reply": false, "category": "work"}'


def ok(text):
    return 200, {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}


def test_config_checks_the_provider_and_picks_the_key():
    assert ModelConfig().key_env == "OPENROUTER_API_KEY"
    assert ModelConfig(provider="anthropic").key_env == "ANTHROPIC_API_KEY"
    assert ModelConfig(provider="ollama").key_env is None
    assert ModelConfig(provider="openai", api_key_env="MY_KEY").key_env == "MY_KEY"
    with pytest.raises(ValueError):
        ModelConfig(provider="gemini")
    with pytest.raises(ValueError):
        ModelConfig(provider="openai-compatible")  # needs base_url


def test_make_client_picks_the_class(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    assert isinstance(make_client(ModelConfig()), OpenRouterClient)
    assert isinstance(make_client(ModelConfig(provider="ollama")), OpenAICompatibleClient)
    assert isinstance(make_client(ModelConfig(provider="anthropic")), AnthropicClient)


def test_openai_request_shape(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    sent = []

    def post(url, headers, body, timeout):
        sent.append((url, headers, body))
        return ok(TRIAGE)

    client = OpenAICompatibleClient(ModelConfig(provider="openai", model="gpt-5.5"), post=post)
    out = Reader(client).extract("hello", "triage_v1")
    url, headers, body = sent[0]
    assert out["category"] == "work" and url == "https://api.openai.com/v1/chat/completions"
    assert headers["Authorization"] == "Bearer test-only" and body["model"] == "gpt-5.5"
    assert "max_completion_tokens" in body and "provider" not in body
    assert body["response_format"]["json_schema"]["strict"] is True


def test_ollama_needs_no_key_and_says_when_it_is_down():
    sent = []

    def post(url, headers, body, timeout):
        sent.append((url, headers, body))
        return ok("hi")

    client = OpenAICompatibleClient(ModelConfig(provider="ollama", model="qwen3:14b"), post=post)
    assert client.complete(model="qwen3:14b", system="s", user="u", effort="low") == "hi"
    assert sent[0][0] == "http://localhost:11434/v1/chat/completions" and "Authorization" not in sent[0][1]
    assert "max_tokens" in sent[0][2]

    def down(url, headers, body, timeout):
        raise ConnectionRefusedError("refused")

    with pytest.raises(ModelOutputError, match="can't reach"):
        OpenAICompatibleClient(ModelConfig(provider="ollama"), post=down).complete(
            model="m", system="s", user="u", effort="low")


def test_openai_compatible_retries_then_reports():
    calls = []

    def post(url, headers, body, timeout):
        calls.append(url)
        return 503, {"error": {"message": "busy"}}

    cfg = ModelConfig(provider="openai-compatible", base_url="http://gpu.local:8000/v1/", api_key_env="NONE_SET")
    client = OpenAICompatibleClient(cfg, post=post, sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="NONE_SET"):
        client.complete(model="m", system="s", user="u", effort="low")
    cfg2 = ModelConfig(provider="ollama", base_url="http://gpu.local:8000/v1/")
    with pytest.raises(ModelOutputError, match="busy"):
        OpenAICompatibleClient(cfg2, post=post, sleep=lambda s: None).complete(
            model="m", system="s", user="u", effort="low")
    assert len(calls) == 3 and calls[0] == "http://gpu.local:8000/v1/chat/completions"


class FakeAnthropic:
    """Stands in for anthropic.Anthropic: messages.stream(...) as a context manager."""

    def __init__(self, text=TRIAGE, stop="end_turn"):
        self.calls, self.text, self.stop = [], text, stop
        self.messages = self

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(stop_reason=self.stop,
                                  content=[SimpleNamespace(type="text", text=self.text)])
        return _Ctx(message)


class _Ctx:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.message


def test_anthropic_uses_structured_output_and_effort():
    fake = FakeAnthropic()
    client = AnthropicClient(ModelConfig(provider="anthropic"), client=fake)
    out = Reader(client).extract("hello", "triage_v1")
    call = fake.calls[0]
    assert out["needs_reply"] is False and call["model"] == "claude-opus-5-5"
    assert call["output_config"]["effort"] == "low" and call["output_config"]["format"]["type"] == "json_schema"
    assert call["messages"] == [{"role": "user", "content": call["messages"][0]["content"]}]
    assert "thinking" not in call and "temperature" not in call


@pytest.mark.parametrize("stop, error", [("refusal", "declined"), ("max_tokens", "cut off")])
def test_anthropic_stop_reasons(stop, error):
    client = AnthropicClient(ModelConfig(provider="anthropic"), client=FakeAnthropic(stop=stop))
    with pytest.raises(ModelOutputError, match=error):
        client.complete(model="claude-haiku-5-5", system="s", user="u", effort="low")


def test_model_ids():
    assert anthropic_model_id("anthropic/claude-sonnet-5.5") == "claude-sonnet-5-5"
    assert anthropic_model_id("claude-opus-5-5") == "claude-opus-5-5"
