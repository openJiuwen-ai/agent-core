# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from pydantic import BaseModel, Field, ConfigDict, field_validator




class BaseModelInfo(BaseModel):
    api_key: str = Field(default="")
    api_base: str = Field(min_length=1)
    model_name: str = Field(default="", alias="model")
    temperature: Optional[float] = Field(default=None)
    top_p: Optional[float] = Field(default=None)
    streaming: bool = Field(default=False, alias="stream")
    timeout: int = Field(default=60, gt=0)
    custom_headers: Optional[dict[str, Any]] = Field(default=None)
    model_config = ConfigDict(extra='allow')

    @field_validator('model_name', mode='before')
    @classmethod
    def handle_model_name(cls, v, values):
        if not v and 'model' in values.data:
            return values.data['model']
        return v


@dataclass
class ModelConfig:
    model_provider: str
    model_info: BaseModelInfo = field(default_factory=BaseModelInfo)


def split_api_mode(model_extra: Optional[Mapping[str, Any]]) -> tuple[Any, dict[str, Any]]:
    """Split a ``BaseModelInfo``'s extra fields into ``api_mode`` and the request extras.

    ``api_mode`` chooses the model client, so it belongs in ``ModelClientConfig``. Spread into
    ``ModelRequestConfig`` with the other extras, it would leave the client on Chat Completions
    and reach the provider as a request field.

    Args:
        model_extra: The extra fields, usually ``model_info.model_extra``; None means none.

    Returns:
        ``(api_mode, request_extras)``: ``api_mode`` is None when unset, and ``request_extras``
        is a new dict holding every other field.
    """
    request_extras = dict(model_extra or {})
    return request_extras.pop("api_mode", None), request_extras
