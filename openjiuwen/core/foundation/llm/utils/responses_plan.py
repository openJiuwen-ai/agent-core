# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The request plan: what one Responses request is built from, worked out once per request."""

from __future__ import annotations

from dataclasses import dataclass

from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ResponsesExtensionConfig
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import ResponsesEndpointRules, resolve_responses_rules


@dataclass(frozen=True)
class ResponsesRequestPlan:
    """What one Responses request is built from.

    It joins three things: the endpoint's row of the rules table, the model's
    ``extensions.responses`` options and the target model. ``convert_messages`` and
    ``build_request_body`` take it; without one they build the request as before. A field
    arrives with the feature that reads it.
    """

    model: str
    rules: ResponsesEndpointRules
    options: ResponsesExtensionConfig


def resolve_request_plan(config: ModelClientConfig, *, model: str) -> ResponsesRequestPlan:
    """The plan for one request with ``config`` to ``model``.

    The options are copied, so a config changed later doesn't change a plan in use.
    """
    return ResponsesRequestPlan(
        model=model,
        rules=resolve_responses_rules(config),
        options=config.extensions.responses.model_copy(deep=True),
    )
