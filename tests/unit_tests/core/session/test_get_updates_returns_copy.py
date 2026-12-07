from openjiuwen.core.session.state.workflow_state import InMemoryState


class TestGetUpdatesReturnsCopy:
    """``get_updates()`` must not expose the internal staged-write dict."""

    @staticmethod
    def test_get_updates_returns_copy():
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")
        node.update_global({"counter": 1})

        updates = node._global_state.get_updates()
        updates.pop("node_a")

        assert "node_a" in node._global_state.get_updates()
        state.commit()
        assert node.get_global("counter") == 1

    @staticmethod
    def test_get_updates_copies_nested_values():
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")
        node.update_global({"traces": [{"step": 1}]})

        updates = node._global_state.get_updates()
        updates["node_a"][0]["traces"].append({"step": 2})

        state.commit()
        assert node.get_global("traces") == [{"step": 1}]

    @staticmethod
    def test_dump_state_updates_are_isolated():
        state = InMemoryState()
        node = state.create_node_state("node_a", "root")
        node.update_global({"counter": 1})

        dump = node.dump()
        dump["global_state_updates"]["node_a"] = "CORRUPTED"

        state.commit()
        assert node.get_global("counter") == 1

    @staticmethod
    def test_set_updates_roundtrip_still_works():
        source = InMemoryState()
        source_node = source.create_node_state("node_a", "root")
        source_node.update_global({"counter": 1})
        snapshot = source.dump()

        target = InMemoryState()
        target_node = target.create_node_state("node_a", "root")
        target_node._global_state.set_updates(snapshot["global_state_updates"])
        target.commit()

        assert target_node.get_global("counter") == 1
