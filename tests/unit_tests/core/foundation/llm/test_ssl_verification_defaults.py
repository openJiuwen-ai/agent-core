"""SSL verification must default to on across every public model entry point."""

import inspect
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from openjiuwen.core.common.security.ssl_utils import SslUtils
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


def test_model_entry_points_load_an_additional_ca_with_verification_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_name = "Private test CA"
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ca_name)])
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "private.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SAFE_CERT_DIR", str(tmp_path))

    model = init_model("OpenAI", "gpt-4o-mini", "sk-test", "https://example.org/v1", ssl_cert=str(pem))
    react = ReActAgentConfig().configure_model_client(
        "OpenAI", "sk-test", "https://example.org/v1", "gpt-4o-mini", ssl_cert=str(pem),
    )
    for config in (model.model_client_config, react.model_client_config):
        assert config.verify_ssl is True
        assert config.ssl_cert == str(pem)
        context = SslUtils.create_strict_ssl_context(config.ssl_cert)
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert cert.public_bytes(serialization.Encoding.DER) in context.get_ca_certs(binary_form=True)
