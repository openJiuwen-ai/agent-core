import asyncio

import pytest

from openjiuwen.core.graph.pregel import GraphInterrupt
from openjiuwen.core.session.interaction.interaction import WorkflowInteraction
from openjiuwen.core.session.state.workflow_state import InMemoryState


class TestGlobalStateCommitCmp:
    """commit_cmp must commit global_state together with comp_state and io_state.

    A node's atomic commit (``AtomicNode.atomic_invoke`` -> ``commit_cmp``) makes the
    component's own state visible to the following super-step. global_state used to be
    left out of that commit, so a global write stayed invisible until the full
    super-step commit and behaved differently from comp/io state.
    """

    @staticmethod
    def test_commit_cmp_commits_global_state():
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")

        node.update_global({"counter": 1})
        assert node.get_global("counter") is None

        node.commit_cmp()

        assert node.get_global("counter") == 1

    @staticmethod
    def test_commit_cmp_makes_global_state_visible_to_other_nodes():
        state = InMemoryState()
        writer = state.create_node_state("writer", "root")
        reader = state.create_node_state("reader", "root")

        writer.update_global({"counter": 1})
        assert reader.get_global("counter") is None

        writer.commit_cmp()

        assert reader.get_global("counter") == 1

    @staticmethod
    def test_commit_cmp_keeps_comp_state_commit():
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")

        node.update({"call_times": 1})
        assert node.get("call_times") is None

        node.commit_cmp()

        assert node.get("call_times") == 1

    @staticmethod
    def test_interrupt_commit_skips_global_state():
        """The commit before interacting must not publish global_state.

        ``WorkflowInteraction.wait_user_inputs`` commits comp/io right before raising
        ``GraphInterrupt``. If that commit also published global_state, the node would
        observe its own write after resuming and re-running from scratch.
        """
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")
        reader = state.create_node_state("reader", "root")

        node.update({"call_times": 1})
        node.update_global({"counter": 1})
        node.commit_cmp(include_global=False)

        assert node.get("call_times") == 1
        assert node.get_global("counter") is None
        assert reader.get_global("counter") is None

    @staticmethod
    def test_interrupt_resume_keeps_global_read_modify_write_idempotent():
        """Interrupt + resume must not double count a read-modify-write on global_state.

        A node that does ``num = get_global('num') or 0; update_global({'num': num + 10})``
        and then interacts is re-executed from the beginning after the interrupt. With
        global_state published before the interrupt the value would become 20 instead of 10.
        """
        state = InMemoryState()

        def run_node():
            node = state.create_node_state("node_a", "root")
            num = node.get_global("num") or 0
            node.update_global({"num": num + 10})
            node.commit_cmp(include_global=False)   # the interact() commit before GraphInterrupt
            return node

        run_node()          # first run: interrupts at the interaction
        run_node()          # resume: the node re-runs from scratch
        state.commit()

        node = state.create_node_state("node_a", "root")
        assert node.get_global("num") == 10


@pytest.mark.asyncio
async def test_wait_user_inputs_does_not_commit_global_state():
    """The interaction call site itself must skip global_state when it commits.

    ``WorkflowInteraction.wait_user_inputs`` is the only commit path that runs before
    ``GraphInterrupt``; it has to persist comp/io but leave global_state staged.
    """

    class _FakeSession:
        def __init__(self, state, node_id):
            self._state = state
            self._node_id = node_id

        def executable_id(self):
            return self._node_id

        def state(self):
            return self._state

        def stream_writer_manager(self):
            return None

    state = InMemoryState()
    node = state.create_node_state("node_a", "root")
    reader = state.create_node_state("reader", "root")
    node.update({"call_times": 1})
    node.update_global({"counter": 1})

    interaction = WorkflowInteraction(_FakeSession(node, "node_a"))
    with pytest.raises(GraphInterrupt):
        await interaction.wait_user_inputs("please enter any key")

    assert node.get("call_times") == 1
    assert node.get_global("counter") is None
    assert reader.get_global("counter") is None


@pytest.mark.asyncio
async def test_commit_cmp_visible_to_concurrent_reader():
    """A concurrent node sees the global write once commit_cmp runs.

    Simulates two nodes in the same super-step sharing one state: the writer commits
    global_state via the atomic commit (``commit_cmp``) and the reader then observes it
    without waiting for the full super-step commit. Before this fix the reader would
    still see ``None`` here.
    """
    state = InMemoryState()
    writer = state.create_node_state("writer", "root")
    reader = state.create_node_state("reader", "root")

    committed = asyncio.Event()

    async def write():
        writer.update_global({"counter": 42})
        writer.commit_cmp()          # node-level atomic commit
        committed.set()

    async def read():
        await committed.wait()
        return reader.get_global("counter")

    write_task = asyncio.create_task(write())
    read_task = asyncio.create_task(read())
    await asyncio.gather(write_task, read_task)

    assert read_task.result() == 42
