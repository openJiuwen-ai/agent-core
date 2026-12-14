import os
from unittest.mock import patch, MagicMock, Mock

import pytest

from openjiuwen.core.context_engine import ContextEngineConfig, ContextEngine
from openjiuwen.core.session import WorkflowSession, NodeSession
from openjiuwen.core.session.node import Session
from openjiuwen.core.single_agent import create_agent_session
from openjiuwen.core.workflow import create_workflow_session
from openjiuwen.core.foundation.tool import LocalFunction, RestfulApi, ToolCard, RestfulApiCard
from openjiuwen.core.foundation.tool import tool
from openjiuwen.core.runner import Runner
from openjiuwen.core.workflow import WorkflowCard
from openjiuwen.core.workflow import Start, End
from openjiuwen.core.workflow import ToolComponentConfig, ToolComponent
from openjiuwen.core.workflow import Workflow
from openjiuwen.core.workflow.components.tool.tool_comp import ToolExecutable
from tests.unit_tests.core.workflow.mock_nodes import MockStartNode, MockEndNode


@pytest.fixture
def fake_ctx():
    return Session(NodeSession(WorkflowSession(), "test"))


@pytest.fixture()
def mock_tool_config():
    return ToolComponentConfig()


@pytest.fixture
def mock_tool_input():
    return {
        'location': 'Beijing',
        'date': 15
    }


@pytest.fixture
def mock_tool():
    os.environ["SSRF_PROTECT_ENABLED"] = "false"
    return RestfulApi(
        card=RestfulApiCard(
            name="test",
            description="test",
            input_params={
                "type": "object",
                "properties": {
                    "location": {"description": "location", "type": "string"},
                    "date": {"description": "date", "type": "integer"},
                },
                "required": ["location", "date"],
            },
            url="http://127.0.0.1:8000",
            headers={},
            method="GET",
        ),
    )


@pytest.fixture
def mock_tool_kwargs(mock_tool, mock_tool_config):
    return {
        "tool": mock_tool,
        "config": mock_tool_config
    }


@tool(
    card=ToolCard(
        id="test_local_function",
        name="test_local_function",
        description="测试本地函数",
        input_params={
            "type": "object",
            "properties": {
                "a": {"description": "参数1", "type": "string"},
                "b": {"description": "参数2", "type": ["integer", "null"], "default": 789},
            },
            "required": ["a"],
        },
    )
)
def test_local_function(a, b):
    return dict(res=a, info=b)


@pytest.mark.asyncio
async def test_tool_comp_preserves_required_empty_list(fake_ctx):
    def count_items(items: list[str]) -> int:
        return len(items)

    card = ToolCard(
        id="count_items",
        name="count_items",
        description="Count items",
        input_params={
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}}},
            "required": ["items"],
        },
    )
    component = ToolExecutable(ToolComponentConfig(tool_id=card.id)).set_tool(LocalFunction(card, count_items))
    result = await component.invoke({"items": []}, fake_ctx, context=Mock())
    assert result["error_code"] == 0
    assert result["data"] == 0


@patch('requests.request')
@patch('openjiuwen.core.foundation.tool.service_api.restful_api.RestfulApi._async_request')
@pytest.mark.asyncio
async def test_tool_comp_invoke(mock_async_request, mock_request, mock_tool_input,
                                mock_tool_kwargs, fake_ctx):
    tool_executable = ToolExecutable(mock_tool_kwargs["config"])
    tool_executable.set_tool(mock_tool_kwargs["tool"])

    # mock request的response
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "{}"
    mock_response.content = b"{}"
    mock_request.return_value = mock_response
    
    mock_async_request.return_value = {
        'code': 200,
        'data': {},
        'url': 'http://127.0.0.1:8000',
        'headers': {},
        'reason': 'OK',
        'message': 'success'
    }
    res = await tool_executable.invoke(mock_tool_input, fake_ctx, context=Mock())

    assert res.get('error_code') == 0


@patch('openjiuwen.core.workflow.components.tool.tool_comp.ToolExecutable.invoke')
@pytest.mark.asyncio
async def test_tool_comp_in_workflow(mock_invoke, mock_tool, mock_tool_config, fake_ctx):
    mock_invoke.return_value = 'res'
    mock_tool_config = ToolComponentConfig(tool_id="test_local_function")
    Runner.resource_mgr.add_tool(test_local_function)
    flow = Workflow()

    start_component = MockStartNode("s")
    end_component = MockEndNode("e")
    tool_component = ToolComponent(mock_tool_config)

    flow.set_start_comp("s", start_component)
    flow.set_end_comp("e", end_component)
    flow.add_workflow_comp("tool", tool_component)

    flow.add_connection("s", "tool")
    flow.add_connection("tool", "e")

    await flow.invoke({}, create_workflow_session(session_id="test"))


class TestToolComponent:

    @pytest.mark.asyncio
    async def test_invoke_workflow_with_start_tool_end(self):
        id = "tool_workflow"
        version = "1.0"
        name = "tool"
        flow = Workflow(card=WorkflowCard(name=name, id=id, version=version))

        start_component = Start()
        end_component = End({"responseTemplate": "{{output}}"})


        Runner.resource_mgr.add_tool(test_local_function)
        tool_component = ToolComponent(ToolComponentConfig(tool_id="test_local_function"))

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}", "name": "${name}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"output": "${tool.data}"})
        flow.add_workflow_comp("tool", tool_component, inputs_schema={"a": "${s.query}", "b": "${s.name}"})

        flow.add_connection("s", "tool")
        flow.add_connection("tool", "e")

        session_id = "test_tool"
        config = ContextEngineConfig()
        ce_engine = ContextEngine(config)
        workflow_context = await ce_engine.create_context(context_id="tool_workflow")
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()
        invoke_result = await flow.invoke({"query": "你好"}, workflow_session, workflow_context)
        assert invoke_result.result["response"] == "{'res': '你好', 'info': 789}"

    @pytest.mark.asyncio
    async def test_invoke_workflow_with_start_tool_end_with_compatible_interface(self):
        flow = Workflow(card=WorkflowCard(name="tool", id="mock", version="1.0"))

        start_component = Start()
        end_component = End({"responseTemplate": "{{output}}"})

        tool_component = ToolComponent(ToolComponentConfig())
        tool_component.bind_tool(test_local_function)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}", "name": "${name}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"output": "${tool.data}"})
        flow.add_workflow_comp("tool", tool_component, inputs_schema={"a": "${s.query}", "b": "${s.name}"})

        flow.add_connection("s", "tool")
        flow.add_connection("tool", "e")

        session_id = "test_tool_2"
        config = ContextEngineConfig()
        ce_engine = ContextEngine(config)
        workflow_context = await ce_engine.create_context(context_id="tool_workflow")
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()
        invoke_result = await flow.invoke({"query": "你好"}, workflow_session, workflow_context)
        assert invoke_result.result["response"] == "{'res': '你好', 'info': 789}"

    @patch('requests.request')
    @patch('openjiuwen.core.foundation.tool.service_api.restful_api.RestfulApi._async_request')
    @pytest.mark.asyncio
    async def test_invoke_workflow_with_start_tool_end_with_restful_api(self, mock_async_request, mock_request):
        os.environ["SSRF_PROTECT_ENABLED"] = "false"
        os.environ["RESTFUL_SSL_VERIFY"] = "false"
        flow = Workflow(card=WorkflowCard(name="tool", id="mock", version="1.0"))

        # Mock the expected weather API response
        expected_weather_data = {
            'city': 'Hangzhou', 
            'country': 'CN', 
            'weather': 'rainy',
            'temperature': 12.95, 
            'feels_like': 12.42, 
            'humidity': 81, 
            'wind_speed': 1.62
        }
        
        # Mock the RestfulApi._format_response return structure
        expected_tool_response = {
            'code': 200,
            'data': expected_weather_data,
            'url': 'http://127.0.0.1:9000/weather',
            'headers': {'content-type': 'application/json'},
            'reason': 'OK',
            'message': 'success'
        }
        
        mock_request.return_value = None  # Not used when _async_request is mocked
        mock_async_request.return_value = expected_tool_response

        weather_plugin = RestfulApi(
            card=RestfulApiCard(
                id="weather_123",
                name="WeatherReporter",
                description="天气查询插件",
                input_params={
                    "type": "object",
                    "properties": {
                        "location": {"description": "天气查询的地点，必须为英文", "type": "string"},
                    },
                    "required": ["location"],
                },
                url="http://127.0.0.1:9000/weather",
                headers={},
                method="GET",
            ),
        )

        start_component = Start()
        end_component = End({"responseTemplate": "{{output}}"})

        tool_component = ToolComponent(ToolComponentConfig())
        tool_component.bind_tool(weather_plugin)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}", "name": "${name}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"output": "${tool.data}"})
        flow.add_workflow_comp("tool", tool_component, inputs_schema={"location": "${s.query}"})

        flow.add_connection("s", "tool")
        flow.add_connection("tool", "e")

        session_id = "test_tool_restful"
        config = ContextEngineConfig()
        ce_engine = ContextEngine(config)
        workflow_context = await ce_engine.create_context(context_id="tool_workflow")
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()
        invoke_result = await flow.invoke({"query": "hangzhou"}, workflow_session, workflow_context)
        
        # Verify the mock was called correctly
        mock_async_request.assert_called_once()
        
        # Verify the workflow executed successfully  
        assert invoke_result is not None
        assert invoke_result.result is not None
        
        # Verify the result contains expected weather data
        response = invoke_result.result.get("response")
        assert response is not None
        
        # The response should contain the mocked weather data
        assert "Hangzhou" in str(response) or "hangzhou" in str(response).lower()
        
        # Verify the workflow completed successfully (no error_code attribute on WorkflowOutput)
        assert invoke_result.state.value == "COMPLETED"
        
        # Additional validation: ensure the weather data is complete
        assert "temperature" in str(response)
        assert "rainy" in str(response)


def test_tool_component_to_executable_without_tool_raises_init_failed(mock_tool):
    """Issue #3791: to_executable() raises COMPONENT_TOOL_INIT_FAILED when tool_id is None."""
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.common.exception.errors import BaseError

    comp = ToolComponent(ToolComponentConfig())
    with pytest.raises(BaseError) as exc_info:
        comp.to_executable()
    assert exc_info.value.code == StatusCode.COMPONENT_TOOL_INIT_FAILED.code

    executable = comp.bind_tool(mock_tool).to_executable()
    assert isinstance(executable, ToolExecutable)
