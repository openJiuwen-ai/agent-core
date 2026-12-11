# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The request plan: what one Responses request is built from, worked out once per request."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping, Optional

from openjiuwen.core.foundation.llm.reasoning import provider_key
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ProviderType, ResponsesExtensionConfig
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import (
    CHATGPT_RESPONSES_RULES,
    ResponsesEndpointRules,
    resolve_responses_rules,
)
from openjiuwen.core.foundation.llm.utils.responses_items import reply_origin

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm.utils.message_attachments import RequestBudget


@dataclass(frozen=True)
class ResponsesRequestPlan:
    """What one Responses request is built from.

    It joins three things: the endpoint's row of the rules table, the model's
    ``extensions.responses`` options and the target model. ``convert_messages`` and
    ``build_request_body`` take it; without one they build the request as before. A field
    arrives with the feature that reads it.

    ``origin`` is where the reply to this request will come from, in the shape saved with
    each reply (see ``responses_items``). A sealed reasoning copy goes back only to the
    origin that wrote it; a plan without one sends none.

    ``file_budget`` and ``video_budget`` count the files and videos the input sends natively, where the
    rules row limits them for one request; they are set only while the input is built (see
    ``message_attachments``).
    """

    model: str
    rules: ResponsesEndpointRules
    options: ResponsesExtensionConfig
    origin: Optional[Mapping[str, str]] = None
    file_budget: Optional[RequestBudget] = field(default=None, compare=False)
    video_budget: Optional[RequestBudget] = field(default=None, compare=False)

    @property
    def announces_tools(self) -> bool:
        """Whether a tool added mid-task is announced in place.

        The rules row must allow it and the option must not be off. A plan without an origin
        matches no saved reply, so it announces nothing.
        """
        return self.origin is not None and self.rules.announces_tools and self.options.announce_tools != "off"


def resolve_request_plan(config: ModelClientConfig, *, model: str) -> ResponsesRequestPlan:
    """The plan for one request with ``config`` to ``model``.

    The options are copied, so a config changed later doesn't change a plan in use.
    """
    return ResponsesRequestPlan(
        model=model,
        rules=resolve_responses_rules(config),
        options=config.extensions.responses.model_copy(deep=True),
        origin=request_origin(config, model=model),
    )


def request_origin(config: ModelClientConfig, *, model: str) -> dict[str, str]:
    """Where a reply from ``config`` and ``model`` comes from, as saved with its items.

    The provider is named as the rules row is picked, so the ChatGPT login is
    ``openaiaccount`` whether it is set by provider or by auth mode.
    """
    chatgpt_login = resolve_responses_rules(config) is CHATGPT_RESPONSES_RULES
    return reply_origin(
        provider=ProviderType.OpenAIAccount.value.lower() if chatgpt_login else provider_key(config),
        api_base=config.api_base,
        model=model,
    )
