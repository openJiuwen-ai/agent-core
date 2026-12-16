"""Source navigation must not become generated Context navigation."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path, PurePosixPath

import pytest

from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.context_pipeline import ContextPipelineService
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem


def normalize(markdown: str) -> str:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    return module.normalize_source_links(markdown)


@pytest.mark.parametrize("prose", ["word " * 2000, "word " * 1000 + "` unmatched "])
def test_long_prose_rewrite_preserves_literal_code(prose: str) -> None:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    markdown = prose + "\n\n`word` and ``word ` sample`` word\n\n```md\nword\n```\n\n    word\n"
    expected = prose.replace("word", "changed") + (
        "\n\n`word` and ``word ` sample`` changed\n\n```md\nword\n```\n\n    word\n"
    )
    # An unclosed tick can pair with a later code span; test it separately from
    # the literal blocks so this expectation follows Markdown's existing rules.
    if "`" in prose:
        markdown = prose
        expected = prose.replace("word", "changed")
    assert module.rewrite_markdown_prose(markdown, lambda text: text.replace("word", "changed")) == expected


@pytest.mark.parametrize(
    "target",
    [
        "../README.md",
        "a.md",
        "../../a.md#part",
        "#part",
        "/tmp/a.md",
        "C:\\notes\\a.md",
        "file:///tmp/a.md",
        "//server/a.md",
        "javascript:alert(1)",
    ],
)
def test_source_navigation_becomes_literal_text(target: str) -> None:
    result = normalize(f"See [guide]({target}).")
    assert "[guide](" not in result
    assert "guide（原文链接：" in result
    assert normalize(result) == result


@pytest.mark.parametrize(
    "markdown",
    [
        '[guide](https://example.test/a.md "title")',
        '[guide](https://example.test/a.md "pcs-source-link: just an example")',
        "![image](https://example.test/a.png)",
        "`[example](../a.md)`",
        "``[example](../a.md) ` x``",
        "`<!-- example --> [x](pcs-source-link:PLACEHOLDER)`",
        "```md\n[example](../a.md)\n```\n",
        "~~~\n[example](../a.md)\n~~~\n",
        "    [example](../a.md)\n",
        r"\[example](../a.md)",
        '<a href="https://example.org/guide.md" title="`code`">x</a>',
        "<span title='[x](pcs-source-link:" + "a" * 32 + ")'>x</span>",
        "<span title='href=\"pcs-source-link:abc\"'>x</span>",
        '<span data-href="pcs-source-link:abc">x</span>',
        "文档示例：href=pcs-source-link:PLACEHOLDER",
        "<!-- <a href=pcs-source-link:PLACEHOLDER>x</a> -->",
        "<!-- draft pcs-source-link:" + "a" * 32 + " -->",
    ],
)
def test_web_links_and_code_are_preserved(markdown: str) -> None:
    assert normalize(markdown) == markdown


@pytest.mark.parametrize(
    "markdown",
    [
        '[guide](<../space name.md> "title")',
        "![diagram](../image.png)",
        "[**nested [label]**](../a_(b).md)",
        "[guide][ref]\n\n[ref]: ../README.md\n",
        '[see][guide]\n\n[guide]: ../guide.md "Use `x`"\n',
        "[guide][]\n\n[guide]: ../README.md\n",
        "[guide]\n\n[guide]: ../README.md\n",
        '<a href="../README.md">guide</a>',
        '<img src="../image.png" alt="diagram">',
        '<a title="`code`" href="../README.md">guide</a>',
    ],
)
def test_other_source_link_forms_are_not_active(markdown: str) -> None:
    result = normalize(markdown)
    assert result != markdown
    assert normalize(result) == result
    assert "原文链接" in result


@pytest.mark.parametrize(
    "markdown",
    [
        "[guide](<../a)b.md>)",
        '[guide](../a.md "title (draft)")',
        "[guide][ref]\n\n[ref]:\n  ../README.md\n",
        "[![local image](../a.png)](https://example.test)",
        "<file:///tmp/a.md>",
    ],
)
def test_nested_and_multiline_destinations_are_literal(markdown: str) -> None:
    result = normalize(markdown)
    assert "原文链接" in result
    assert "![local image](../a.png)" not in result
    assert normalize(result) == result


def test_context_navigation_validation_is_not_relaxed(tmp_path: Path) -> None:
    with pytest.raises(Exception, match="candidate Markdown reference target is missing"):
        context_pipeline._classify_reference_target(
            "missing.md",
            page_relative=PurePosixPath("page.md"),
            context_root=tmp_path,
            final_context_root=tmp_path,
            source_root=tmp_path.parent / "source-meta",
            error=context_pipeline._pipeline_error,
        )


@pytest.mark.parametrize("markdown", ["- item\n\n    [bad](missing.md)\n", "Paragraph\n    [bad](missing.md)\n"])
def test_indented_prose_is_not_mistaken_for_code(markdown: str) -> None:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    assert "[bad](missing.md)" in module.markdown_reference_text(markdown)
    assert "[bad](missing.md)" not in normalize(markdown)


def test_code_masked_markdown_keeps_offsets_and_escaped_ticks() -> None:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    markdown = "😀前言\r\n`word`\r\n\r\n~~~\r\nword\r\n~~~\r\n尾"
    masked = module.code_masked_markdown(markdown)
    assert masked == "😀前言\r\n      \r\n\r\n   \r\n    \r\n   \r\n尾"
    assert len(masked) == len(markdown)
    assert module.code_masked_markdown("keep \\`code` literal") == "keep \\`code` literal"
    assert module.code_masked_markdown("`code`") == "      "


def test_markdown_reference_text_excludes_code_and_html_comments() -> None:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    markdown = (
        "prose `[[ref:1]]`\n\n"
        "<!-- draft [notes](missing.md) [[ref:2]] -->\n\n"
        "```\n[x](y.md)\n```\n\n"
        "real [y](two.md) [[ref:3]]\n"
    )
    view = module.markdown_reference_text(markdown)
    assert len(view) == len(markdown)
    assert "[[ref:1]]" not in view
    assert "[[ref:2]]" not in view
    assert "[notes](missing.md)" not in view
    assert "[x](y.md)" not in view
    assert "[y](two.md) [[ref:3]]" in view


def test_rewrite_reference_prose_retains_code_and_html_comments() -> None:
    module = importlib.import_module("openjiuwen.harness.personal_context.source_markdown")
    markdown = "a `[[ref:1]]`\n<!-- [[ref:2]] -->\n```\n[[ref:3]]\n```\nreal [[ref:4]]\n"
    result = module.rewrite_reference_prose(markdown, lambda prose: prose.replace("[[ref:", "[[REF:"))
    assert result == "a `[[ref:1]]`\n<!-- [[ref:2]] -->\n```\n[[ref:3]]\n```\nreal [[REF:4]]\n"
    captured: list[str] = []

    def render(label: str, target: str) -> str:
        captured.append(target)
        return label

    for source in (
        "[read `code`](../guide.md)",
        '[read](../guide.md "try `code`")',
        '<a href="../guide.md" title="`code`">x</a>',
        '<a title="`code`" href="../guide.md">x</a>',
    ):
        module.normalize_source_links(source, render_link=render)
    assert captured == ["../guide.md"] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rules", "balanced", "agent"])
async def test_all_profiles_normalize_before_creating_documents_and_blocks(tmp_path: Path, profile: str) -> None:
    config = PersonalContextConfig.from_dict(
        {
            "strategy_profile": profile,
            "collection_enabled": True,
            "agent_use_enabled": False,
            "model_client": {"client_provider": "OpenAI", "api_key": "test", "api_base": "https://example.test"}
            if profile != "rules"
            else None,
            "model_request": {"model": "test"} if profile != "rules" else None,
            "fetch_services": [],
        }
    )
    pipeline = ContextPipelineService(home=tmp_path, config=config, input_queue=asyncio.Queue())
    original = "# Guide\n\nSee [other](../other.md).\n"
    item = RawChangeItem(
        logical_id="guide",
        revision_id="r1",
        operation="upsert",
        title="Guide",
        content=original,
        original_ref="C:/docs/zh/guide.md",
        metadata={},
    )
    result = await pipeline._process_deterministic(FetchBatch(batch_id="batch", items=[item]))
    assert "[other](../other.md)" not in result["documents"][0]["markdown"]
    assert "原文链接" in result["documents"][0]["markdown"]
    assert all("[other](../other.md)" not in block["text"] for block in result["blocks"])
    assert item.content == original
