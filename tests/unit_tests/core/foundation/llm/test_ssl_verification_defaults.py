"""SSL verification must default to on across every public model entry point."""

import inspect

from openjiuwen.core.foundation.llm import ModelClientConfig, init_model
from openjiuwen.core.single_agent.agents.react_agent import ReActAgentConfig


def test_init_model_verifies_ssl_by_default():
    default = inspect.signature(init_model).parameters["verify_ssl"].default
    assert default is True


def test_configure_model_client_verifies_ssl_by_default():
    config = ReActAgentConfig()
    config.configure_model_client(
        provider="OpenAI",
        api_key="sk-test",
        api_base="https://127.0.0.1:1/v1",
        model_name="gpt-4o-mini",
    )

    assert config.model_client_config.verify_ssl is True


def test_model_client_config_verifies_ssl_by_default():
    config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test",
        api_base="https://127.0.0.1:1/v1",
    )

    assert config.verify_ssl is True


def test_entry_points_still_honor_an_explicit_disable():
    config = ReActAgentConfig()
    config.configure_model_client(
        provider="OpenAI",
        api_key="sk-test",
        api_base="https://127.0.0.1:1/v1",
        model_name="gpt-4o-mini",
        verify_ssl=False,
    )
    model = init_model(
        provider="OpenAI",
        model_name="gpt-4o-mini",
        api_key="sk-test",
        api_base="https://127.0.0.1:1/v1",
        verify_ssl=False,
    )

    assert config.model_client_config.verify_ssl is False
    assert model.model_client_config.verify_ssl is False
