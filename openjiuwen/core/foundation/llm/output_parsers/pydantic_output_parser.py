# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pydantic schema-validated structured output parser for LLM responses."""

import json
from typing import Any, AsyncIterator, Generic, Optional, Type, TypeVar, Union

from pydantic import BaseModel, ValidationError

from openjiuwen.core.common.logging import LogEventType, llm_logger
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.foundation.llm.output_parsers.json_output_parser import JsonOutputParser
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk

T = TypeVar("T", bound=BaseModel)

_FORMAT_INSTRUCTIONS_TEMPLATE = (
    "Your response must be formatted as a JSON object conforming to the following JSON Schema:\n"
    "```json\n"
    "{schema}\n"
    "```"
)


class PydanticOutputParser(BaseOutputParser, Generic[T]):
    """Parse LLM JSON outputs and validate them against a Pydantic BaseModel schema."""

    def __init__(self, pydantic_model: Type[T], *, strict: bool = False) -> None:
        """Initialize the parser with a target Pydantic model class.

        Args:
            pydantic_model: Subclass of ``pydantic.BaseModel`` used to validate parsed JSON.
            strict: Whether to enable Pydantic strict-mode validation (disables type coercion).

        Raises:
            TypeError: If ``pydantic_model`` is not a subclass of ``pydantic.BaseModel``.
        """
        if not (isinstance(pydantic_model, type) and issubclass(pydantic_model, BaseModel)):
            raise TypeError(f"pydantic_model must be a BaseModel subclass, got {pydantic_model!r}")
        self._pydantic_model: Type[T] = pydantic_model
        self._strict: bool = strict
        self._json_parser = JsonOutputParser()

    @property
    def pydantic_model(self) -> Type[T]:
        """Return the configured Pydantic model class."""
        return self._pydantic_model

    def get_format_instructions(self) -> str:
        """Return prompt instructions embedding the target model's JSON Schema."""
        schema_json = json.dumps(self._pydantic_model.model_json_schema(), ensure_ascii=False, indent=2)
        return _FORMAT_INSTRUCTIONS_TEMPLATE.format(schema=schema_json)

    def _validate_payload(self, parsed: Any, model_name: Optional[str] = None) -> Optional[T]:
        """Validate a decoded JSON payload against the Pydantic model."""
        if parsed is None:
            return None
        try:
            return self._pydantic_model.model_validate(parsed, strict=self._strict)
        except ValidationError as exc:
            if UserConfig.is_sensitive():
                llm_logger.error(
                    "Failed to validate parsed JSON against Pydantic schema",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name,
                )
            else:
                llm_logger.error(
                    "Failed to validate parsed JSON against Pydantic schema",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name,
                    exception=str(exc),
                    metadata={"schema": self._pydantic_model.__name__},
                )
            return None

    async def parse(self, inputs: Union[str, AssistantMessage]) -> Optional[T]:
        """Parse and validate a complete LLM response into a typed Pydantic model instance."""
        model_name = None
        if isinstance(inputs, AssistantMessage) and inputs.usage_metadata:
            model_name = inputs.usage_metadata.model_name
        parsed = await self._json_parser.parse(inputs)
        return self._validate_payload(parsed, model_name=model_name)

    async def stream_parse(
        self,
        streaming_inputs: AsyncIterator[Union[str, AssistantMessageChunk]],
    ) -> AsyncIterator[Optional[T]]:
        """Parse and validate streamed LLM chunks into typed Pydantic model instances."""
        async for parsed in self._json_parser.stream_parse(streaming_inputs):
            validated = self._validate_payload(parsed)
            if validated is not None:
                yield validated
