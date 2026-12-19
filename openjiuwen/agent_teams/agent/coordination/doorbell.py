# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Mention-gated zero-poll wakeup doorbell for agent_teams shared boards.

Provides :func:`parse_mentions` and :class:`MentionDoorbell`, enabling sleeping
team members to park on an :class:`asyncio.Event` at zero CPU/token cost until
explicitly addressed via ``@member``, ``@#channel``, or ``@all`` (with
missed-wakeup protection via monotonic sequence cursors and safe unregister
wakeup so parked coroutines never hang).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Literal

WakeMode = Literal["mentions_only", "all"]

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@(#?[A-Za-z0-9][A-Za-z0-9_-]{0,63})\b")


def _normalize_member_name(name: str) -> str:
    return str(name or "").strip()


def _normalize_channel_name(channel: str) -> str:
    return str(channel or "").strip().lstrip("#")


def parse_mentions(text: str) -> list[str]:
    """Extract unique ``@member``, ``@#channel``, and ``@all`` tokens in order.

    Email-like strings (e.g. ``user@example.com``) are ignored thanks to the
    negative lookbehind on identifier/email characters.
    """
    if not text or not isinstance(text, str):
        return []
    seen: set[str] = set()
    tokens: list[str] = []
    for match in _MENTION_RE.finditer(text):
        tok = match.group(1)
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


@dataclass
class _MemberSlot:
    name: str
    event: asyncio.Event
    wake_mode: WakeMode = "mentions_only"
    channels: frozenset[str] = frozenset({"main"})
    last_matching_seq: int = 0
    unregistered: bool = False


class MentionDoorbell:
    """Zero-poll ``asyncio.Event`` wakeup router with missed-wakeup protection.

    - Members registered with ``wake_mode="mentions_only"`` wake only when
      explicitly mentioned (``@name``), subscribed channel-mentioned
      (``@#channel``), or broadcast-mentioned (``@all``), and never on their
      own messages.
    - Members registered with ``wake_mode="all"`` wake on any post from another
      member.
    - ``wait_for_mention(member_name, since_seq=N)`` returns immediately if a
      matching post with ``seq > N`` has already arrived, preventing lost
      wakeups between a member's last read and its sleep call.
    - ``unregister(member_name)`` wakes any parked waiter and causes
      ``wait_for_mention`` to return ``False`` cleanly without hanging.
    """

    def __init__(self) -> None:
        self._slots: dict[str, _MemberSlot] = {}

    def register(
        self,
        member_name: str,
        *,
        wake_mode: WakeMode = "mentions_only",
        channels: tuple[str, ...] = ("main",),
    ) -> None:
        """Register or update a member's doorbell slot."""
        name = _normalize_member_name(member_name)
        if not name:
            raise ValueError("member_name must be non-empty")
        if wake_mode not in ("mentions_only", "all"):
            raise ValueError(f"Unsupported wake_mode: {wake_mode!r}")
        norm_channels = frozenset(
            ch for ch in (_normalize_channel_name(c) for c in channels) if ch
        )
        existing = self._slots.get(name)
        if existing is not None:
            existing.wake_mode = wake_mode
            existing.channels = norm_channels
            return
        self._slots[name] = _MemberSlot(
            name=name,
            event=asyncio.Event(),
            wake_mode=wake_mode,
            channels=norm_channels,
        )

    def unregister(self, member_name: str) -> None:
        """Remove a member's doorbell slot and wake any parked waiter cleanly."""
        name = _normalize_member_name(member_name)
        slot = self._slots.pop(name, None)
        if slot is not None:
            slot.unregistered = True
            slot.event.set()

    def set_wake_mode(self, member_name: str, wake_mode: WakeMode) -> None:
        """Switch a registered member between ``mentions_only`` and ``all``."""
        if wake_mode not in ("mentions_only", "all"):
            raise ValueError(f"Unsupported wake_mode: {wake_mode!r}")
        name = _normalize_member_name(member_name)
        if name not in self._slots:
            raise KeyError(f"Unknown member: {member_name!r}")
        self._slots[name].wake_mode = wake_mode

    def notify(
        self,
        *,
        seq: int,
        sender: str,
        content: str,
        mentions: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Wake targeted members for message ``seq``; returns woken member names."""
        sender_norm = _normalize_member_name(sender)
        raw_targets = mentions if mentions is not None else parse_mentions(content)
        targets = {str(t).strip().lstrip("@") for t in raw_targets if str(t).strip()}
        woken: list[str] = []
        for name, slot in self._slots.items():
            if name == sender_norm:
                continue
            should_wake = (
                slot.wake_mode == "all"
                or "all" in targets
                or name in targets
                or any(f"#{ch}" in targets for ch in slot.channels)
            )
            if should_wake:
                slot.last_matching_seq = max(slot.last_matching_seq, int(seq))
                slot.event.set()
                woken.append(name)
        return woken

    async def wait_for_mention(
        self,
        member_name: str,
        *,
        since_seq: int,
        timeout: float | None = None,
    ) -> bool:
        """Sleep until a matching message with ``seq > since_seq`` arrives.

        Returns ``True`` when woken by a matching message, or ``False`` on
        timeout or if the member is unregistered/replaced while parked.
        """
        name = _normalize_member_name(member_name)
        slot = self._slots.get(name)
        if slot is None:
            raise KeyError(f"Unknown member: {member_name!r}")
        if slot.last_matching_seq > int(since_seq):
            slot.event.clear()
            return True
        slot.event.clear()
        try:
            if timeout is None:
                await slot.event.wait()
            else:
                await asyncio.wait_for(slot.event.wait(), timeout=max(0.0, float(timeout)))
            slot.event.clear()
            # Re-verify slot is still active and not unregistered/replaced
            if slot.unregistered or self._slots.get(name) is not slot:
                return False
            return slot.last_matching_seq > int(since_seq)
        except asyncio.TimeoutError:
            return False


__all__ = ["MentionDoorbell", "WakeMode", "parse_mentions"]
