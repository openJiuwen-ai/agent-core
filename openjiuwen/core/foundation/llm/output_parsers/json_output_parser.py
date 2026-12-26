# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import json
import re
from typing import Any, AsyncIterator, Optional, Union, Dict

from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.common.logging import llm_logger, LogEventType


_JSON_FENCE = re.compile(r"```json\r?\n(.*?)```", re.DOTALL)


class JsonOutputParser(BaseOutputParser):
    """
    JsonOutputParser
    """

    async def parse(self, llm_output: Union[str, AssistantMessage]) -> Any:
        """
        parse
        """
        model_name = None
        if isinstance(llm_output, AssistantMessage):
            text = llm_output.content
            if llm_output.usage_metadata:
                model_name = llm_output.usage_metadata.model_name
        elif isinstance(llm_output, str):
            text = llm_output
        else:
            if UserConfig.is_sensitive():
                llm_logger.warning(
                    "Unsupported llm_output type for parse.",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name
                )
            else:
                llm_logger.warning(
                    "Unsupported llm_output type for parse.",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name,
                    metadata={"llm_output_type": str(type(llm_output))}
                )
            return None

        if not text:
            return None

        match = _JSON_FENCE.search(text)
        if match:
            json_str = match.group(1).strip()
        else:
            json_str = text.strip()

        try:
            parsed_data = json.loads(json_str)
            return parsed_data
        except json.JSONDecodeError as e:
            if UserConfig.is_sensitive():
                llm_logger.error(
                    "Failed to decode JSON from LLM output",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name
                )
            else:
                llm_logger.error(
                    "Failed to decode JSON from LLM output",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name,
                    exception=str(e),
                    metadata={"content": json_str}
                )
            return None
        except Exception as e:
            if UserConfig.is_sensitive():
                llm_logger.error(
                    "An unexpected error occurred during JSON parsing",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name
                )
            else:
                llm_logger.error(
                    "An unexpected error occurred during JSON parsing",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_name,
                    exception=str(e),
                    metadata={"content": json_str}
                )
            return None

    def _drain_json_fences(self, buffer: str, model_name: Optional[str]) -> tuple[list, str]:
        """取出缓冲区里每一个已经闭合的 ```json 围栏。

        单个 chunk 里可以有多个完整围栏，必须全部产出，不能只取第一个。
        JSON 不合法时停在该围栏，留给后续 chunk 或收尾逻辑处理。
        """
        parsed: list = []
        while True:
            match = _JSON_FENCE.search(buffer)
            if not match:
                break
            json_str = match.group(1).strip()
            try:
                parsed.append(json.loads(json_str))
            except json.JSONDecodeError as e:
                if UserConfig.is_sensitive():
                    llm_logger.error(
                        "An unexpected error occurred during streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name
                    )
                else:
                    llm_logger.error(
                        "An unexpected error occurred during streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name,
                        exception=str(e),
                        metadata={"content": buffer}
                    )
                break
            except Exception as e:
                if UserConfig.is_sensitive():
                    llm_logger.error(
                        "An unexpected error occurred during streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name
                    )
                else:
                    llm_logger.error(
                        "An unexpected error occurred during streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name,
                        exception=str(e),
                        metadata={"content": buffer}
                    )
                return parsed, ""
            # 分片可能刚好结束在下一个 json 围栏的起始行，保留行尾换行。
            buffer = buffer[match.end():].lstrip()
        return parsed, buffer

    async def stream_parse(self, streaming_inputs: AsyncIterator[Union[str, AssistantMessageChunk]]) -> AsyncIterator[
        Optional[Dict[str, Any]]]:
        """
        stream_parse json
        """
        buffer = ""
        model_name = None
        async for chunk in streaming_inputs:
            if isinstance(chunk, AssistantMessageChunk):
                if chunk.content:
                    buffer += chunk.content
                if chunk.usage_metadata:
                    model_name = chunk.usage_metadata.model_name
            elif isinstance(chunk, str):
                buffer += chunk
            else:
                if UserConfig.is_sensitive():
                    llm_logger.warning(
                        "Unsupported chunk type for stream_parse.",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name
                    )
                else:
                    llm_logger.warning(
                        "Unsupported chunk type for stream_parse.",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name,
                        metadata={"chunk_type": str(type(chunk))}
                    )
                continue

            found, buffer = self._drain_json_fences(buffer, model_name)
            if found:
                for parsed_data in found:
                    yield parsed_data
            elif buffer.strip().startswith("{") and buffer.strip().endswith("}"):
                try:
                    parsed_data = json.loads(buffer.strip())
                    yield parsed_data
                    buffer = ""
                except json.JSONDecodeError as e:
                    if UserConfig.is_sensitive():
                        llm_logger.error(
                            "An unexpected error occurred during streaming JSON parsing",
                            event_type=LogEventType.LLM_CALL_ERROR,
                            model_name=model_name
                        )
                    else:
                        llm_logger.error(
                            "An unexpected error occurred during streaming JSON parsing",
                            event_type=LogEventType.LLM_CALL_ERROR,
                            model_name=model_name,
                            exception=str(e),
                            metadata={"content": buffer}
                        )

                except Exception as e:
                    if UserConfig.is_sensitive():
                        llm_logger.error(
                            "An unexpected error occurred during streaming JSON parsing (direct)",
                            event_type=LogEventType.LLM_CALL_ERROR,
                            model_name=model_name
                        )
                    else:
                        llm_logger.error(
                            "An unexpected error occurred during streaming JSON parsing (direct)",
                            event_type=LogEventType.LLM_CALL_ERROR,
                            model_name=model_name,
                            exception=str(e),
                            metadata={"content": buffer}
                        )
                    buffer = ""

        if buffer.strip():
            found, buffer = self._drain_json_fences(buffer, model_name)
            for parsed_data in found:
                yield parsed_data
            rest = buffer.strip()
            if not rest:
                return
            match = _JSON_FENCE.search(rest)
            if match:
                json_str = match.group(1).strip()
            elif rest[:1] in '{["-0123456789tfn':
                # 裸 JSON：对象/数组，以及 null、true/false、数字、字符串标量。
                json_str = rest
            else:
                return

            try:
                parsed_data = json.loads(json_str)
                yield parsed_data
            except json.JSONDecodeError as e:
                if UserConfig.is_sensitive():
                    llm_logger.warning(
                        "Remaining buffer could not be fully parsed as JSON",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name
                    )
                else:
                    llm_logger.warning(
                        "Remaining buffer could not be fully parsed as JSON",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name,
                        exception=str(e),
                        metadata={"content": json_str}
                    )
            except Exception as e:
                if UserConfig.is_sensitive():
                    llm_logger.error(
                        "An unexpected error occurred during final streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name
                    )
                else:
                    llm_logger.error(
                        "An unexpected error occurred during final streaming JSON parsing",
                        event_type=LogEventType.LLM_CALL_ERROR,
                        model_name=model_name,
                        exception=str(e),
                        metadata={"content": json_str}
                    )
