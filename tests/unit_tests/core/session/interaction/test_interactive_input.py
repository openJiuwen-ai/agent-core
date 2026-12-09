import pytest

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.graph.pregel import GraphInterrupt
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.interaction.interaction import InteractionOutput, WorkflowInteraction


class _FakeState:
    def get(self, key):
        return None

    def get_workflow_state(self, key):
        return None

    def update(self, key, value):
        return None

    def update_and_commit_workflow_state(self, values):
        return None

    def commit_cmp(self):
        return None


class _FakeWriter:
    def __init__(self):
        self.written = []

    async def write(self, schema):
        self.written.append(schema)


class _FakeWriterManager:
    def __init__(self):
        self.writer = _FakeWriter()

    def get_output_writer(self):
        return self.writer


class _FakeSession:
    def __init__(self, stream_writer_manager=None):
        self._stream_writer_manager = stream_writer_manager

    def executable_id(self):
        return "node-1"

    def state(self):
        return _FakeState()

    def stream_writer_manager(self):
        return self._stream_writer_manager


class TestInteractiveInput:
    def test_invalid_raw_inputs(self):
        with pytest.raises(BaseError) as cm:
            InteractiveInput(None)
        assert cm.value.code == StatusCode.INTERACTION_INPUT_INVALID.code

    def test_invalid_update(self):
        with pytest.raises(BaseError) as cm:
            interactive_input = InteractiveInput()
            interactive_input.update("id", None)
        assert cm.value.code == StatusCode.INTERACTION_INPUT_INVALID.code


class TestWorkflowInteractionUserLatestInput:
    @staticmethod
    def _assert_interrupt_payload(interrupt):
        """Consumers (workflow_controller/llm_controller/handler) extract
        payload.id / payload.value, so the interrupt must carry an
        InteractionOutput, not a bare tuple."""
        output = interrupt.value[0].value
        assert output.type == INTERACTION
        assert isinstance(output.payload, InteractionOutput)
        assert output.payload.id == "node-1"
        return output

    @pytest.mark.asyncio
    async def test_without_stream_writer_manager_raises_graph_interrupt(self):
        interaction = WorkflowInteraction(_FakeSession(stream_writer_manager=None))
        with pytest.raises(GraphInterrupt) as cm:
            await interaction.user_latest_input("value")
        output = self._assert_interrupt_payload(cm.value)
        assert output.payload.value is None

    @pytest.mark.asyncio
    async def test_with_stream_writer_manager_writes_interaction_payload_and_raises(self):
        manager = _FakeWriterManager()
        interaction = WorkflowInteraction(_FakeSession(stream_writer_manager=manager))
        with pytest.raises(GraphInterrupt) as cm:
            await interaction.user_latest_input("value")
        # the interaction value is streamed out with the node id attached
        assert len(manager.writer.written) == 1
        written = manager.writer.written[0]
        assert written.type == INTERACTION
        assert isinstance(written.payload, InteractionOutput)
        assert written.payload.id == "node-1"
        assert written.payload.value == "value"
        # and the interrupt carries the same InteractionOutput shape (value=None)
        output = self._assert_interrupt_payload(cm.value)
        assert output.payload.value is None
