from __future__ import annotations

import json
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pytest

from app import secrets_store
from app.api import settings as settings_api
from app.config import settings
from app.services import ai_provider
from app.services.ai_provider import (
    AIProviderConfigSnapshot,
    _format_openai_error,
    _is_temperature_rejected,
    normalize_openai_base_url,
    probe_openai_profile_connection,
)


@pytest.fixture(autouse=True)
def _isolate_ai_profiles(tmp_path, monkeypatch):
    """Ensure tests in this module run in an isolated environment without local profiles."""
    from app.services import ai_key_profiles
    monkeypatch.setattr(ai_key_profiles, "_profiles_path", lambda: tmp_path / "empty_profiles.json")
    monkeypatch.setattr(ai_key_profiles, "_secrets_path", lambda: tmp_path / "empty_secrets.json")


def test_normalize_openai_base_url_adds_v1_for_root_gateway():
    assert normalize_openai_base_url("http://ai.zedbox.cn:8080") == "http://ai.zedbox.cn:8080/v1"


@pytest.mark.asyncio
async def test_glm_connection_probe_accepts_length_completion(monkeypatch):
    create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="length",
            message=SimpleNamespace(content=""),
        )],
        usage=SimpleNamespace(completion_tokens=32),
    ))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *args, **kwargs: client)
    cfg = AIProviderConfigSnapshot(
        provider="openai_compat",
        model="glm-4.7",
        api_key="glm-test-secret",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        max_output_tokens=1,
    )

    result = await probe_openai_profile_connection(cfg)

    assert result == {
        "ok": True,
        "http_status": 200,
        "finish_reason": "length",
        "output_tokens": 32,
        "responded": True,
    }
    kwargs = create.await_args.kwargs
    assert kwargs["model"] == "glm-4.7"
    assert kwargs["messages"] == [{"role": "user", "content": "Reply exactly with: OK"}]
    assert kwargs["max_tokens"] == 32
    assert kwargs["temperature"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "detail", "error_code"), [
    (401, "invalid api key", "AUTH_ERROR"),
    (403, "forbidden", "AUTH_ERROR"),
    (400, "invalid model glm-missing", "INVALID_MODEL"),
    (404, "not found", "ENDPOINT_ERROR"),
    (429, "rate limited", "RATE_LIMITED"),
    (503, "unavailable", "PROVIDER_UNAVAILABLE"),
])
async def test_connection_probe_maps_provider_errors(monkeypatch, status, detail, error_code):
    class ProviderError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.status_code = status
            self.body = {"error": {"message": detail}}

    create = AsyncMock(side_effect=ProviderError(detail))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *args, **kwargs: client)
    cfg = AIProviderConfigSnapshot(
        provider="openai_compat",
        model="model",
        api_key="secret",
        base_url="https://provider.example/v1",
    )

    result = await probe_openai_profile_connection(cfg)

    assert result["ok"] is False
    assert result["error_code"] == error_code
    assert result["http_status"] == status


@pytest.mark.asyncio
async def test_connection_probe_never_returns_the_raw_key(monkeypatch):
    secret = "secret-that-provider-echoed"

    class ProviderError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.status_code = 401
            self.body = {"error": {"message": f"invalid credential {secret}"}}

    create = AsyncMock(side_effect=ProviderError("invalid credential"))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *args, **kwargs: client)
    cfg = AIProviderConfigSnapshot(
        provider="openai_compat",
        model="model",
        api_key=secret,
        base_url="https://provider.example/v1",
    )

    result = await probe_openai_profile_connection(cfg)

    assert secret not in str(result)


def test_normalize_openai_base_url_preserves_v1_base():
    assert normalize_openai_base_url("http://ai.zedbox.cn:8080/v1") == "http://ai.zedbox.cn:8080/v1"


def test_normalize_openai_base_url_strips_chat_completions_path():
    assert normalize_openai_base_url("http://ai.zedbox.cn:8080/v1/chat/completions") == "http://ai.zedbox.cn:8080/v1"


def test_normalize_openai_base_url_preserves_glm_v4():
    """智譜 GLM 用 /api/paas/v4, 不能強制補成 /v4/v1 (會 404)。"""
    assert normalize_openai_base_url("https://open.bigmodel.cn/api/paas/v4") == "https://open.bigmodel.cn/api/paas/v4"


def test_normalize_openai_base_url_strips_chat_completions_from_glm_v4():
    """使用者填完整 /v4/chat/completions 時, 去掉後綴正規化化為 /v4。"""
    assert normalize_openai_base_url("https://open.bigmodel.cn/api/paas/v4/chat/completions") == "https://open.bigmodel.cn/api/paas/v4"


def test_normalize_openai_base_url_preserves_other_version_segments():
    """其它非 v1 版本號 (/v2 等) 也應保持原樣。"""
    assert normalize_openai_base_url("https://example.com/api/v2") == "https://example.com/api/v2"


def test_normalize_openai_base_url_strips_trailing_slash():
    assert normalize_openai_base_url("https://open.bigmodel.cn/api/paas/v4/") == "https://open.bigmodel.cn/api/paas/v4"


def test_format_openai_error_hides_html_gateway_body():
    response = httpx.Response(
        504,
        headers={"content-type": "text/html; charset=utf-8"},
        text="<!DOCTYPE html><html><body><h1>Gateway Timeout</h1></body></html>",
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.InternalServerError("gateway timeout", response=response, body=response.text)

    message = _format_openai_error(exc)

    assert message == "AI 服務請求失敗(504): AI 服務端超時, 請稍後重試或檢查 AI Base URL / 網路"
    assert "html" not in message.lower()
    assert "Gateway Timeout" not in message


def test_format_openai_error_prefers_upstream_detail_when_available():
    """有可讀的來源 detail 時優先回傳, 而不是用 400 通用文案吞掉。"""
    response = httpx.Response(
        400,
        json={"error": {"message": "model context length exceeded"}},
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.BadRequestError(
        "bad request",
        response=response,
        body={"error": {"message": "model context length exceeded"}},
    )

    message = _format_openai_error(exc)

    assert message == "AI 服務請求失敗(400): model context length exceeded"


def test_format_openai_error_falls_back_to_status_message_without_detail():
    """來源無可讀 detail (如 HTML 閘道頁) 時, 才回落到 400 通用文案。"""
    response = httpx.Response(
        400,
        headers={"content-type": "text/html; charset=utf-8"},
        text="<!DOCTYPE html><html></html>",
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.BadRequestError("bad request", response=response, body=None)

    message = _format_openai_error(exc)

    assert message == "AI 服務請求失敗(400): 請求參數無效, 請檢查模型名稱和上下文長度"


def test_is_temperature_rejected_matches_moonshot_message():
    """Moonshot 對 reasoning 模型報 'only 1 is allowed for this model'。"""
    response = httpx.Response(
        400,
        json={"error": {"message": "invalid temperature: only 1 is allowed for this model"}},
        request=httpx.Request("POST", "https://api.moonshot.cn/v1/chat/completions"),
    )
    exc = openai.BadRequestError(
        "bad request",
        response=response,
        body={"error": {"message": "invalid temperature: only 1 is allowed for this model"}},
    )
    assert _is_temperature_rejected(exc) is True


def test_optional_openai_params_use_targeted_400_fallbacks():
    response = httpx.Response(
        400,
        json={"error": {"message": "unsupported parameter: temperature"}},
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.BadRequestError(
        "bad request", response=response,
        body={"error": {"message": "unsupported parameter: temperature"}},
    )
    assert _is_temperature_rejected(exc) is True

    kwargs = {"max_tokens": 1000, "temperature": 0.3, "reasoning_effort": "high"}
    assert ai_provider._openai_retry_kwargs(exc, kwargs) == {
        "max_tokens": 1000,
        "reasoning_effort": "high",
    }

    response = httpx.Response(
        400,
        json={"error": {"message": "unrecognized request argument", "param": "reasoning_effort"}},
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.BadRequestError(
        "bad request", response=response,
        body={"error": {"message": "unrecognized request argument", "param": "reasoning_effort"}},
    )
    assert _is_temperature_rejected(exc) is False
    assert ai_provider._is_reasoning_effort_rejected(exc) is True
    assert ai_provider._openai_retry_kwargs(exc, kwargs) == {
        "max_tokens": 1000,
        "temperature": 0.3,
    }
    assert kwargs == {"max_tokens": 1000, "temperature": 0.3, "reasoning_effort": "high"}


def test_is_temperature_rejected_false_for_other_400():
    """非 temperature 相關的 400 (如 model not found) 不應觸發去 temperature 重試。"""
    response = httpx.Response(
        400,
        json={"error": {"message": "model not found"}},
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.BadRequestError(
        "bad request", response=response,
        body={"error": {"message": "model not found"}},
    )
    assert _is_temperature_rejected(exc) is False


def test_is_temperature_rejected_false_for_non_400():
    response = httpx.Response(
        401,
        json={"error": {"message": "invalid api key"}},
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
    )
    exc = openai.AuthenticationError("unauthorized", response=response, body=None)
    assert _is_temperature_rejected(exc) is False


def test_openai_kwargs_include_configured_reasoning_effort(monkeypatch):
    stored = {"ai_provider": "openai_compat"}
    monkeypatch.setattr(secrets_store, "load", lambda: stored)

    assert "reasoning_effort" not in ai_provider._openai_kwargs(temperature=None, max_tokens=1000)

    stored["ai_provider"] = "openai"
    assert ai_provider._openai_kwargs(temperature=None, max_tokens=1000)["reasoning_effort"] == "high"

    stored["ai_reasoning_effort"] = "custom-high"
    kwargs = ai_provider._openai_kwargs(temperature=0.3, max_tokens=1000)

    assert kwargs == {
        "max_tokens": 1000,
        "temperature": 0.3,
        "reasoning_effort": "custom-high",
    }

    stored["ai_reasoning_effort"] = ""
    assert "reasoning_effort" not in ai_provider._openai_kwargs(temperature=None, max_tokens=1000)

    stored["ai_reasoning_effort"] = "custom-high"
    stored["ai_provider"] = "openai_compat"
    assert "reasoning_effort" not in ai_provider._openai_kwargs(temperature=None, max_tokens=1000)


def test_openai_kwargs_none_max_tokens_omits_limit():
    """max_tokens=None → 不傳上限(推理模型思考 token 計入預算, 分析類呼叫放開)。"""
    kwargs = ai_provider._openai_kwargs(temperature=0.5, max_tokens=None)
    assert "max_tokens" not in kwargs
    assert kwargs.get("temperature") == 0.5

    # 顯式數值仍正常下發(策略標題生成等小任務依賴)
    assert ai_provider._openai_kwargs(temperature=None, max_tokens=8) == {"max_tokens": 8}


@pytest.mark.parametrize(
    ("base_url", "model"),
    [
        ("https://api.deepseek.com", "deepseek-chat"),
        ("https://open.bigmodel.cn/api/paas/v4/", "glm-4.7"),
    ],
)
def test_structured_output_disables_thinking_only_for_verified_hosts(base_url, model):
    kwargs = ai_provider._openai_kwargs(
        temperature=0.1,
        max_tokens=3500,
        provider="openai_compat",
        structured_output=True,
        base_url=base_url,
        model=model,
    )
    assert kwargs["response_format"] == {"type": "json_object"}
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}

    agnes = ai_provider._openai_kwargs(
        temperature=0.1,
        max_tokens=3500,
        provider="openai_compat",
        structured_output=True,
        base_url="https://apihub.agnes-ai.com/v1",
        model="agnes-2.5-flash",
    )
    assert agnes["response_format"] == {"type": "json_object"}
    assert "extra_body" not in agnes

    unsupported_glm = ai_provider._openai_kwargs(
        temperature=0.1,
        max_tokens=3500,
        provider="openai_compat",
        structured_output=True,
        base_url="https://open.bigmodel.cn/api/paas/v4/",
        model="legacy-model",
    )
    assert "response_format" not in unsupported_glm
    assert "extra_body" not in unsupported_glm


@pytest.mark.asyncio
async def test_structured_output_retries_malformed_json_once():
    calls: list[tuple[list[dict[str, str]], int]] = []

    async def generate(messages, **kwargs):
        calls.append((messages, kwargs["request_attempt"]))
        return '{"items":[' if len(calls) == 1 else '{"items":[]}'

    result = await ai_provider.generate_structured_ai_text(
        [{"role": "user", "content": "private prompt"}],
        truncated_retry_message="shorten",
        temperature=0.1,
        max_tokens=100,
        timeout=5,
        generate=generate,
        validate=json.loads,
    )

    assert result == '{"items":[]}'
    assert [attempt for _, attempt in calls] == [0, 1]
    assert calls[1][0][-2]["content"] == '{"items":['
    assert calls[1][0][-1]["content"] == ai_provider.INVALID_JSON_RETRY_MESSAGE


@pytest.mark.asyncio
async def test_structured_output_second_malformed_json_fails_closed():
    calls: list[int] = []

    async def generate(messages, **kwargs):
        calls.append(kwargs["request_attempt"])
        return "not-json"

    with pytest.raises(ai_provider.AIStructuredOutputError, match="invalid JSON twice"):
        await ai_provider.generate_structured_ai_text(
            [{"role": "user", "content": "private prompt"}],
            truncated_retry_message="shorten",
            temperature=0.1,
            max_tokens=100,
            timeout=5,
            generate=generate,
            validate=json.loads,
        )

    assert calls == [0, 1]


@pytest.mark.asyncio
async def test_structured_output_retries_empty_content_once():
    calls: list[int] = []

    async def generate(messages, **kwargs):
        calls.append(kwargs["request_attempt"])
        if len(calls) == 1:
            raise ai_provider.AIEmptyContentError()
        return '{"items":[]}'

    result = await ai_provider.generate_structured_ai_text(
        [{"role": "user", "content": "private prompt"}],
        truncated_retry_message="shorten",
        temperature=0.1,
        max_tokens=100,
        timeout=5,
        generate=generate,
        validate=json.loads,
    )

    assert result == '{"items":[]}'
    assert calls == [0, 1]


def _budget_config(**updates):
    return AIProviderConfigSnapshot(**{
        "provider": "openai_compat", "model": "m", "api_key": "k",
        "max_output_tokens": 8192, "context_window": 64000, **updates,
    })


@pytest.mark.parametrize(("updates", "expected"), [
    ({}, 8192),                                                  # the configured output cap
    ({"context_window": 0}, 8192),                               # no context limit configured
    ({"context_window": 6000}, 6000 - 1001),                     # what the input leaves free
    ({"context_window": 2000}, 3500),                            # never below the caller's own limit
    ({"max_output_tokens": 2000}, 3500),                         # later clamped by the settings cap
])
def test_widest_output_budget_respects_settings(updates, expected):
    messages = [{"role": "user", "content": "x" * 4000}]
    assert ai_provider.widest_output_budget(messages, 3500, _budget_config(**updates)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("first_failure", "retry_budget"), [
    (ai_provider.AIOutputTruncated('{"a":'), 8192),
    (ai_provider.AIEmptyContentError(), 8192),
    (None, 600),                                                 # malformed JSON was not cut off
])
async def test_structured_retry_widens_a_budget_that_cut_the_answer_off(first_failure, retry_budget):
    budgets = []

    async def generate(_messages, **kwargs):
        budgets.append(kwargs["max_tokens"])
        if len(budgets) == 1:
            if first_failure is not None:
                raise first_failure
            return "not-json"
        return "{}"

    assert await ai_provider.generate_structured_ai_text(
        [{"role": "user", "content": "q"}], truncated_retry_message="shorten", temperature=0.1,
        max_tokens=600, timeout=5, config_snapshot=_budget_config(), generate=generate, validate=json.loads,
    ) == "{}"
    assert budgets == [600, retry_budget]


@pytest.mark.asyncio
async def test_structured_retry_still_fits_a_small_context_window():
    config = _budget_config(context_window=6000)
    messages = [{"role": "user", "content": "x" * 4000}]
    budgets = []

    async def generate(sent, **kwargs):
        ai_provider._check_input_budget(sent, max_tokens=kwargs["max_tokens"], context_window=6000)
        budgets.append(kwargs["max_tokens"])
        if len(budgets) == 1:
            raise ai_provider.AIOutputTruncated("y" * 2000)
        return "{}"

    first = ai_provider.widest_output_budget(messages, 3500, config)
    assert await ai_provider.generate_structured_ai_text(
        messages, truncated_retry_message="shorten", temperature=0.1, max_tokens=first,
        timeout=5, config_snapshot=config, generate=generate,
    ) == "{}"
    assert budgets[1] < budgets[0] == first


@pytest.mark.asyncio
async def test_structured_response_parses_message_content_not_reasoning_content(monkeypatch):
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content='{"status":"ok"}', reasoning_content="private reasoning"),
        )],
        usage=SimpleNamespace(completion_tokens=8, completion_tokens_details=SimpleNamespace(reasoning_tokens=0)),
    )
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *args, **kwargs: client)
    cfg = AIProviderConfigSnapshot(
        provider="openai_compat", model="deepseek-flash", api_key="secret",
        profile_name="deepseek", base_url="https://api.deepseek.com",
        max_output_tokens=4000, context_window=16000,
    )

    result = await ai_provider.generate_ai_text(
        [{"role": "user", "content": "json"}], max_tokens=3500,
        config_snapshot=cfg, structured_output=True,
    )

    assert result == '{"status":"ok"}'
    kwargs = create.await_args.kwargs
    assert kwargs["response_format"] == {"type": "json_object"}
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
async def test_empty_message_content_is_a_typed_failure_and_log_is_secret_safe(monkeypatch, caplog):
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content="", reasoning_content="private reasoning text"),
        )],
        usage=SimpleNamespace(
            completion_tokens=3500,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=3490),
        ),
    )
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *args, **kwargs: client)
    cfg = AIProviderConfigSnapshot(
        provider="openai_compat",
        model="deepseek-chat",
        api_key="must-not-appear",
        profile_name="DeepSeek",
        base_url="https://api.deepseek.com/v1",
    )

    with (
        caplog.at_level("INFO", logger="app.services.ai_provider"),
        pytest.raises(ai_provider.AIEmptyContentError),
    ):
        await ai_provider.generate_ai_text(
            [{"role": "user", "content": "private prompt must not appear"}],
            max_tokens=3500,
            config_snapshot=cfg,
            structured_output=True,
        )

    log_text = caplog.text
    assert "finish_reason=stop" in log_text
    assert "completion_tokens=3500" in log_text
    assert "reasoning_tokens=3490" in log_text
    assert "content_length=0" in log_text
    assert "retry_count=0" in log_text
    assert "must-not-appear" not in log_text
    assert "private prompt" not in log_text
    assert "private reasoning text" not in log_text


@pytest.mark.asyncio
async def test_openai_request_uses_the_generation_config_snapshot(monkeypatch):
    snapshot = ai_provider.AIProviderConfigSnapshot(
        provider="openai", model="snapshot-model", api_key="snapshot-key",
        base_url="https://snapshot.example/v1", user_agent="snapshot-agent",
        max_output_tokens=2000, context_window=8000, reasoning_effort="medium",
    )
    response = type("Response", (), {"choices": [type("Choice", (), {"message": type("Message", (), {"content": "ok"})()})()]})()
    completions = type("Completions", (), {"create": AsyncMock(return_value=response)})()
    client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})()})()
    client_factory = Mock(return_value=client)
    monkeypatch.setattr(ai_provider, "_openai_client", client_factory)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "live-model")
    monkeypatch.setattr(ai_provider, "current_ai_provider", lambda: "openai_compat")

    result = await ai_provider._run_openai_once(
        [{"role": "user", "content": "hello"}],
        temperature=None, max_tokens=100, timeout=5, config_snapshot=snapshot,
    )

    assert result == "ok"
    client_factory.assert_called_once_with("snapshot-key", 5, config_snapshot=snapshot)
    completions.create.assert_awaited_once()
    request = completions.create.await_args.kwargs
    assert request["model"] == "snapshot-model"
    assert request["reasoning_effort"] == "medium"


def test_codex_prompt_none_max_tokens_skips_length_hint():
    prompt = ai_provider._codex_prompt([{"role": "user", "content": "hi"}], max_tokens=None)
    assert "Keep the final answer" not in prompt

    bounded = ai_provider._codex_prompt([{"role": "user", "content": "hi"}], max_tokens=300)
    assert "Keep the final answer" in bounded


def test_ai_settings_keep_provider_models_separate(monkeypatch):
    stored = {
        "ai_provider": "openai_compat",
        "ai_model": "custom-api-model",
    }

    def save(updates: dict) -> dict:
        stored.update(updates)
        return stored

    def clear(*keys: str) -> dict:
        for key in keys:
            stored.pop(key, None)
        return stored

    monkeypatch.setattr(secrets_store, "load", lambda: stored)
    monkeypatch.setattr(secrets_store, "save", save)
    monkeypatch.setattr(secrets_store, "clear", clear)
    monkeypatch.setattr(ai_provider, "ai_configured", lambda provider=None: True)
    monkeypatch.setattr(settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(settings, "ai_base_url", "")
    monkeypatch.setattr(settings, "ai_model", "")
    monkeypatch.setattr(settings, "ai_codex_command", "codex")
    monkeypatch.setattr(settings, "ai_codex_reasoning_effort", "")
    monkeypatch.setattr(settings, "ai_user_agent", "")

    settings_api.save_ai_settings(
        settings_api.AiSettingsIn(
            provider="codex_cli",
            model="gpt-5.6-sol",
            codex_command="codex",
            codex_reasoning_effort="high",
        )
    )

    assert stored["ai_model"] == "custom-api-model"
    assert stored["ai_codex_model"] == "gpt-5.6-sol"

    settings_api.save_ai_settings(
        settings_api.AiSettingsIn(
            provider="openai",
            base_url="https://api.openai.com/v1",
            model="openai-model",
            reasoning_effort="vendor-high",
        )
    )

    assert stored["ai_model"] == "openai-model"
    assert stored["ai_reasoning_effort"] == "vendor-high"
    assert stored["ai_codex_model"] == "gpt-5.6-sol"

    settings_api.save_ai_settings(
        settings_api.AiSettingsIn(
            provider="openai_compat",
            base_url="https://example.com/v1",
            model="new-custom-model",
        )
    )

    assert stored["ai_model"] == "new-custom-model"
    assert stored["ai_reasoning_effort"] == "vendor-high"
    assert stored["ai_codex_model"] == "gpt-5.6-sol"
# ── 輸出上限 / 上下文視窗設定 ─────────────────────────────────


def test_resolve_max_tokens_none_stays_unlimited(monkeypatch):
    """None = 不傳上限(推理模型放開) — 不能被映射成設定上限, 見 main 語意。"""
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 8192)
    assert ai_provider._resolve_max_tokens(None) is None


def test_resolve_max_tokens_clamps_above_cap(monkeypatch):
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 3000)
    assert ai_provider._resolve_max_tokens(9000) == 3000


def test_resolve_max_tokens_keeps_below_cap(monkeypatch):
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 8192)
    assert ai_provider._resolve_max_tokens(2000) == 2000


def test_estimate_input_tokens_counts_cjk_and_ascii():
    # 中文按 1 字 1 token
    cjk = [{"role": "user", "content": "中文" * 100}]  # 200 字
    assert ai_provider._estimate_input_tokens(cjk) >= 200
    # 英文按 ~4 字元 1 token
    ascii_msg = [{"role": "user", "content": "a" * 400}]
    assert ai_provider._estimate_input_tokens(ascii_msg) <= 200


def test_check_input_budget_raises_when_over_window(monkeypatch):
    monkeypatch.setattr(ai_provider, "current_ai_context_window", lambda: 100)
    big = [{"role": "user", "content": "中" * 200}]  # 估算輸入 ~200 tokens
    with pytest.raises(ValueError, match="上下文視窗"):
        ai_provider._check_input_budget(big, max_tokens=3000)


def test_check_input_budget_passes_within_window(monkeypatch):
    monkeypatch.setattr(ai_provider, "current_ai_context_window", lambda: 64000)
    small = [{"role": "user", "content": "中" * 100}]
    # 不拋異常
    ai_provider._check_input_budget(small, max_tokens=2000)


@pytest.mark.asyncio
async def test_generate_ai_text_clamps_max_tokens_to_config_cap(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(ai_provider, "is_codex_cli_provider", lambda: False)
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 3000)
    monkeypatch.setattr(ai_provider, "current_ai_context_window", lambda: 64000)

    async def fake_run(messages, *, temperature, max_tokens, timeout):
        captured["max_tokens"] = max_tokens
        return "ok"

    monkeypatch.setattr(ai_provider, "_run_openai_once", fake_run)
    text = await ai_provider.generate_ai_text(
        [{"role": "user", "content": "hi"}], max_tokens=9000
    )
    assert text == "ok"
    assert captured["max_tokens"] == 3000


@pytest.mark.asyncio
async def test_generate_ai_text_default_cap_and_none_passthrough(monkeypatch):
    """預設 3000 且被限制; 顯式 None 貫穿為不限制。"""
    captured: dict = {}
    monkeypatch.setattr(ai_provider, "is_codex_cli_provider", lambda: False)
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 4000)
    monkeypatch.setattr(ai_provider, "current_ai_context_window", lambda: 64000)

    async def fake_run(messages, *, temperature, max_tokens, timeout):
        captured["max_tokens"] = max_tokens
        return "ok"

    monkeypatch.setattr(ai_provider, "_run_openai_once", fake_run)
    await ai_provider.generate_ai_text([{"role": "user", "content": "hi"}])
    assert captured["max_tokens"] == 3000  # 預設值, 未超 cap 原樣下發
    await ai_provider.generate_ai_text(
        [{"role": "user", "content": "hi"}], max_tokens=None,
    )
    assert captured["max_tokens"] is None  # None = 推理模型放開, 不限制


def test_save_ai_settings_persists_token_sizes(monkeypatch):
    from app.api import settings as settings_api
    from app.config import settings as app_settings

    saved: dict = {}
    monkeypatch.setattr(settings_api.secrets_store, "save", lambda updates: saved.update(updates))
    monkeypatch.setattr(settings_api.secrets_store, "load", lambda: saved)
    original_output = app_settings.ai_max_output_tokens
    original_window = app_settings.ai_context_window
    try:
        req = settings_api.AiSettingsIn(
            provider="openai_compat",
            base_url="https://example.com/v1",
            api_key="sk-test",
            model="gpt-x",
            max_output_tokens=5000,
            context_window=128000,
        )
        result = settings_api.save_ai_settings(req)
        assert saved["ai_max_output_tokens"] == 5000
        assert saved["ai_context_window"] == 128000
        assert result["ai_max_output_tokens"] == 5000
        assert result["ai_context_window"] == 128000
    finally:
        app_settings.ai_max_output_tokens = original_output
        app_settings.ai_context_window = original_window


def test_save_ai_settings_rejects_non_positive(monkeypatch):
    from fastapi import HTTPException

    req = settings_api.AiSettingsIn(provider="openai_compat", max_output_tokens=-1)
    with pytest.raises(HTTPException):
        settings_api.save_ai_settings(req)
    req2 = settings_api.AiSettingsIn(provider="openai_compat", context_window=0)
    with pytest.raises(HTTPException):
        settings_api.save_ai_settings(req2)


def test_codex_process_env_excludes_application_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "test-path")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    monkeypatch.setenv("TICKFLOW_API_KEY", "tickflow-secret")
    monkeypatch.setenv("AI_API_KEY", "ai-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
    monkeypatch.setenv("AUTH_PASSWORD", "password-secret")

    env = ai_provider._codex_process_env(tmp_path / "codex-home")

    assert env["PATH"] == "test-path"
    assert env["HTTPS_PROXY"] == "http://proxy.example"
    assert env["NO_COLOR"] == "1"
    assert env["CODEX_HOME"] == str(tmp_path / "codex-home")
    assert "TICKFLOW_API_KEY" not in env
    assert "AI_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "AUTH_PASSWORD" not in env


def test_codex_config_adapts_local_access_provider_for_docker(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_DOCKER_HOST", "host.docker.internal")
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "")
    monkeypatch.setattr(ai_provider, "current_codex_reasoning_effort", lambda: "")
    monkeypatch.setattr(
        ai_provider,
        "_read_codex_config",
        lambda: {
            "model_provider": "codex_local_access",
            "model": "gpt-5.6-sol",
            "model_providers": {
                "codex_local_access": {
                    "name": "Codex API Service",
                    "base_url": "http://localhost:62678/v1",
                    "wire_api": "responses",
                    "requires_openai_auth": True,
                    "supports_websockets": False,
                    "experimental_bearer_token": "local-secret",
                }
            },
        },
    )
    path = tmp_path / "config.toml"

    ai_provider._write_compatible_codex_config(path)

    with path.open("rb") as f:
        config = tomllib.load(f)
    assert config["model_provider"] == "codex_local_access"
    provider = config["model_providers"]["codex_local_access"]
    assert provider["base_url"] == "http://host.docker.internal:62678/v1"
    assert provider["experimental_bearer_token"] == "local-secret"
    assert provider["requires_openai_auth"] is True
    assert provider["supports_websockets"] is False


def test_codex_config_preserves_remote_provider_without_docker_rewrite(monkeypatch, tmp_path):
    monkeypatch.delenv("CODEX_DOCKER_HOST", raising=False)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "")
    monkeypatch.setattr(ai_provider, "current_codex_reasoning_effort", lambda: "")
    monkeypatch.setattr(
        ai_provider,
        "_read_codex_config",
        lambda: {
            "model_provider": "remote-api",
            "openai_base_url": "https://builtin.example/v1",
            "model_providers": {
                "remote-api": {
                    "base_url": "https://custom.example/v1",
                    "wire_api": "responses",
                    "requires_openai_auth": True,
                }
            },
        },
    )
    path = tmp_path / "config.toml"

    ai_provider._write_compatible_codex_config(path)

    with path.open("rb") as f:
        config = tomllib.load(f)
    assert config["model_provider"] == "remote-api"
    assert config["openai_base_url"] == "https://builtin.example/v1"
    provider = config["model_providers"]["remote-api"]
    assert provider["base_url"] == "https://custom.example/v1"
    assert provider["wire_api"] == "responses"
    assert provider["requires_openai_auth"] is True


# ---- Codex CLI 可用性檢測 (實跑 --version, 不再僅 which) ----


class _FakeCompleted:
    def __init__(self, returncode: int):
        self.returncode = returncode
        self.stdout = b""
        self.stderr = b""


def test_codex_cli_available_runs_version_check(monkeypatch):
    """實跑 --version: 能發現 npm 殼存在但原生二進制跑不起來的情況。"""
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return _FakeCompleted(0)

    monkeypatch.setattr(ai_provider, "_codex_base_command", lambda: ["codex"])
    monkeypatch.setattr(ai_provider.subprocess, "run", fake_run)
    assert ai_provider.codex_cli_available() is True
    assert calls == [["codex", "--version"]]


def test_codex_cli_available_false_when_version_fails(monkeypatch):
    import subprocess

    monkeypatch.setattr(ai_provider, "_codex_base_command", lambda: ["codex"])
    monkeypatch.setattr(
        ai_provider.subprocess, "run", lambda a, **k: _FakeCompleted(1)
    )
    assert ai_provider.codex_cli_available() is False
    # 殼報 "Codex CLI not available" 這類非零退出同樣判定不可用
    monkeypatch.setattr(
        ai_provider.subprocess,
        "run",
        lambda a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("codex", 1)),
    )
    assert ai_provider.codex_cli_available() is False


def test_codex_cli_available_false_when_command_missing(monkeypatch):
    def raise_not_found():
        raise RuntimeError("未找到 Codex CLI 命令: codex")

    monkeypatch.setattr(ai_provider, "_codex_base_command", raise_not_found)
    assert ai_provider.codex_cli_available() is False


def test_ai_configured_caches_cli_probe_until_settings_are_saved(monkeypatch):
    """Status polls must not spawn `codex --version` every time; a settings save re-detects."""
    probes: list[bool] = []
    available = [True]

    def probe() -> bool:
        probes.append(available[0])
        return available[0]

    monkeypatch.setattr(ai_provider, "codex_cli_available", probe)
    ai_provider.reset_ai_configured_cache()
    try:
        assert ai_provider.ai_configured("codex_cli") is True
        available[0] = False
        assert ai_provider.ai_configured("codex_cli") is True
        assert len(probes) == 1

        ai_provider.reset_ai_configured_cache()
        assert ai_provider.ai_configured("codex_cli") is False
        assert len(probes) == 2
    finally:
        ai_provider.reset_ai_configured_cache()


@pytest.mark.asyncio
async def test_codex_exec_args_exclude_ephemeral(monkeypatch):
    """exec 參數不含 --ephemeral: 老版本 codex(如 0.58)無此參數, 傳了直接出錯。"""
    captured: dict = {}

    def fake_run_process(args, prompt, env, timeout):
        captured["args"] = list(args)
        return 0, b"ok", b""

    monkeypatch.setattr(ai_provider, "_codex_base_command", lambda: ["codex"])
    monkeypatch.setattr(ai_provider, "_prepare_codex_home", lambda p: None)
    monkeypatch.setattr(ai_provider, "_codex_process_env", lambda p: {})
    monkeypatch.setattr(ai_provider, "_run_codex_process", fake_run_process)
    monkeypatch.setattr(ai_provider, "_read_output_file", lambda p: "ok")
    monkeypatch.setattr(ai_provider, "_remove_tree_best_effort", lambda p: None)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "gpt-5.6-sol")

    out = await ai_provider._run_codex_cli(
        [{"role": "user", "content": "hi"}], max_tokens=None, timeout=1.0,
    )
    assert out == "ok"
    args = captured["args"]
    assert "--ephemeral" not in args
    assert "exec" in args and "--skip-git-repo-check" in args
    assert args[args.index("--model") + 1] == "gpt-5.6-sol"


def test_openai_kwargs_disable_thinking_for_local_llm_only():
    """本機 LM Studio / llama.cpp 關閉思考, 避免思考 token 吃光輸出上限而截斷。"""
    local = ai_provider._openai_kwargs(
        temperature=None, max_tokens=1000, provider="openai_compat",
        reasoning_effort="", base_url="http://127.0.0.1:1234/v1",
    )
    assert local["reasoning_effort"] == "none"
    assert local["top_p"] == 0.95
    assert local["extra_body"] == {
        "chat_template_kwargs": {"enable_thinking": False},
        "top_k": 20,
        "repeat_penalty": 1.0,
    }
    remote = ai_provider._openai_kwargs(
        temperature=None, max_tokens=1000, provider="openai_compat",
        reasoning_effort="", base_url="https://apihub.agnes-ai.com/v1",
    )
    assert "reasoning_effort" not in remote and "extra_body" not in remote
