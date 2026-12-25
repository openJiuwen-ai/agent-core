# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""子 Agent 委托审批注册表：保持子 Agent 协程存活，路由答案到 pending Future。

审批路由依赖 harness 的会话 / 子 Agent 生命周期，因此实现留在 core；
权限语义由本包 :mod:`.models` / :mod:`.grant_store` 提供。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar

logger = logging.getLogger(__name__)

# 过期事件只是 UI 终态通知，不能反过来阻塞子 Agent 的超时/取消收口。
_EXPIRY_NOTIFY_TIMEOUT_SECONDS = 1.0


class SubagentApprovalCancelled(RuntimeError):
    """Pending delegated approval was withdrawn by lifecycle management."""


class SubagentApprovalCapacityError(RuntimeError):
    """A scope/session already reached its delegated approval capacity."""


class SubagentApprovalTimeout(asyncio.TimeoutError):
    """A displayed approval card reached its response TTL.

    ``phase`` distinguishes the timeout position: ``response`` (card displayed,
    user did not answer), ``queue`` (never dispatched) and ``dispatch`` (sender
    did not finish). Callers use it to decide whether a rejection fingerprint
    may be recorded; older pins without ``phase`` behave as ``response``.
    """

    def __init__(self, *args: object, phase: str = "response") -> None:
        super().__init__(*args)
        self.phase = phase


class SubagentApprovalQueueTimeout(SubagentApprovalTimeout):
    """A queued approval never reached dispatch before its deadline."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, phase="queue")


class SubagentApprovalDispatchTimeout(SubagentApprovalTimeout):
    """Approval dispatch (sender) did not finish before its deadline."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, phase="dispatch")


class SubagentApprovalKind(str, Enum):
    """Delegated request types; answers may never cross these namespaces."""

    SKILL_LOAD = "skill_load"
    TOOL_PERMISSION = "tool_permission"


@dataclass(frozen=True)
class SubagentApprovalRequest:
    approval_id: str
    kind: SubagentApprovalKind
    session_id: str
    agent_scope_id: str
    tool_call_id: str
    payload: dict[str, Any]
    created_at: float = field(default_factory=time.time)


@dataclass
class _PendingApproval:
    request: SubagentApprovalRequest
    future: asyncio.Future[Any]
    loop: asyncio.AbstractEventLoop


ApprovalSender = Callable[[SubagentApprovalRequest], Awaitable[None]]
ApprovalExpirySender = Callable[[SubagentApprovalRequest, str], Awaitable[None]]


class SubagentApprovalRegistry:
    """Process-local, one-shot approval router with per-session serialization.

    同一 (session, scope) 允许多张审批排队（per-scope 上限），发卡仍由 session
    锁串行化；只有超过 per-scope / per-session 上限才拒绝。
    """

    _instance: ClassVar["SubagentApprovalRegistry | None"] = None

    def __init__(
        self,
        *,
        max_pending_per_session: int = 16,
        max_pending_per_scope: int = 8,
    ) -> None:
        if max_pending_per_session <= 0:
            raise ValueError("max_pending_per_session 必须大于 0")
        if max_pending_per_scope <= 0:
            raise ValueError("max_pending_per_scope 必须大于 0")
        self._guard = threading.RLock()
        self._pending: dict[str, _PendingApproval] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._max_pending_per_session = max_pending_per_session
        self._max_pending_per_scope = max_pending_per_scope

    @classmethod
    def get_instance(cls) -> "SubagentApprovalRegistry":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def peek_instance(cls) -> "SubagentApprovalRegistry | None":
        """返回已创建的单例；未创建时返回 ``None``（不触发初始化）。"""
        return cls._instance

    @classmethod
    def reset_instance_for_tests(cls) -> None:
        instance = cls._instance
        cls._instance = None
        if instance is not None:
            instance.clear_all()

    @property
    def pending_count(self) -> int:
        with self._guard:
            return len(self._pending)

    def pending_requests(self) -> tuple[SubagentApprovalRequest, ...]:
        with self._guard:
            return tuple(item.request for item in self._pending.values())

    async def request(
        self,
        *,
        kind: SubagentApprovalKind,
        session_id: str,
        agent_scope_id: str,
        tool_call_id: str,
        payload: dict[str, Any],
        sender: ApprovalSender,
        expiry_sender: ApprovalExpirySender | None = None,
        timeout: float,
    ) -> Any:
        sid = str(session_id or "").strip()
        scope = str(agent_scope_id or "").strip()
        call_id = str(tool_call_id or "").strip()
        if not sid or not scope or not call_id:
            raise ValueError("session_id、agent_scope_id、tool_call_id 均不能为空")
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")

        approval_id = f"subagent_{kind.value}_{uuid.uuid4().hex}"
        request = SubagentApprovalRequest(
            approval_id=approval_id,
            kind=kind,
            session_id=sid,
            agent_scope_id=scope,
            tool_call_id=call_id,
            payload=dict(payload),
        )
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        # 排队/发卡阶段的总截止：同 scope 多张卡排队时，等待 session 锁以及
        # sender 本身都必须有上界，否则队首 sender 卡住会让该 scope 最多
        # max_pending_per_scope 个工具调用无限期挂起（旧逻辑是快速 DENY）。
        # 应答 TTL（卡已发出后的 wait_for(timeout)）仍按原语义单独计时。
        deadline = loop.time() + timeout
        with self._guard:
            # 同一 scope 的并行工具调用会同时申请审批（一个 batch 里 3~8 个
            # read_file/bash 很常见）。旧逻辑遇到第二张就直接
            # SubagentApprovalCapacityError，调用方按 DENY 收口，工具被无声
            # 拒绝。这里改为按 scope 排队：pending 都可以登记，真正的发卡仍由
            # 下面的 session 锁串行化，用户一次只会看到一张卡，后续卡片在前一
            # 张应答后依次发出。只有超过 per-scope / per-session 上限才拒绝。
            scope_count = sum(
                item.request.session_id == sid and item.request.agent_scope_id == scope
                for item in self._pending.values()
            )
            if scope_count >= self._max_pending_per_scope:
                raise SubagentApprovalCapacityError(
                    f"scope pending approval limit reached: session={sid!r} "
                    f"scope={scope!r} limit={self._max_pending_per_scope}",
                )
            session_count = sum(item.request.session_id == sid for item in self._pending.values())
            if session_count >= self._max_pending_per_session:
                raise SubagentApprovalCapacityError(
                    f"session pending approval limit reached: session={sid!r} limit={self._max_pending_per_session}",
                )
            self._pending[approval_id] = _PendingApproval(request, future, loop)
            session_lock = self._session_locks.setdefault(sid, asyncio.Lock())
        sender_task: asyncio.Task[None] | None = None
        lock_acquired = False
        try:
            remaining = deadline - loop.time()
            if remaining <= 0:
                # Never dispatched: nothing to expire on the UI side.
                self._discard_pending(approval_id, future)
                raise SubagentApprovalQueueTimeout(
                    "delegated approval queue wait timed out",
                )
            try:
                await asyncio.wait_for(session_lock.acquire(), timeout=remaining)
                lock_acquired = True
            except asyncio.TimeoutError as exc:
                self._discard_pending(approval_id, future)
                raise SubagentApprovalQueueTimeout(
                    "delegated approval queue wait timed out",
                ) from exc
            try:
                if future.done():
                    return await future
                # sender 耗时（前端展示）不计入响应 TTL，但必须受排队总截止约束：
                # sender 一直不返回时不能无限持有 session 锁。
                remaining = deadline - loop.time()
                if remaining <= 0:
                    self._discard_pending(approval_id, future)
                    raise SubagentApprovalDispatchTimeout(
                        "delegated approval dispatch timed out",
                    )
                sender_task = asyncio.create_task(sender(request))
                done, _pending = await asyncio.wait(
                    {sender_task, future},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    if not sender_task.done():
                        sender_task.cancel()
                    await asyncio.gather(sender_task, return_exceptions=True)
                    self._discard_pending(approval_id, future)
                    await self._notify_expiry(expiry_sender, request, "timeout")
                    raise SubagentApprovalDispatchTimeout(
                        "delegated approval dispatch timed out",
                    )
                if future in done:
                    sender_completed = sender_task in done
                    sender_succeeded = False
                    if sender_completed and not sender_task.cancelled():
                        sender_succeeded = sender_task.exception() is None
                    if not sender_task.done():
                        sender_task.cancel()
                    await asyncio.gather(sender_task, return_exceptions=True)
                    try:
                        return await future
                    except SubagentApprovalCancelled:
                        if sender_succeeded:
                            await self._notify_expiry(
                                expiry_sender,
                                request,
                                "cancelled",
                            )
                        raise
                await sender_task
                # future 已完成时 wait_for 会立即返回结果或重抛其异常，
                # 由下方 except 分支统一收口，无需单独的 done() 快路径。
                try:
                    return await asyncio.wait_for(future, timeout=timeout)
                except asyncio.TimeoutError as exc:
                    # 先让迟到点击变为无效，再通知前端移除卡片；通知期间仍持有
                    # 当前 session 交互锁，避免下一张卡先于过期终态展示。
                    self._discard_pending(approval_id, future)
                    await self._notify_expiry(expiry_sender, request, "timeout")
                    raise SubagentApprovalTimeout(
                        "delegated approval response timed out",
                    ) from exc
                except SubagentApprovalCancelled:
                    await self._notify_expiry(expiry_sender, request, "cancelled")
                    raise
                except asyncio.CancelledError:
                    self._discard_pending(approval_id, future)
                    await self._notify_expiry(expiry_sender, request, "cancelled")
                    raise
            finally:
                if lock_acquired:
                    session_lock.release()
        finally:
            if sender_task is not None and not sender_task.done():
                sender_task.cancel()
                await asyncio.gather(sender_task, return_exceptions=True)
            with self._guard:
                current = self._pending.get(approval_id)
                if current is not None and current.future is future:
                    self._pending.pop(approval_id, None)
                # 该 session 已无 pending 时回收锁，避免长跑进程泄漏。
                if not any(item.request.session_id == sid for item in self._pending.values()):
                    self._session_locks.pop(sid, None)
            if not future.done():
                future.cancel()

    def resolve(
        self,
        *,
        session_id: str,
        approval_id: str,
        kind: SubagentApprovalKind,
        answer: Any,
        agent_scope_id: str | None = None,
    ) -> bool:
        sid = str(session_id or "").strip()
        rid = str(approval_id or "").strip()
        scope = str(agent_scope_id or "").strip()
        # approval_id is a unique uuid key; agent_scope_id is an optional
        # cross-check. OfficeClaw / relay often omit it on resume chat.send.
        if not sid or not rid:
            return False
        with self._guard:
            pending = self._pending.get(rid)
            if pending is None:
                return False
            request = pending.request
            if request.session_id != sid or request.kind != kind:
                return False
            if scope and request.agent_scope_id != scope:
                logger.warning(
                    "[skill_authorization] subagent.approval_scope_mismatch "
                    "session=%s expected_scope=%s got_scope=%s kind=%s",
                    sid,
                    request.agent_scope_id,
                    scope,
                    kind.value,
                )
                return False
            self._pending.pop(rid, None)
        pending.loop.call_soon_threadsafe(
            self._complete_future,
            pending.future,
            answer,
            None,
        )
        logger.info(
            "[skill_authorization] subagent.approval_resolved kind=%s session=%s scope=%s",
            kind.value,
            sid,
            request.agent_scope_id,
        )
        return True

    def cancel_scope(self, session_id: str, agent_scope_id: str) -> int:
        sid = str(session_id or "").strip()
        scope = str(agent_scope_id or "").strip()
        return self._cancel_matching(
            lambda item: item.request.session_id == sid and item.request.agent_scope_id == scope,
        )

    def cancel_session(self, session_id: str) -> int:
        sid = str(session_id or "").strip()
        return self._cancel_matching(lambda item: item.request.session_id == sid)

    def clear_all(self) -> int:
        return self._cancel_matching(lambda _item: True)

    def _cancel_matching(self, predicate: Callable[[_PendingApproval], bool]) -> int:
        with self._guard:
            matches = [rid for rid, item in self._pending.items() if predicate(item)]
            pending = [self._pending.pop(rid) for rid in matches]
            # 不在这里移除 session lock：被取消的 request 可能仍持有该锁并需要
            # 先发送终态事件。request.finally 会在协程退出后安全回收。
        for item in pending:
            item.loop.call_soon_threadsafe(
                self._complete_future,
                item.future,
                None,
                SubagentApprovalCancelled("delegated approval was cancelled"),
            )
        return len(pending)

    def _discard_pending(
        self,
        approval_id: str,
        future: asyncio.Future[Any],
    ) -> None:
        """Remove a timed-out request before emitting its terminal UI event."""
        with self._guard:
            current = self._pending.get(approval_id)
            if current is not None and current.future is future:
                self._pending.pop(approval_id, None)

    @staticmethod
    async def _notify_expiry(
        expiry_sender: ApprovalExpirySender | None,
        request: SubagentApprovalRequest,
        reason: str,
    ) -> None:
        if expiry_sender is None:
            return
        try:
            await asyncio.wait_for(
                expiry_sender(request, reason),
                timeout=_EXPIRY_NOTIFY_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 — UI终态通知失败不能覆盖原超时/取消语义
            logger.warning(
                "[skill_authorization] subagent.approval_expiry_notify_failed kind=%s session=%s scope=%s reason=%s",
                request.kind.value,
                request.session_id,
                request.agent_scope_id,
                reason,
                exc_info=True,
            )

    @staticmethod
    def _complete_future(
        future: asyncio.Future[Any],
        result: Any,
        error: BaseException | None,
    ) -> None:
        """只在 Future 所属事件循环完成终态，避免跨线程直接变更。"""
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)


def get_subagent_approval_registry() -> SubagentApprovalRegistry:
    return SubagentApprovalRegistry.get_instance()
