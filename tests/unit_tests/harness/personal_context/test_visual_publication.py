"""Visual sources retain useful text even when the organizing agent repeats images."""

import asyncio

import pytest

from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import context_levels
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem


@pytest.mark.asyncio
@pytest.mark.parametrize("unchanged_source", [False, True])
async def test_visual_publication_removes_regenerated_embeds_and_keeps_facts(
    tmp_path, monkeypatch, unchanged_source,
):
    image_embed = "![chart](https://example.test/chart.png)"
    config = PersonalContextConfig.from_dict({
        "collection_enabled": True,
        "agent_use_enabled": False,
        "strategy_profile": "agent",
        "model_client": {"client_provider": "OpenAI", "api_key": "test", "api_base": "https://example.test"},
        "model_request": {"model": "test"},
        "fetch_services": [],
    })
    source = "Original text.\n\n![chart](https://example.test/chart.png)"
    visual_text = "The chart reports production of 42 units."
    if unchanged_source:
        # An Office source at the text limit can have no room for image markers
        # or extracted facts. Its processed text still needs the publication guard.
        source = visual_text
    batch = FetchBatch(batch_id="batch-1", items=[RawChangeItem(
        logical_id="notes/one", revision_id="rev-1", operation="upsert", title="One",
        content=source, visual_text=visual_text,
        original_ref="https://example.test/article",
    )])
    code = "`![example](image.png)`\n\n```markdown\n![example](image.png)\n```"

    async def filesystem_result(*, sandbox_path, **kwargs):
        context = sandbox_path / "context"
        topic = context / "topics"
        topic.mkdir(parents=True, exist_ok=True)
        (context / "description.md").write_text("# Context\n\n- [Topics](topics/description.md)\n", encoding="utf-8")
        (topic / "description.md").write_text("# Topics\n\n- [Summary](summary.md)\n", encoding="utf-8")
        (topic / "summary.md").write_text(
            "# Summary\n\nThe chart reports production of 42 units. [[ref:0]]\n\n"
            + image_embed + "\n\n" + code + "\n", encoding="utf-8",
        )
        return "done"

    monkeypatch.setattr(pipeline, "run_personal_context_agent", filesystem_result)
    queue = asyncio.Queue(maxsize=4)
    service = pipeline.ContextPipelineService(home=tmp_path, config=config, input_queue=queue)
    await service.start()
    try:
        for tag, payload in (("batch", batch), ("finish", None)):
            completion = asyncio.get_running_loop().create_future()
            await queue.put((tag, "local", "run-1", payload, completion))
            await completion
        page = tmp_path / "workspace" / "context" / "topics" / "summary.md"
        text = page.read_text(encoding="utf-8")
        assert "production of 42 units" in text
        assert image_embed not in text
        assert "data:image/" not in text
        assert code in text
        assert context_levels.read_levels(tmp_path)["topics/summary.md"] == "agent"
        if not unchanged_source:
            levels = context_levels.read_levels(tmp_path)
            levels["topics/summary.md"] = "rules"
            context_levels.write_levels(tmp_path, levels)
            revision = batch.model_copy(update={"items": (
                batch.items[0].model_copy(update={"revision_id": "rev-2"}),
            )})
            for tag, payload in (("batch", revision), ("finish", None)):
                completion = asyncio.get_running_loop().create_future()
                await queue.put((tag, "local", "run-2", payload, completion))
                await completion
            assert page.read_text(encoding="utf-8") == text
            assert context_levels.read_levels(tmp_path)["topics/summary.md"] == "rules"
    finally:
        await service.stop(timeout_seconds=1)


def test_visual_cleanup_leaves_untouched_pages_and_code_examples_unchanged(tmp_path):
    untouched = tmp_path / "old.md"
    original = "# Old\n\n![existing](https://example.test/old.png)\n"
    untouched.write_text(original, encoding="utf-8")
    updated = tmp_path / "new.md"
    code = "# Syntax\n\n`![sample](image.png)`\n\n```html\n<img src='image.png'>\n```\n"
    updated.write_text(code, encoding="utf-8")
    pipeline._remove_generated_image_embeds(tmp_path, {"new.md"})
    assert untouched.read_text(encoding="utf-8") == original
    assert updated.read_text(encoding="utf-8") == code
    for image_embed in (
        "![chart](https://example.test/chart.png)",
        "![chart][chart]\n\n[chart]: https://example.test/chart.png",
        '<img src="https://example.test/chart.png" alt="chart">',
        '<picture><source srcset="https://example.test/chart.png"><img src="chart.png"></picture>',
        '<svg><text>42</text></svg>',
        "![chart](data:image/png;base64,aGVsbG8=)",
    ):
        updated.write_text(code + "\n" + image_embed + "\n", encoding="utf-8")
        assert pipeline._remove_generated_image_embeds(tmp_path, {"new.md"}) == {"new.md"}
        assert updated.read_text(encoding="utf-8") == code
        assert untouched.read_text(encoding="utf-8") == original
