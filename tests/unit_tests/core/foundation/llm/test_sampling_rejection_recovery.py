# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""采样参数被 400 拒绝后的重发策略。

端点对采样参数的限制分两类，恢复策略必须区别对待：

- **要求某一固定值**（``invalid temperature: only 1 is allowed for this model``）：
  必须把 ``temperature`` 改成该值再发。原样重发必然复现；对这类端点**省略参数
  也可能失败**（要求字段存在且等于该值），因此不能依赖「原请求本来带不带该字段」。
- **仅不接受参数**：省略即可。

恢复顺序：

1. 能解析出唯一值时 -> 用该值补发（**即使原请求完全没带采样字段**，
   这是 ``temperature`` 默认 ``None`` 后的常见情形）；
2. 解析不出且有字段可删 -> 删参；
3. 解析不出且本来就没字段 -> 无从恢复，返回 ``None``。

学到的值按 ``(api_base, model)`` 进程级记忆，后续请求直接命中，不再白付一次 400。

覆盖四类行为：
1. ``only 1 is allowed`` -> 改发 1（含请求体原本无温度的场景）；
2. 无法解析且带字段 -> 删参；
3. 无法解析且无字段 -> 不重发；
4. 非 400（或与采样无关的 400）-> 不动。
"""

import pytest

from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.schema.config import (
    ModelClientConfig,
    ModelRequestConfig,
)

APIBASE = "https://third-party.example.com/v1"
MODEL = "kimi-k2.6"


class _Err(Exception):
    """Mimic the OpenAI SDK exception surface used by the client helpers."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _make_client(api_base=APIBASE, model=MODEL) -> OpenAIModelClient:
    return OpenAIModelClient(
        model_config=ModelRequestConfig(model=model, temperature=0.95),
        model_client_config=ModelClientConfig(
            api_base=api_base, api_key="k", model_name=model, client_provider="OpenAI",
        ),
    )


def _only_one_allowed():
    return _Err("Error code: 400 - invalid temperature: only 1 is allowed for this model")


@pytest.fixture(autouse=True)
def _clear_caches():
    OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()
    OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()
    yield
    OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()
    OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()


class TestParseAllowedTemperature:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("invalid temperature: only 1 is allowed for this model", 1.0),
            ("Error code: 400 - invalid temperature: only 0.7 is allowed for this model", 0.7),
            ("temperature must be 1", 1.0),
            ("temperature must equal 0.5", 0.5),
            ("temperature should be 0", 0.0),
            ("1 is the only allowed temperature", 1.0),
            ("temperature must be equal to 2", 2.0),
        ],
    )
    def test_extracts_stated_value(self, text, expected):
        assert OpenAIModelClient._parse_allowed_temperature(_Err(text)) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "unsupported parameter: temperature",
            "invalid temperature",
            "temperature is not supported for this model",
            "invalid temperature: only 99 is allowed",  # 超出 0..2，视为误匹配
            "",
        ],
    )
    def test_returns_none_when_value_absent_or_absurd(self, text):
        assert OpenAIModelClient._parse_allowed_temperature(_Err(text)) is None


class TestRetryPinsParsedValue:
    """核心：解析出唯一值时必须改值，而不是删参。"""

    def test_only_one_allowed_pins_instead_of_dropping(self):
        client = _make_client()
        params = {"model": MODEL, "temperature": 0.95, "top_p": 0.9, "messages": []}
        retry = client._retry_params_without_sampling(params, _only_one_allowed())
        assert retry is not None
        assert retry["temperature"] == 1.0
        # 固定温度端点通常联合校验 top_p，保留只会再吃一次 400
        assert "top_p" not in retry
        # 其它字段原样保留
        assert retry["model"] == MODEL
        assert retry["messages"] == []

    @pytest.mark.parametrize("original", [0.0, 0.3, 0.95, 2.0])
    def test_any_original_temperature_is_replaced(self, original):
        client = _make_client()
        params = {"model": MODEL, "temperature": original, "messages": []}
        retry = client._retry_params_without_sampling(params, _only_one_allowed())
        assert retry["temperature"] == 1.0

    def test_does_not_mutate_caller_params(self):
        client = _make_client()
        params = {"model": MODEL, "temperature": 0.95, "top_p": 0.9, "messages": []}
        client._retry_params_without_sampling(params, _only_one_allowed())
        assert params["temperature"] == 0.95
        assert params["top_p"] == 0.9


class TestRetryFallsBackToOmission:
    """解析不出值时，仍走原来的删参策略。"""

    def test_unparsable_rejection_drops_params(self):
        client = _make_client()
        params = {"model": MODEL, "temperature": 0.95, "top_p": 0.9, "messages": []}
        retry = client._retry_params_without_sampling(
            params, _Err("400 unsupported parameter: temperature"),
        )
        assert retry is not None
        assert "temperature" not in retry
        assert "top_p" not in retry

    def test_unparsable_and_no_sampling_params_returns_none(self):
        """既解析不出唯一值、又本来就没有采样字段可删 -> 无从恢复。"""
        client = _make_client()
        params = {"model": MODEL, "messages": []}
        retry = client._retry_params_without_sampling(
            params, _Err("400 unsupported parameter: temperature"),
        )
        assert retry is None


class TestRetryWorksWithoutExistingSamplingFields:
    """temperature 默认 None 后，请求体常常完全没有采样字段。

    要求固定值的端点（``only 1 is allowed``）可能连「省略」也拒绝，因此
    必须能凭空补上该值——这是本组用例锁定的核心行为。
    """

    def test_pins_value_when_request_has_no_temperature(self):
        client = _make_client()
        params = {"model": MODEL, "messages": []}   # 没有任何采样字段
        retry = client._retry_params_without_sampling(params, _only_one_allowed())
        assert retry is not None
        assert retry["temperature"] == 1.0
        assert "top_p" not in retry

    def test_preserves_unrelated_fields(self):
        client = _make_client()
        params = {"model": MODEL, "messages": [{"role": "user"}], "stream": True}
        retry = client._retry_params_without_sampling(params, _only_one_allowed())
        assert retry["messages"] == [{"role": "user"}]
        assert retry["stream"] is True
        assert retry["model"] == MODEL

    def test_parsed_value_does_not_require_top_p_removal_target(self):
        """原请求无 top_p 时也不该因为「要删的键不存在」出错。"""
        client = _make_client()
        retry = client._retry_params_without_sampling(
            {"model": MODEL, "messages": []}, _only_one_allowed(),
        )
        assert retry is not None
        assert "top_p" not in retry

    def test_does_not_mutate_caller_params(self):
        client = _make_client()
        params = {"model": MODEL, "messages": []}
        client._retry_params_without_sampling(params, _only_one_allowed())
        assert "temperature" not in params


class TestNonRejectionUntouched:
    """非 400、或与采样无关的 400，一律不重发。"""

    @pytest.mark.parametrize(
        "error",
        [
            _Err("Error code: 429 - rate limit", status_code=429),
            _Err("Error code: 500 - internal", status_code=500),
            _Err("Error code: 400 - invalid model"),
            _Err("Error code: 401 - unauthorized", status_code=401),
        ],
    )
    def test_returns_none(self, error):
        client = _make_client()
        params = {"model": MODEL, "temperature": 0.95, "messages": []}
        assert client._retry_params_without_sampling(params, error) is None

    def test_unrelated_400_does_not_populate_cache(self):
        client = _make_client()
        params = {"model": MODEL, "temperature": 0.95, "messages": []}
        assert client._retry_params_without_sampling(params, _Err("400 invalid model")) is None
        assert OpenAIModelClient._SAMPLING_ALLOWED_VALUES == {}
        assert OpenAIModelClient._MODELS_REJECTING_SAMPLING == set()


class TestLearnedValueMemory:
    """学到唯一值后，下一次请求应直接命中，不再白付一次 400。"""

    def _key(self, client):
        return (APIBASE.lower(), MODEL)

    def test_learned_value_is_applied_up_front(self):
        client = _make_client()
        key = self._key(client)
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[key] = 1.0

        params = {"model": MODEL, "temperature": 0.95, "top_p": 0.9, "messages": []}
        applied = client._apply_sampling_cache(params)
        assert applied["temperature"] == 1.0
        assert "top_p" not in applied

    def test_already_correct_request_is_unchanged(self):
        client = _make_client()
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[self._key(client)] = 1.0

        params = {"model": MODEL, "temperature": 1.0, "messages": []}
        assert client._apply_sampling_cache(params) is params

    def test_learned_value_beats_rejection_set(self):
        """两个缓存同时命中时，精确值优先于删除。"""
        client = _make_client()
        key = self._key(client)
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[key] = 1.0
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.add(key)

        params = {"model": MODEL, "temperature": 0.95, "messages": []}
        assert client._apply_sampling_cache(params)["temperature"] == 1.0

    def test_scope_is_per_endpoint_and_model(self):
        """用户自配第三方源可能有不同约束，缓存不能跨端点/模型串味。"""
        client = _make_client()
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[(APIBASE.lower(), MODEL)] = 1.0

        other_endpoint = _make_client(api_base="https://other.example.com/v1")
        params = {"model": MODEL, "temperature": 0.95, "messages": []}
        assert other_endpoint._apply_sampling_cache(params) is params

        other_model = _make_client(model="glm-5.3")
        params2 = {"model": "glm-5.3", "temperature": 0.95, "messages": []}
        assert other_model._apply_sampling_cache(params2) is params2

    def test_omission_cache_still_supported(self):
        """无法解析值的端点：记住“删参”，后续请求直接省略。"""
        client = _make_client()
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.add(self._key(client))

        params = {"model": MODEL, "temperature": 0.95, "top_p": 0.9, "messages": []}
        applied = client._apply_sampling_cache(params)
        assert "temperature" not in applied
        assert "top_p" not in applied


class TestFactoryDefaultsMatchContract:
    """init_model() 工厂的默认值必须与 ModelRequestConfig 一致。

    工厂此前仍默认 temperature=0.95 并写入请求配置，导致经它创建的模型
    在固定温度端点上仍会先吃一次 400 —— 与本契约（默认不下发）相悖。
    """

    def test_factory_default_omits_temperature(self):
        from openjiuwen.core.foundation.llm.model import init_model

        model = init_model(
            provider="OpenAI", model_name=MODEL,
            api_key="k", api_base=APIBASE,
        )
        assert model.model_config.temperature is None

        sent = model._client._build_request_params(
            messages=[{"role": "user", "content": "hi"}], tools=None,
            temperature=None, top_p=None, model=None, stop=None,
            max_tokens=None, stream=False,
        )
        assert "temperature" not in sent

    def test_factory_explicit_temperature_still_applies(self):
        from openjiuwen.core.foundation.llm.model import init_model

        model = init_model(
            provider="OpenAI", model_name=MODEL,
            api_key="k", api_base=APIBASE,
            temperature=0.3,
        )
        sent = model._client._build_request_params(
            messages=[{"role": "user", "content": "hi"}], tools=None,
            temperature=None, top_p=None, model=None, stop=None,
            max_tokens=None, stream=False,
        )
        assert sent["temperature"] == 0.3
