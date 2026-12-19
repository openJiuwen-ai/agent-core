# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import asyncio
import json
from copy import deepcopy
from typing import AsyncIterator, ClassVar, Dict, Any, Literal, Set

import aiohttp
from oauthlib.common import urlencode
from pydantic import BaseModel, Field, field_validator

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.common.logging import tool_logger, LogEventType
from openjiuwen.core.common.security.ssl_utils import SslUtils
from openjiuwen.core.common.security.url_utils import UrlUtils
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool import Tool
from openjiuwen.core.foundation.tool.auth.auth import ToolAuthConfig, ToolAuthResult
from openjiuwen.core.foundation.tool.base import Input, Output, ToolCard
from openjiuwen.core.foundation.tool.form_handler.form_handler_manager import FormHandlerManager
from openjiuwen.core.foundation.tool.service_api.api_param_mapper import APIParamLocation, APIParamMapper
from openjiuwen.core.foundation.tool.service_api.response_parser import ParserRegistry
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import ToolCallEvents


def _input_schema(params: Dict[str, Any] | type[BaseModel]) -> Dict[str, Any]:
    """Read parameter metadata without replacing the model used to validate requests."""
    return params if isinstance(params, dict) else params.model_json_schema()


def _input_aliases(params: Dict[str, Any] | type[BaseModel]) -> Dict[str, str]:
    """Map serialized field names back to the names declared in the REST input schema."""
    aliases = {}
    if isinstance(params, dict):
        return aliases
    for name, field in params.model_fields.items():
        input_name = field.validation_alias if field.validation_alias is not None else name
        output_name = field.serialization_alias if field.serialization_alias is not None else name
        if isinstance(input_name, str) and input_name != output_name:
            aliases[output_name] = input_name
    return aliases


class RestfulApiCard(ToolCard):
    """RESTful API tool card with HTTP method validation."""
    SUPPORTED_METHODS: ClassVar[Set[str]] = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    url: str = Field(..., description="Restful API path, such as: /api/v1/users")
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] = Field(
        default="POST",
        description="HTTP method (GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS)"
    )
    headers: Dict[str, Any] = Field(default_factory=dict, description="Request headers")
    queries: Dict[str, Any] = Field(default_factory=dict, description="Request query parameters")
    paths: Dict[str, Any] = Field(default_factory=dict, description="Path parameters for URL placeholders")
    timeout: float = Field(default=60.0, ge=1.0, le=300.0, description="Request timeout in seconds")
    max_response_byte_size: int = Field(default=10 * 1024 * 1024, description="Response max size in bytes")

    @field_validator('method')
    @classmethod
    def validate_method(cls, v: str) -> str:
        v_upper = v.upper()
        if v_upper not in cls.SUPPORTED_METHODS:
            raise build_error(StatusCode.TOOL_RESTFUL_API_CARD_CONFIG_INVALID,
                              reason=f"support invalid method, method={v}, only accepts: {cls.SUPPORTED_METHODS}.")
        return v_upper

    @field_validator('url')
    @classmethod
    def validate_url(cls, v: str) -> str:
        try:
            UrlUtils.check_url_is_valid(v)
        except Exception as e:
            raise build_error(StatusCode.TOOL_RESTFUL_API_CARD_CONFIG_INVALID, cause=e,
                              reason=f"support invalid url, url={v}.")

        return v

    def model_post_init(self, __context):
        """Validate that URL path parameters are properly defined in input_params schema."""
        import re

        # Extract path parameter names from URL (e.g., {id}, {userId})
        url_path_params = set(re.findall(r'\{(\w+)\}', self.url))

        if not url_path_params:
            return  # No path parameters in URL, nothing to validate

        # Check if input_params schema is defined
        if not self.input_params:
            raise build_error(
                StatusCode.TOOL_RESTFUL_API_CARD_CONFIG_INVALID,
                reason=f"URL contains path parameters {url_path_params} but input_params schema is not defined. "
                       f"You must define input_params with 'location': 'path' for each path parameter. "
                       f"Example: {{'type': 'object', 'properties': {{'id': {{'type': 'integer', 'location': "
                       f"'path'}}}}}}"
            )

        # Get schema properties
        properties = _input_schema(self.input_params).get("properties", {})

        # Find which parameters are marked as path parameters
        schema_path_params = set()
        for param_name, param_def in properties.items():
            if param_def.get("location") == "path":
                schema_path_params.add(param_name)

        # Check if all URL path parameters are defined in schema
        missing_in_schema = url_path_params - schema_path_params
        if missing_in_schema:
            raise build_error(
                StatusCode.TOOL_RESTFUL_API_CARD_CONFIG_INVALID,
                reason=f"URL contains path parameters {missing_in_schema} that are not defined in input_params schema "
                       f"with 'location': 'path'. Please add them to your schema. "
                       f"Example: '{list(missing_in_schema)[0]}': {{'type': 'string', "
                       f"'description': 'Parameter description', 'location': 'path'}}"
            )

        # Warn if schema has path parameters not in URL (not an error, just informational)
        extra_in_schema = schema_path_params - url_path_params
        if extra_in_schema:
            tool_logger.warning(
                f"Schema defines path parameters {extra_in_schema} that are not used in URL {self.url}",
                UserWarning
            )


class RestfulApi(Tool):
    _RESTFUL_SSL_VERIFY = "RESTFUL_SSL_VERIFY"
    _RESTFUL_SSL_CERT = "RESTFUL_SSL_CERT"

    def __init__(self, card: RestfulApiCard):
        super().__init__(card)
        self._url = card.url
        self._method = card.method
        self._timeout = card.timeout
        self._max_response_byte_size = card.max_response_byte_size
        self._input_aliases = _input_aliases(card.input_params)
        self._api_param_mapper = APIParamMapper(self._card.input_params,
                                                default_queries=card.queries,
                                                default_paths=card.paths,
                                                default_headers=card.headers)

    @staticmethod
    def get_parameters_by_location(card: RestfulApiCard) -> Dict[str, list]:
        """
        Helper method for GUI: Extract parameters organized by location.

        This is useful for GUI tools that need to display different input sections
        for path parameters, query parameters, headers, and body parameters.

        Args:
            card: RestfulApiCard configuration

        Returns:
            Dictionary with keys: 'path', 'query', 'header', 'body', 'form'
            Each value is a list of parameter definitions with: name, type, description, required

        Example:
            >>> card = RestfulApiCard(
            ...     url="http://api.example.com/api/v1/Activities/{id}",
            ...     method="PUT",
            ...     input_params={
            ...         "type": "object",
            ...         "properties": {
            ...             "id": {"type": "integer", "description": "Activity ID", "location": "path"},
            ...             "name": {"type": "string", "description": "Activity name", "location": "body"}
            ...         },
            ...         "required": ["id"]
            ...     }
            ... )
            >>> params = RestfulApi.get_parameters_by_location(card)
            >>> params['path']
            [{'name': 'id', 'type': 'integer', 'description': 'Activity ID', 'required': True}]
            >>> params['body']
            [{'name': 'name', 'type': 'string', 'description': 'Activity name', 'required': False}]
        """
        result = {
            "path": [],
            "query": [],
            "header": [],
            "body": [],
            "form": []
        }

        if not card.input_params:
            return result

        schema = _input_schema(card.input_params)
        properties = schema.get("properties", {})
        required_fields = schema.get("required", [])

        for param_name, param_def in properties.items():
            location = param_def.get("location", "body")  # Default to body if not specified

            param_info = {
                "name": param_name,
                "type": param_def.get("type", "string"),
                "description": param_def.get("description", ""),
                "required": param_name in required_fields,
                "default": param_def.get("default")
            }

            result.setdefault(location, []).append(param_info)

        return result

    async def _async_request(self, map_results: dict, timeout: float, max_response_byte_size: int,
                             raise_for_status: True, request_args: dict = None):
        request_arg = deepcopy(request_args) if request_args and isinstance(request_args, dict) else {}
        # Methods that typically don't send body as JSON (send as query params instead)
        # GET, HEAD, OPTIONS, DELETE use params; POST, PUT, PATCH use json body
        # Note: While DELETE CAN have a body per HTTP spec, it's uncommon in REST APIs
        # If you need DELETE with body, explicitly mark parameters with "location": "body" in schema
        form_params = map_results.get(APIParamLocation.FORM, {})
        body_params = map_results.get(APIParamLocation.BODY, {})
        headers = map_results.get(APIParamLocation.HEADER, {})
        if form_params:
            headers = self._prepare_headers_for_form_data(headers)
            request_arg["data"] = await self._process_form_data(form_params, body_params)
        elif self._method in ["GET", "HEAD", "OPTIONS", "DELETE"]:
            request_arg["params"] = body_params
        else:
            # POST, PUT, PATCH send data as JSON in request body
            request_arg["json"] = body_params
        from openjiuwen.core.foundation.tool.auth.auth_callback import AuthType
        from openjiuwen.core.runner import Runner
        framework = Runner.callback_framework
        auth_result = await framework.trigger(
            ToolCallEvents.TOOL_AUTH,
            auth_config=ToolAuthConfig(
                auth_type=AuthType.SSL,
                config={
                    "verify_switch_env": self._RESTFUL_SSL_VERIFY,
                    "ssl_cert_env": self._RESTFUL_SSL_CERT,
                    "url": self._url,

                },
                tool_type="restful_api",
                tool_id=self.card.id,
            ),
        )
        connector = None
        if isinstance(auth_result, list):
            for item in auth_result:
                if item and isinstance(item, ToolAuthResult) and item.success:
                    connector = item.auth_data.get("connector")
                    break
        url = self._url
        path_params = {k: str(v) for k, v in map_results.get(APIParamLocation.PATH).items()}
        if path_params:
            url = url.format(**path_params)
        query_params = []
        for k, v in map_results.get(APIParamLocation.QUERY, {}).items():
            if isinstance(v, list):
                # parse ids=[1,2,3] for ids=1&ids=2&ids=3
                for item in v:
                    query_params.append((k, item))
            else:
                query_params.append((k, v))

        if query_params:
            url = f'{url}?{urlencode(query_params)}'
        proxy = UrlUtils.get_global_proxy_url(url)
        tool_logger.info(
            f"Proxy enabled for {url}: {proxy is not None}",
            event_type=LogEventType.TOOL_CALL_START
        )
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.request(
                    self._method,
                    url,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                    proxy=proxy,
                    **request_arg,
            ) as response:
                if raise_for_status is not False:
                    response.raise_for_status()
                response_data = await self._format_response(response, max_response_byte_size)
        return response_data

    async def invoke(self, inputs: Input, **kwargs) -> Output:
        final_timeout = self._timeout
        try:
            if self._card.input_params is not None:
                await trigger(
                    ToolCallEvents.TOOL_PARSE_STARTED,
                    tool_name=self.card.name, tool_id=self.card.id,
                    raw_inputs=inputs, schema=self._card.input_params)
                inputs = SchemaUtils.format_with_schema(inputs, self._card.input_params,
                                                        skip_none_value=kwargs.get("skip_none_value", False),
                                                        skip_validate=kwargs.get("skip_inputs_validate", False))
                await trigger(
                    ToolCallEvents.TOOL_PARSE_FINISHED,
                    tool_name=self.card.name, tool_id=self.card.id,
                    formatted_inputs=inputs)
            # Formatting uses model_dump(by_alias=True), while the mapper reads validation names.
            if self._input_aliases:
                inputs = {self._input_aliases.get(key, key): value for key, value in inputs.items()}
            map_results = self._api_param_mapper.map(inputs, default_location=APIParamLocation.BODY)
            final_timeout = kwargs.get("timeout", self._timeout)
            return await self._async_request(map_results,
                                             final_timeout,
                                             kwargs.get("max_response_byte_size", self._max_response_byte_size),
                                             kwargs.get("raise_for_status", True),
                                             kwargs.get("request_args", {}))
        except (aiohttp.ConnectionTimeoutError, asyncio.TimeoutError) as e:
            tool_logger.error(
                f"RestfulApi request timeout for {self.card.name}: {str(e)}",
                event_type=LogEventType.TOOL_CALL_ERROR,
                exception=str(e)
            )
            raise build_error(StatusCode.TOOL_RESTFUL_API_EXECUTION_TIMEOUT, cause=e,
                              method="invoke", timeout=final_timeout, card=self.card)
        except aiohttp.ClientResponseError as e:
            tool_logger.error(
                f"RestfulApi response error for {self.card.name}: status={e.status}, message={e.message}",
                event_type=LogEventType.TOOL_CALL_ERROR,
                exception=str(e)
            )
            raise build_error(StatusCode.TOOL_RESTFUL_API_RESPONSE_ERROR, cause=e,
                              method="invoke", code=e.status, reason=e.message,
                              card=self.card)
        except BaseError as e:
            tool_logger.error(
                f"RestfulApi execution error for {self.card.name}: {str(e)}",
                event_type=LogEventType.TOOL_CALL_ERROR,
                exception=str(e)
            )
            raise e
        except Exception as e:
            tool_logger.error(
                f"RestfulApi execution unknown error for {self.card.name}: {str(e)}",
                event_type=LogEventType.TOOL_CALL_ERROR,
                exception=str(e)
            )
            raise build_error(StatusCode.TOOL_RESTFUL_API_EXECUTION_ERROR, cause=e,
                              method="invoke", reason=str(e),
                              card=self.card)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        raise build_error(StatusCode.TOOL_STREAM_NOT_SUPPORTED, card=self._card)

    async def _format_response(self, response: aiohttp.ClientResponse, response_bytes_size_limit):
        """Format response using parser registry"""
        content = bytearray()
        response_headers = dict(response.headers)
        async for chunk in response.content.iter_chunked(1024):
            content.extend(chunk)
            if len(content) > response_bytes_size_limit:
                raise build_error(StatusCode.TOOL_RESTFUL_API_RESPONSE_SIZE_EXCEED_LIMIT,
                                  method="invoke", max_length=response_bytes_size_limit, actual_length=len(content),
                                  card=self._card)

        status_code = response.status
        try:
            parsed_response = ParserRegistry().parse(
                response_headers=response_headers,
                response_data=content,
                status_code=status_code
            )
            results = dict(code=status_code,
                           data=parsed_response,
                           url=str(response.url),
                           headers=response_headers,
                           reason=response.reason)
            if 200 <= status_code < 300:
                results["message"] = "success"
            else:
                results["message"] = response.reason
            return results
        except Exception as e:
            raise build_error(
                StatusCode.TOOL_RESTFUL_API_RESPONSE_PROCESS_ERROR,
                cause=e,
                card=self._card,
                reason=e
            )

    def get_method(self):
        return self._method

    async def _process_form_data(
            self,
            form_params: Dict[str, Any],
            body_params: Dict[str, Any]
    ) -> aiohttp.FormData:
        """
        Process form parameters using FormHandlerManager.

        Args:
            form_params: Parameters with location=form, format: {param_name: {"form_handler_type": xxx, "value": xxx}}
            body_params: Parameters with location=body (merged into form)

        Returns:
            aiohttp.FormData object
        """
        form_handler_manager = FormHandlerManager()
        final_form_data = aiohttp.FormData()

        for param_name, param_info in form_params.items():
            form_handler_type = param_info["form_handler_type"]
            value = param_info["value"]

            handler = form_handler_manager.get_handler(form_handler_type)()
            final_form_data = await handler.handle(
                form=final_form_data,
                form_data={param_name: value},
            )

        for param_name, param_value in body_params.items():
            if param_value is None:
                continue
            final_form_data.add_field(param_name, json.dumps(param_value), content_type="application/json")

        return final_form_data

    def _prepare_headers_for_form_data(self, headers: Dict[str, Any]) -> Dict[str, Any]:
        """
        Prepare headers for FormData requests, removing conflicting Content-Type.

        When using aiohttp.FormData to upload files, aiohttp automatically sets
        the correct multipart/form-data Content-Type (including boundary).
        Manually setting Content-Type will cause the request to fail.

        Args:
            headers: Original headers

        Returns:
            Processed headers (with Content-Type removed)
        """
        if not headers:
            return {}

        processed_headers = {}
        for key, value in headers.items():
            if key.lower() != "content-type":
                processed_headers[key] = value
            else:
                tool_logger.debug(
                    f"Content-Type header '{value}' removed for multipart/form-data request. "
                    f"aiohttp will set the correct Content-Type automatically."
                )

        return processed_headers
