# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""Version numbers and whitespace-separated comparison lists.

A version is ``MAJOR.MINOR.PATCH`` with an optional prerelease stage
(``a``/``alpha``, ``b``/``beta``, ``rc``) and an optional post-release marker
(``post``/``fix``): ``1.0.0``, ``0.2.9b5``, ``0.2.9.beta5``, ``0.2.10.post1``,
``0.2.10-fix1``. A stage keyword must be followed by a non-negative number, so
``1.0.0-beta`` is rejected while ``1.0.0b0`` is accepted. Ordering follows the
release train order: prerelease < release < post-release. A specifier such as
``>=1.0.0 <2.0.0`` matches only when every clause matches. An empty specifier
matches any version.
"""

import re
from functools import total_ordering
from typing import NamedTuple

_VERSION_RE = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)"
    r"(?:[.-]?(a|b|rc|alpha|beta)\.?(\d+))?"
    r"(?:[.-]?(post|fix)\.?(\d+))?"
    r"(?:\+[0-9A-Za-z.\-]+)?$",
    re.IGNORECASE,
)
_CLAUSE_RE = re.compile(r"^(>=|<=|!=|==|>|<)?\s*(\S+)$")
_STAGE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2, "": 3}
_STAGE_NAME = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "rc": "rc"}


class _VersionKey(NamedTuple):
    """Comparison key in release train order: prerelease < release < post-release."""

    major: int
    minor: int
    patch: int
    stage: int
    stage_number: int
    post_number: int


@total_ordering
class Version:
    """Numeric release with an optional prerelease stage and post-release marker."""

    __slots__ = ("major", "minor", "patch", "stage", "stage_number", "post_number")

    def __init__(
        self,
        major: int,
        minor: int,
        patch: int,
        stage: str = "",
        stage_number: int = 0,
        post_number: int | None = None,
    ) -> None:
        self.major = major
        self.minor = minor
        self.patch = patch
        self.stage = stage
        self.stage_number = stage_number
        self.post_number = post_number

    @property
    def _key(self) -> _VersionKey:
        return _VersionKey(
            self.major,
            self.minor,
            self.patch,
            _STAGE_RANK[self.stage],
            self.stage_number,
            -1 if self.post_number is None else self.post_number,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key == other._key

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key < other._key

    def __hash__(self) -> int:
        return hash(self._key)

    def __repr__(self) -> str:
        return (
            f"Version({self.major}, {self.minor}, {self.patch}, "
            f"stage={self.stage!r}, stage_number={self.stage_number}, "
            f"post_number={self.post_number})"
        )

    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.stage:
            text += f"{self.stage}{self.stage_number}"
        if self.post_number is not None:
            text += f".post{self.post_number}"
        return text


def parse_version(text: str) -> Version:
    """Parse ``MAJOR.MINOR.PATCH`` with optional prerelease and post-release parts.

    Raises:
        ValueError: The text is not a version this module understands.
    """

    match = _VERSION_RE.fullmatch(str(text).strip())
    if match is None:
        raise ValueError(
            "version must be MAJOR.MINOR.PATCH with an optional numerically "
            "suffixed prerelease (a/b/rc) or post-release (post/fix), "
            f"e.g. 0.2.9b5 or 0.2.10-fix2, got {text!r}"
        )
    major, minor, patch = (int(part) for part in match.groups()[:3])
    stage = _STAGE_NAME.get((match.group(4) or "").lower(), "")
    stage_number = int(match.group(5) or 0)
    post_number = int(match.group(7) or 0) if match.group(6) else None
    return Version(major, minor, patch, stage, stage_number, post_number)


def specifier_matches(version: str, specifier: str) -> bool:
    """Return whether ``version`` satisfies every clause in ``specifier``.

    Raises:
        ValueError: A version or a clause cannot be parsed.
    """

    parsed = parse_version(version)
    text = specifier.strip()
    if not text:
        return True
    for clause in text.split():
        match = _CLAUSE_RE.fullmatch(clause)
        if match is None:
            raise ValueError(f"cannot parse version specifier clause {clause!r}")
        operator = match.group(1) or "=="
        try:
            other = parse_version(match.group(2))
        except ValueError as exc:
            raise ValueError(f"cannot parse version specifier clause {clause!r}") from exc
        if not _compare(parsed, operator, other):
            return False
    return True


def _compare(left: Version, operator: str, right: Version) -> bool:
    if operator == "==":
        return left == right
    if operator == "!=":
        return left != right
    if operator == ">":
        return left > right
    if operator == ">=":
        return left >= right
    if operator == "<":
        return left < right
    if operator == "<=":
        return left <= right
    raise ValueError(f"unsupported version comparison {operator}")
