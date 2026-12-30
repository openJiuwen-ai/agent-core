"""Configuration management for OpenJiuWen CLI.

Three-layer priority:
    settings.json < environment variables < CLI arguments.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


def _default_workspace() -> str:
    """Return the default CLI workspace path."""
    return str(Path.home() / ".openjiuwen" / "workspace")


#: Fixed path for the user-level settings file.
SETTINGS_PATH = Path.home() / ".openjiuwen" / "settings.json"

#: The values of ``LLMApiMode``. Spelled out because the CLI reads its config before the SDK is imported.
API_MODES = ("chat_completions", "responses", "anthropic_messages")


def load_settings_json(
    path: Optional[Path] = None,
) -> dict[str, Any]:
    """Load settings from ``~/.openjiuwen/settings.json``.

    Args:
        path: Override for the settings file path
            (useful in tests).

    Returns:
        Parsed dict, or ``{}`` on missing / invalid file.
        Never raises.
    """
    p = path or SETTINGS_PATH
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_settings_json(
    data: dict[str, Any],
    path: Optional[Path] = None,
) -> Path:
    """Save settings to ``~/.openjiuwen/settings.json``.

    Merges *data* into the existing file (new keys override).

    Args:
        data: Key-value pairs to write.
        path: Override for the settings file path.

    Returns:
        The resolved file path.
    """
    p = path or SETTINGS_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = load_settings_json(p)
    existing.update(data)
    p.write_text(
        json.dumps(existing, indent=2, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    return p


@dataclass
class CLIConfig:
    """CLI runtime configuration.

    Args:
        provider: LLM provider name (e.g. ``"OpenAI"``, ``"DashScope"``).
        model: Model name (e.g. ``"gpt-4o"``).
        api_key: Provider API key.
        api_base: Provider API base URL.
        api_mode: The API the model is called through: ``"chat_completions"``,
            ``"responses"`` or ``"anthropic_messages"``. Empty means Chat Completions.
        max_iterations: Maximum ReAct + TaskLoop iterations.
        max_tokens: Maximum tokens per model call.
        server_url: Remote agent-server URL; empty means local mode.
        cwd: Working directory (filled at runtime).
        workspace: Agent workspace directory for rail state
            (memory, todo, skills, etc.).
        verbose: Enable verbose logging.
        ssl_cert: Optional CA bundle path for model connections.
    """

    provider: str = "OpenAI"
    model: str = "gpt-4o"
    api_key: str = ""
    api_base: str = "https://api.openai.com/v1"
    api_mode: str = ""
    max_iterations: int = 30
    max_tokens: int = 8192
    server_url: str = ""
    cwd: str = field(default_factory=os.getcwd)
    workspace: str = field(default_factory=_default_workspace)
    verbose: bool = False
    ssl_cert: str | None = None

    def validate(self) -> None:
        """Validate configuration values.

        Raises:
            ValueError: If ``api_key`` is missing (local mode),
                ``max_tokens`` is dangerously small, or ``api_mode``
                is not a known mode.
        """
        if not self.api_key and not self.server_url:
            raise ValueError(
                "API key not set. Use --api-key, "
                "OPENJIUWEN_API_KEY, or add to "
                "~/.openjiuwen/settings.json."
            )
        if self.max_tokens < 256:
            raise ValueError(
                f"max_tokens={self.max_tokens} is dangerously small "
                f"(min 256). Check OPENJIUWEN_MAX_TOKENS."
            )
        if self.max_iterations < 1:
            raise ValueError(
                f"max_iterations={self.max_iterations} must be >= 1."
            )
        if self.ssl_cert is not None:
            if not isinstance(self.ssl_cert, str) or not self.ssl_cert.strip():
                raise ValueError("OPENJIUWEN_SSL_CERT must point to a CA bundle file.")
            cert = Path(self.ssl_cert).expanduser()
            if not cert.is_file():
                raise ValueError("OPENJIUWEN_SSL_CERT must point to a CA bundle file.")
            self.ssl_cert = str(cert.resolve())
        if self.api_mode and self.api_mode not in API_MODES:
            raise ValueError(
                f"api_mode={self.api_mode!r} is not one of {', '.join(API_MODES)}. "
                "Check --api-mode, OPENJIUWEN_API_MODE or apiMode in settings.json."
            )


def _int_setting(value: object, *, option: str) -> int:
    """Coerce a settings/env value to int, reporting bad types as ValueError.

    The Click commands turn ``ValueError`` into one ``Error: ...`` line; a
    bare ``TypeError`` from ``int()`` (e.g. a settings.json object where a
    number belongs) escaped them and printed a traceback instead.
    """
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{option} must be an integer, got {value!r}") from exc


def load_config(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    server_url: Optional[str] = None,
    workspace: Optional[str] = None,
    verbose: bool = False,
    api_mode: str | None = None,
) -> CLIConfig:
    """Build a :class:`CLIConfig` by merging three layers.

    Priority (highest first):
        *CLI arguments* > *environment variables* >
        *settings.json* > *defaults*.

    Args:
        provider: Override for ``OPENJIUWEN_PROVIDER``.
        model: Override for ``OPENJIUWEN_MODEL``.
        api_key: Override for ``OPENJIUWEN_API_KEY``.
        api_base: Override for ``OPENJIUWEN_API_BASE``.
        server_url: Override for ``OPENJIUWEN_SERVER_URL``.
        workspace: Override for ``OPENJIUWEN_WORKSPACE``.
        verbose: Enable verbose logging.
        api_mode: Override for ``OPENJIUWEN_API_MODE``.

    Returns:
        Validated :class:`CLIConfig` instance.

    Raises:
        ValueError: If validation fails
            (see :meth:`CLIConfig.validate`).
    """
    settings = load_settings_json()

    cfg = CLIConfig(
        provider=(
            provider
            or os.getenv("OPENJIUWEN_PROVIDER")
            or settings.get("provider")
            or "OpenAI"
        ),
        model=(
            model
            or os.getenv("OPENJIUWEN_MODEL")
            or settings.get("model")
            or "gpt-4o"
        ),
        api_key=(
            api_key
            or os.getenv("OPENJIUWEN_API_KEY")
            or settings.get("apiKey")
            or ""
        ),
        api_base=(
            api_base
            or os.getenv("OPENJIUWEN_API_BASE")
            or settings.get("apiBase")
            or "https://api.openai.com/v1"
        ),
        api_mode=str(
            api_mode
            or os.getenv("OPENJIUWEN_API_MODE")
            or settings.get("apiMode")
            or ""
        ).strip(),
        max_iterations=_int_setting(
            os.getenv("OPENJIUWEN_MAX_ITERATIONS")
            or settings.get("maxIterations")
            or 30,
            option="max_iterations",
        ),
        max_tokens=_int_setting(
            os.getenv("OPENJIUWEN_MAX_TOKENS")
            or settings.get("maxTokens")
            or 8192,
            option="max_tokens",
        ),
        server_url=(
            server_url
            or os.getenv("OPENJIUWEN_SERVER_URL")
            or settings.get("serverUrl")
            or ""
        ),
        workspace=(
            workspace
            or os.getenv("OPENJIUWEN_WORKSPACE")
            or settings.get("workspace")
            or _default_workspace()
        ),
        verbose=verbose,
        ssl_cert=os.getenv("OPENJIUWEN_SSL_CERT") or settings.get("sslCert"),
    )
    cfg.validate()
    return cfg
