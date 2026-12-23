# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Version parsing, release-train ordering, and ``requires.host`` gating."""

import pytest

from openjiuwen.core.extension.versions import parse_version, specifier_matches


def test_accepts_plain_and_suffixed_versions() -> None:
    expected = {
        "1.0.0": "1.0.0",
        "0.2.9b5": "0.2.9b5",
        "0.2.9.beta5": "0.2.9b5",
        "0.2.9-alpha1": "0.2.9a1",
        "1.0.0rc2": "1.0.0rc2",
        "0.2.10-fix2": "0.2.10.post2",
        "1.0.0.post0": "1.0.0.post0",
        "1.0.0+build.7": "1.0.0",
    }
    for text, rendered in expected.items():
        assert str(parse_version(text)) == rendered


def test_rejects_a_suffix_without_a_number() -> None:
    for text in ("1.0.0-beta", "1.0.0-rc", "1.0.0.post", "0.2.10-fix"):
        with pytest.raises(ValueError, match="version must be MAJOR.MINOR.PATCH"):
            parse_version(text)


def test_rejects_versions_outside_the_supported_grammar() -> None:
    for text in ("1.0", "1.0.0.0", "v1.0.0", "1.0.0-unknown1", ""):
        with pytest.raises(ValueError):
            parse_version(text)


def test_orders_prerelease_before_release_and_release_before_post() -> None:
    ordered = ["1.0.0a1", "1.0.0b1", "1.0.0rc1", "1.0.0", "1.0.0.post0", "1.0.0.post1", "1.0.1"]
    parsed = [parse_version(text) for text in ordered]
    for left, right in zip(parsed, parsed[1:]):
        assert left < right


def test_stage_aliases_share_identity() -> None:
    assert parse_version("0.2.9.beta5") == parse_version("0.2.9b5")
    assert hash(parse_version("0.2.9.beta5")) == hash(parse_version("0.2.9b5"))
    assert parse_version("1.0.0+abc") == parse_version("1.0.0")
    # A declared post-release outranks the plain release, including post0.
    assert parse_version("1.0.0.post0") != parse_version("1.0.0")
    assert parse_version("1.0.0") < parse_version("1.0.0.post0")


def test_host_gate_excludes_prerelease_but_accepts_post_release() -> None:
    assert specifier_matches("1.0.0rc1", ">=1.0.0") is False
    assert specifier_matches("1.0.0.post1", ">=1.0.0") is True
    assert specifier_matches("0.2.9b5", ">=0.2.0") is True
    assert specifier_matches("0.2.9b5", ">=0.2.10") is False


def test_specifier_clauses_combine_and_equality_is_exact() -> None:
    assert specifier_matches("1.0.0", ">=1.0.0 <2.0.0") is True
    assert specifier_matches("1.0.0", "==1.0.0") is True
    assert specifier_matches("1.0.0.post0", "==1.0.0") is False
    assert specifier_matches("1.0.0", "") is True


def test_specifier_errors_name_the_bad_clause() -> None:
    with pytest.raises(ValueError, match="cannot parse version specifier clause '>=1.0.0foo'"):
        specifier_matches("1.0.0", ">=1.0.0foo")
    with pytest.raises(ValueError, match="version must be MAJOR.MINOR.PATCH"):
        specifier_matches("not-a-version", ">=1.0.0")
