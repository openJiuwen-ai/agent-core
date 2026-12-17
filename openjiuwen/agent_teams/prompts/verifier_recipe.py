# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Standing contract-verifier identity. The persona is installed at spawn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.agent_teams.prompts.loader import load_template

# Must satisfy spawn_teammate member_name rules (DNS-label kebab-case).
CONTRACT_VERIFIER_MEMBER_NAME = "contract-verifier"

_DESC_CN = (
    "常驻契约验收员：只验收交付契约与产物，不承担实现；"
    "对照 USER_REQUEST 与任务契约；主交付的默认 reviewer。"
)
_DESC_EN = (
    "Standing contract verifier: verifies delivery contracts and artifacts only; "
    "does not implement; judges against USER_REQUEST and the task contract; "
    "default reviewer for primary deliverables."
)
_DISPLAY_CN = "契约验收员"
_DISPLAY_EN = "Contract Verifier"


def is_contract_verifier(member_name: str | None) -> bool:
    """Whether ``member_name`` is the standing contract-verifier seat."""
    return bool(member_name) and member_name == CONTRACT_VERIFIER_MEMBER_NAME


def _prompt_language(language: str) -> str:
    return "en" if str(language).lower().startswith("en") else "cn"


def contract_verifier_template_path(*, language: str = "cn") -> Path:
    """Absolute path of ``contract_verifier.md`` for ``language``.

    Same file ``load_template("contract_verifier", language)`` reads.
    """
    lang = _prompt_language(language)
    return (Path(__file__).parent / lang / "contract_verifier.md").resolve()


def contract_verifier_prompt(*, language: str = "cn") -> str:
    """Full standing-verifier persona. Installed by the server at spawn."""
    lang = _prompt_language(language)
    return load_template("contract_verifier", lang).content.strip()


def temp_verifier_template_path(*, language: str = "cn") -> Path:
    """Absolute path of the part-time review rules for ``language``."""
    lang = _prompt_language(language)
    return (Path(__file__).parent / lang / "temp_verifier.md").resolve()


def temp_verifier_prompt(*, language: str = "cn") -> str:
    """Review rules for a reviewer who is not the standing seat.

    Does not name ``contract-verifier`` and is not installed as a persona.
    """
    lang = _prompt_language(language)
    return load_template("temp_verifier", lang).content.strip()


def build_verifier_spawn_recipe(*, language: str = "cn") -> dict[str, Any]:
    """Public identity of the standing verifier.

    Not returned by ``build_team``. ``spawn_teammate`` installs the persona
    when ``member_name`` is exactly ``contract-verifier``.
    """
    lang = _prompt_language(language)
    return {
        "member_name": CONTRACT_VERIFIER_MEMBER_NAME,
        "display_name": _DISPLAY_EN if lang == "en" else _DISPLAY_CN,
        "desc": _DESC_EN if lang == "en" else _DESC_CN,
    }


__all__ = [
    "CONTRACT_VERIFIER_MEMBER_NAME",
    "build_verifier_spawn_recipe",
    "contract_verifier_prompt",
    "contract_verifier_template_path",
    "is_contract_verifier",
    "temp_verifier_prompt",
    "temp_verifier_template_path",
]
