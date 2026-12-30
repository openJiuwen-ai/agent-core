# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Hashable,
    Self,
    Sequence,
    Tuple,
    Union,
)

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import graph_logger, LogEventType
from openjiuwen.core.graph.base import (
    ExecutableGraph,
    Graph,
    Router,
)
from openjiuwen.core.graph.executable import (
    Executable,
    Input,
    Output,
)
from openjiuwen.core.graph.pregel import (
    END,
    IS_MAIN,
    MAX_RECURSIVE_LIMIT,
    Pregel,
    PregelBuilder,
    PregelConfig,
    START,
)
from openjiuwen.core.graph.pregel.constants import NS, RECURSION_LIMIT, SESSION_ID
from openjiuwen.core.graph.pregel.constants import SESSION_ID
from openjiuwen.core.graph.store import GraphStore
from openjiuwen.core.graph.vertex import Vertex
from openjiuwen.core.session import (
    BaseSession,
    Checkpointer,
    InteractiveInput,
)
from openjiuwen.core.session.workflow import Session


@dataclass(slots=True)
class Branch:
    condition: Callable[..., Hashable | Sequence[Hashable]]


class PregelGraph(Graph):

    def __init__(self):
        self.pregel: Pregel | None = None
        self.edges: list[Tuple[str | list[str], str]] = []
        self.waits: set[str] = set()
        self.nodes: dict[str, Vertex] = {}
        self.branches: defaultdict[str, dict[str, Branch]] = defaultdict(dict)
        self.branch_targets: dict[str, set[str]] = {}
        self.checkpointer = None
        self._session = None

    def start_node(self, node_id: str) -> Self:
        self._validate_node_id(node_id)
        self.add_edge([START], node_id)
        return self

    def _validate_node_id(self, node_id):
        if not node_id:
            raise build_error(StatusCode.PREGEL_GRAPH_NODE_ID_INVALID, node_id=node_id, reason="is None or empty")

    def end_node(self, node_id: str) -> Self:
        self._validate_node_id(node_id)
        vertex = self.nodes.get(node_id)
        if vertex:
            vertex.is_end_node = True
        self.add_edge([node_id], END)
        return self

    def add_node(self, node_id: str, node: Executable, *, wait_for_all: bool = False) -> Self:
        self._validate_node_id(node_id)
        if node is None:
            raise build_error(StatusCode.PREGEL_GRAPH_NODE_INVALID, node_id=node_id, reason="node is None")

        if node_id in self.nodes:
            raise build_error(StatusCode.PREGEL_GRAPH_NODE_ID_INVALID, node_id=node_id,
                              reason="already exist, can not add again")
        vertex_node = Vertex(node_id, node)
        self.nodes[node_id] = vertex_node
        if wait_for_all:
            self.waits.add(node_id)
        return self

    def get_nodes(self) -> dict[str, Vertex]:
        return {key: vertex for key, vertex in self.nodes.items()}

    def add_edge(self, source_node_id: Union[str, list[str]], target_node_id: str) -> Self:
        if not source_node_id:
            raise build_error(StatusCode.PREGEL_GRAPH_EDGE_INVALID, source_id=source_node_id,
                              target_node_id=target_node_id,
                              reason="source_node_id is None or empty")
        if isinstance(source_node_id, list):
            for item in source_node_id:
                if not item:
                    raise build_error(StatusCode.PREGEL_GRAPH_EDGE_INVALID, source_id=source_node_id,
                                      target_node_id=target_node_id,
                                      reason="source_node_id list has None or empty")

        if not target_node_id:
            raise build_error(StatusCode.PREGEL_GRAPH_EDGE_INVALID, source_id=source_node_id,
                              target_node_id=target_node_id,
                              reason="target_node_id is None or empty")
        self.edges.append((source_node_id, target_node_id))
        return self

    def add_conditional_edges(self, source_node_id: str, router: Router) -> Self:
        if not source_node_id:
            raise build_error(StatusCode.PREGEL_GRAPH_CONDITION_EDGE_INVALID, source_id=source_node_id,
                              reason="source_node_is is None or empty")
        if router is None:
            raise build_error(StatusCode.PREGEL_GRAPH_CONDITION_EDGE_INVALID, source_id=source_node_id,
                              reason="router is None")

        name = _get_callable_name(router)
        self.branches[source_node_id][name] = Branch(router)
        return self

    def register_branch_targets(self, branch_node_id: str, targets: set[str]) -> Self:
        """Register the set of possible targets for a branch node.

        At compile time, wait_for_all nodes query this mapping to determine
        whether their predecessors belong to the same branch (mutually exclusive),
        and merge them into OR-groups accordingly.
        """
        if branch_node_id and targets and len(targets) > 1:
            self.branch_targets[branch_node_id] = targets
        return self

    def _forward_reachable(self, start_node: str) -> set[str]:
        """BFS forward search: all nodes reachable from start_node along self.edges."""
        visited = set()
        queue = [start_node]
        while queue:
            node = queue.pop(0)
            if node in visited:
                continue
            visited.add(node)
            for (src, tgt) in self.edges:
                if src == node and isinstance(tgt, str) and tgt not in visited:
                    queue.append(tgt)
        return visited

    def _build_branch_parent(self) -> dict[str, str]:
        """Map nested branch nodes to their parent branch node.

        When a branch exit target is itself a branch node, terminals reachable
        under the inner branch belong to the outer branch path that enters it.
        """
        parent: dict[str, str] = {}
        nested_branch_nodes = set(self.branch_targets) | set(self.branches)
        for branch_node_id, targets in self.branch_targets.items():
            for target in targets:
                if target in nested_branch_nodes:
                    parent[target] = branch_node_id
        return parent

    @staticmethod
    def _branch_root(branch_node_id: str, branch_parent: dict[str, str]) -> str:
        root = branch_node_id
        while root in branch_parent:
            root = branch_parent[root]
        return root

    def _resolve_barrier_groups(
        self, target_id: str, source_list: list[set[str]]
    ) -> list[set[str]]:
        """Resolve mutually exclusive predecessors into CNF OR-groups.

        Uses a consumer perspective: for each branch target, perform BFS to find
        forward-reachable nodes, then determine which predecessors are exclusive
        to a single branch (OR-group candidates) vs shared/standalone.

        Nested branch nodes are hoisted to their root branch ancestor so that
        terminals from inner OR-groups merge with sibling exits of the outer
        branch instead of being AND-ed across hierarchy levels.
        """
        if not self.branch_targets or not source_list:
            return source_list

        # Step 1: collect all direct predecessors
        all_predecessors = set()
        for g in source_list:
            all_predecessors |= g

        # Step 2: BFS forward search from each branch target
        reachable: dict[tuple[str, str], set[str]] = {}
        for branch_id, targets in self.branch_targets.items():
            for target in targets:
                reachable[(branch_id, target)] = self._forward_reachable(target)

        # Step 3: build ownership info for each predecessor
        pred_info: dict[str, set[tuple[str, str]]] = {}
        for p in all_predecessors:
            pred_info[p] = set()
            for (bid, tgt), nodes in reachable.items():
                if p in nodes:
                    pred_info[p].add((bid, tgt))

        # Step 4: group predecessors by branch_id
        branch_groups: dict[str, set[str]] = defaultdict(set)
        standalone: list[set[str]] = []

        for p in all_predecessors:
            branches = pred_info[p]
            if len(branches) == 1:
                bid = next(iter(branches))[0]
                branch_groups[bid].add(p)
            else:
                standalone.append({p})

        # Step 5: hoist nested branch groups to root branch ancestors
        branch_parent = self._build_branch_parent()
        root_merged: dict[str, set[str]] = defaultdict(set)
        for bid, preds in branch_groups.items():
            root_merged[self._branch_root(bid, branch_parent)] |= preds

        result: list[set[str]] = [group for group in root_merged.values() if group]
        for s in standalone:
            result.append(s)

        return result if result else source_list

    def compile(self, session: BaseSession, **kwargs) -> ExecutableGraph:
        for node_id, node in self.nodes.items():
            node.init(session, **kwargs)

        def after_step(loop):
            if self._session:
                self._session.state().commit()
            graph_logger.debug(
                f"Finished to run graph super-step [{loop.step}]",
                event_type=LogEventType.GRAPH_SUPER_STEP_END,
                graph_id=loop.config['ns'],
                session_id=loop.config.get(SESSION_ID),
                metadata={
                    "ns": loop.config['ns'],
                    "step": loop.step,
                    "active_nodes": list(loop.active_nodes)
                }
            )

        if self.pregel is None:
            self.checkpointer = session.checkpointer()
            store = GraphStore(self.checkpointer.graph_store())
            self.pregel = self._compile(graph_store=store, step_callback=after_step)
            self._session = session
        else:
            self._session = session
        return CompiledGraph(self.pregel, self.checkpointer)

    def _compile(self, graph_store=None, step_callback=None) -> Pregel:
        edges: list[Tuple[str | list[str], str]] = []
        sources: dict[str, list[set[str]]] = {}
        builder = PregelBuilder()
        for node_id, action in self.nodes.items():
            builder.add_node(node_id, action)

        # Step 1: collect sources as single-element groups
        for (source_node_id, target_node_id) in self.edges:
            if target_node_id in self.waits:
                if target_node_id not in sources:
                    sources[target_node_id] = []
                if isinstance(source_node_id, str):
                    sources[target_node_id].append({source_node_id})
                elif isinstance(source_node_id, list):
                    for s in source_node_id:
                        sources[target_node_id].append({s})
            else:
                edges.append((source_node_id, target_node_id))

        # Step 2: resolve mutually exclusive predecessors into CNF OR-groups
        for target_node_id in sources:
            sources[target_node_id] = self._resolve_barrier_groups(
                target_node_id, sources[target_node_id]
            )

        # Step 3: pass to builder
        for (target_node_id, groups) in sources.items():
            start = [next(iter(g)) if len(g) == 1 else g for g in groups]
            builder.add_edge(start, target_node_id)
        for (source_node_id, target_node_id) in edges:
            builder.add_edge(source_node_id, target_node_id)

        for start, branches in self.branches.items():
            for name, branch in branches.items():
                builder.add_branch(start, branch.condition)
        return builder.build(graph_store, after_step_callback=step_callback)

    async def reset(self):
        for node in self.nodes.values():
            await node.reset()


def resolve_is_main(config: Any = None) -> bool:
    """Return whether this graph owns the workflow checkpoint.

    A caller that passes a config keeps the subgraph reading unless it sets
    is_main explicitly, so existing nested executions do not start checkpointing.
    """
    if config is None:
        return True
    return bool(config.get(IS_MAIN, False))


def normalize_config(config: Any, session_id: str, workflow_id: str) -> PregelConfig:
    """Fill the keys Pregel needs; the caller only supplies what it wants to override."""
    resolved = dict(config) if config is not None else {}
    resolved.setdefault(SESSION_ID, session_id)
    resolved.setdefault(NS, workflow_id)
    if not resolved.get(RECURSION_LIMIT):
        resolved[RECURSION_LIMIT] = MAX_RECURSIVE_LIMIT
    return resolved


class CompiledGraph(ExecutableGraph):
    def __init__(self, pregel: Pregel, checkpointer: Checkpointer):
        self._pregel = pregel
        self._checkpointer = checkpointer

    async def _invoke(self, inputs: Input, session: BaseSession, config: Any = None) -> Output:
        session_id = session.session_id()
        workflow_id = session.workflow_id()

        is_main = resolve_is_main(config)
        config = normalize_config(config, session_id, workflow_id)

        try:
            if is_main:
                await self._checkpointer.pre_workflow_execute(session, inputs)
            if not isinstance(inputs, InteractiveInput):
                session.state().commit_user_inputs(inputs)

            result = None
            exception = None

            try:
                result = await self._pregel.run(config=config)
            except asyncio.CancelledError:
                graph_logger.debug(
                    "Pregel execution cancelled",
                    event_type=LogEventType.GRAPH_END,
                    metadata={"session_id": session_id, "workflow_id": workflow_id, "cancelled": True}
                )
                raise
            except Exception as e:
                exception = e

            if is_main:
                await self._checkpointer.post_workflow_execute(session, result, exception)
            elif exception is not None:
                raise exception
        except asyncio.CancelledError:
            if is_main:
                # 取消不等于正常完成:传 ({}, None) 会被 checkpointer 误判为
                # 正常完成而清除恢复现场,毁掉 HITL 场景的既有快照。
                # 按图侧快照分流(2026-10-26 检视评审):
                # - 图侧已有可续跑快照(HITL 暂停后取消/恢复运行中再取消):
                #   传非 None 异常走保存分支,现场留存,resume 可继续;代价是
                #   取消后不续跑的会话快照存留(checkpointer 无 TTL/GC,依赖
                #   release/reset 或续跑清理;TTL/GC 已入下游 backlog:
                #   时间戳 sidecar 键 + 消费侧 scan-claim 顺带清扫)。
                # - 图侧无快照(调用方在首次执行中取消整张图):不触发 io 侧
                #   落盘,保留可重跑语义。节点自身取消时 Pregel 会尝试保存续跑快照。
                #   此前无条件走保存分支会写 io 侧快照形成孤儿状态,同一
                #   session 既不能 InteractiveInput resume(图侧校验拒绝)
                #   也不能普通输入重跑(workflow state exists 拒绝),只能
                #   release() 清理。
                try:
                    graph_state = await self._checkpointer.graph_store().get(session_id, workflow_id)
                except Exception as inspect_error:
                    # 查询失败按不可续跑处理:不落盘也不清除,快照维持现状。
                    graph_state = None
                    graph_logger.warning(
                        "Failed to inspect graph checkpoint on workflow cancellation",
                        event_type=LogEventType.GRAPH_END,
                        exception=inspect_error,
                        metadata={"session_id": session_id, "workflow_id": workflow_id},
                    )
                if graph_state is not None and graph_state.is_resumable():
                    try:
                        await self._checkpointer.post_workflow_execute(
                            session, {}, asyncio.CancelledError("workflow execution cancelled")
                        )
                    except asyncio.CancelledError:
                        # checkpointer 的保存分支会 re-raise 传入的异常,
                        # 吞掉以保留下方原始取消链的传播。
                        pass
                    except Exception as save_error:
                        # 保存分支的其他失败(如后端错误)同样不能顶替原始取消链。
                        graph_logger.error(
                            "Failed to preserve checkpoint on workflow cancellation",
                            event_type=LogEventType.GRAPH_END,
                            exception=save_error,
                            metadata={"session_id": session_id, "workflow_id": workflow_id},
                        )
            raise

    async def stream(self, inputs: Input, session: Session) -> AsyncIterator[Output]:
        pass

    async def interrupt(self, message: dict):
        return


def _get_callable_name(func) -> str:
    if hasattr(func, '__name__'):
        return func.__name__
    elif hasattr(func, '__class__'):
        return func.__class__.__name__
    else:
        return repr(func)
