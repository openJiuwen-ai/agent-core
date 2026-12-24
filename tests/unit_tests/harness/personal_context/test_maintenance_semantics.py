from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest

from openjiuwen.harness.personal_context import context_levels
from openjiuwen.harness.personal_context import context_pipeline as fs
from openjiuwen.harness.personal_context import knowledge_maintenance as km
from openjiuwen.harness.personal_context._collection_audit import inspection_tools
from openjiuwen.harness.personal_context._maintenance_semantics import (
    audit_checks,
    build_review_groups,
    complete_reads,
    link_attribution_changed,
    parse_review_response,
    raw_semantic_changed,
    semantic_changed,
    visible_blocks,
)
from openjiuwen.harness.personal_context.agent_support import _agent_error
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata
from tests.unit_tests.harness.personal_context.test_knowledge_maintenance import _config, _library, _pipeline

_PATH = "研发/资料0.md"
_FACT = "仅管理员可批量导入。"
_FACETS = {"facts_preserved": True, "conditions_preserved": True, "sources_preserved": True,
           "no_new_contradictions": True}


def _reply(group, quote, path=_PATH, passed=True, **kwargs):
    return {"id": group["id"], "passed": passed, "reason": "逐组核对完整事实、权限及来源",
            **_FACETS, "path": path, "quote": quote, **kwargs}


@pytest.mark.parametrize("response", [
    '{"checks":[]}', '```json\n{"checks":[]}\n```',
    '```\n{"checks":[]}\n```',
])
def test_semantic_review_single_json_envelope(response):
    assert parse_review_response(response) == {"checks": []}


@pytest.mark.parametrize("response", [
    'Review says reject.\n```json\n{"checks":[]}\n```',
    '```json\n{"checks":[]}\n```\nReject.',
    '```json\n{"checks":[]}\n```\n```json\n{"checks":[]}\n```',
    '{"checks":[]} {"checks":[]}',
    '{"checks":[],"checks":[]}',
    '{"checks":[{"passed":false,"passed":true}]}',
    '{"checks":[NaN]}',
    '{"checks":[],"alternative":{}}',
    '[]',
])
def test_semantic_review_rejects_ambiguous_or_non_json_envelope(response):
    with pytest.raises(ValueError):
        parse_review_response(response)


@pytest.mark.parametrize(
    "before,after,requires_review",
    [
        ("# 标题\n\nA。\n\nA。\n\nB。", "# 标题\n\nA。\n\nB。", False),
        ("A。\n\nB。", "B。\n\nA。", True),
        ("A。", "A。\n\nA。", True),
        ("A。\n\n" + _FACT, "A。\n\n<!--" + _FACT + "-->", True),
        ("A。\n\n" + _FACT, "A。\n\n普通成员也可以批量导入。\n\n" + _FACT, True),
        ("[来源](../source-meta/a.md)", "[来源](../../source-meta/a.md)", False),
        ("| A | B |\n|---|---|\n| x | 12 |", "| A | B |\n|---|---|\n| x | 13 |", True),
        ("~~~py\n  print(1)\n~~~", "~~~py\n  print(2)\n~~~", True),
    ],
)
def test_meaningful_block_delta(before, after, requires_review):
    assert semantic_changed(visible_blocks(before), visible_blocks(after)) == requires_review


@pytest.mark.parametrize(
    "variant", ["title", "duplicate", "lost", "contradiction", "comment", "fenced_equivalent", "ambiguous"],
)
@pytest.mark.asyncio
async def test_native_semantic_maintenance_guards(tmp_path, monkeypatch, variant):
    root = _library(tmp_path)
    unrelated = None
    if variant == "fenced_equivalent":
        unrelated = upsert_source_metadata(
            tmp_path / "workspace/source-meta", RawChangeItem(
                logical_id="unused-metadata", revision_id="v1", operation="upsert", title="Unrelated metadata",
                content="Unrelated source", original_ref="file:///unrelated.md", metadata={},
            ), provider="local_files", service_id="sample", observed_at="2026-01-01T00:00:00Z")
    page = root / _PATH
    content = page.read_text(encoding="utf-8")
    if variant == "duplicate":
        content = content.replace(_FACT, f"{_FACT}\n\n{_FACT}")
        page.write_text(content, encoding="utf-8")
    replacement = {
        "fenced_equivalent": "批量导入的权限仅授予管理员。",
        "ambiguous": "批量导入的权限仅授予管理员。",
        "title": _FACT,
        "duplicate": _FACT,
        "lost": "支持批量导入。",
        "contradiction": _FACT + "\n\n普通成员也能批量导入。",
        "comment": "支持批量导入。\n\n<!-- " + _FACT + " -->",
    }[variant]
    draft = (content.replace(f"{_FACT}\n\n{_FACT}", _FACT) if variant == "duplicate"
             else content.replace(_FACT, replacement))
    if variant == "title":
        draft = content.replace("# 资料0", "# 批量导入说明")
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    selected = [doc for doc in directory["documents"] if doc["path"] == _PATH]
    assert len(selected) == 1
    before = page.read_bytes()
    review_calls = []

    @asynccontextmanager
    async def reviewer(**kwargs):
        async def review(query):
            payload = json.loads(query.rsplit("\n", 1)[1])
            group, = payload["concerns"]
            review_calls.append(group)
            assert _FACT in group["original_markdown"]
            assert group["requires_complete_read"] is False
            assert group["final_paths"] == [_PATH]
            assert group["final_markdown"][_PATH] == draft
            metadata = payload["source_metadata"]
            path, = group["source_metadata_paths"]
            assert path in metadata and path != f"materialized-source/{unrelated}.md"
            assert set(metadata) == {path} and metadata[path]["tree"] == "candidate"
            assert not metadata[path]["requires_read"]
            assert metadata[path]["markdown"] == fs._extended_path(kwargs["sandbox"] / path).read_text("utf-8")
            assert "NOT candidate/context/source-meta" in query
            assert "relative to context; do NOT prepend context/" in query
            if variant == "fenced_equivalent":
                return "```json\n" + json.dumps({"checks": [_reply(group, replacement)]}) + "\n```"
            if variant == "ambiguous":
                return "Reject the permission change.\n```json\n" + json.dumps({
                    "checks": [_reply(group, replacement)]}) + "\n```"
            if variant == "lost":
                return json.dumps({"checks": [_reply(group, replacement, passed=False, conditions_preserved=False)]})
            if variant == "contradiction":
                return json.dumps({"checks": [_reply(group, _FACT, passed=False, no_new_contradictions=False)]})
            if variant == "comment":
                return json.dumps({"checks": [_reply(group, _FACT)]})
            return json.dumps({"checks": [_reply(group, replacement)]})
        yield review

    async def writer(**kwargs):
        target = fs._extended_path(kwargs["sandbox_path"] / "context" / _PATH)
        target.write_text(draft, encoding="utf-8")
        output = json.dumps({"completed": True, "reviewed": [_PATH]})
        errors = await kwargs["validate_result"](output, kwargs["sandbox_path"])
        if errors:
            raise _agent_error("; ".join(errors), repair_exhausted=True, fallback_allowed=False)
        return output

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=selected, structure=False)
    if variant in {"title", "duplicate", "fenced_equivalent"}:
        assert result["status"] == "completed" and result["saved"]
        assert context_levels.read_levels(tmp_path)[_PATH] == "agent"
        assert page.read_text(encoding="utf-8") == draft
        assert len(review_calls) == (variant != "duplicate")
    else:
        assert result["status"] == "failed" and result["validation_failed"]
        assert page.read_bytes() == before and context_levels.read_levels(tmp_path)[_PATH] == "rules"
        assert len(review_calls) == 1


@pytest.mark.asyncio
async def test_native_source_change_requires_review_even_without_visible_change(tmp_path, monkeypatch):
    root = _library(tmp_path)
    page = root / _PATH
    before = page.read_text(encoding="utf-8")
    link = before[before.index("[来源]"):].strip()
    before = before.replace(link, link + "\n\n" + link)
    page.write_text(before, encoding="utf-8")
    unrelated = upsert_source_metadata(
        tmp_path / "workspace/source-meta", RawChangeItem(
            logical_id="unrelated", revision_id="v1", operation="upsert", title="另一个来源",
            content="其他内容", original_ref="file:///other.md", metadata={},
        ), provider="local_files", service_id="sample", observed_at="2026-01-01T00:00:00Z")
    bad_link = f"[来源](../../source-meta/{unrelated}.md)"
    draft = before.replace(link, bad_link, 1)
    assert not semantic_changed(visible_blocks(before), visible_blocks(draft))
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    calls = []

    @asynccontextmanager
    async def reviewer(**_kwargs):
        async def review(query):
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            calls.append(group)
            assert bad_link in group["final_markdown"][_PATH]
            return json.dumps({"checks": [_reply(group, _FACT, passed=False, sources_preserved=False)]})
        yield review

    async def writer(**kwargs):
        fs._extended_path(kwargs["sandbox_path"] / "context" / _PATH).write_text(draft, encoding="utf8")
        out = json.dumps({"completed": True, "reviewed": [_PATH]})
        errors = await kwargs["validate_result"](out, kwargs["sandbox_path"])
        assert errors
        raise _agent_error("; ".join(errors), repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert calls and result["validation_failed"] and page.read_text("utf8") == before


def _group_fixture(text="原始知识。", final="新内容。"):
    original = {"a.md": text}
    candidate = {"a.md": final, "detail.md": "详情证据。"}
    original_blocks = {k: visible_blocks(v) for k, v in original.items()}
    candidate_blocks = {k: visible_blocks(v) for k, v in candidate.items()}
    groups, reads = build_review_groups(
        originals=original, original_blocks=original_blocks, final_bodies=candidate,
        final_blocks=candidate_blocks, targets={"a.md": ["a.md", "detail.md"]}, exceptions={},
        force=set(), source_changes=set())
    return groups, reads, candidate_blocks


def test_semantic_evidence_is_group_bound_and_complete():
    groups, reads, blocks = _group_fixture()
    assert not reads
    group, = groups.values()
    valid = _reply(group, "新内容。", path="a.md",
                   evidence=[{"path": "a.md", "quote": "新内容。"}, {"path": "detail.md", "quote": "详情证据。"}])
    assert audit_checks({"checks": [valid]}, groups, blocks, recheck=False) == []
    with pytest.raises(ValueError):
        audit_checks({"checks": [valid, valid]}, groups, blocks, recheck=False)
    with pytest.raises(ValueError):
        audit_checks({"checks": [None]}, groups, blocks, recheck=False)
    with pytest.raises(ValueError):
        audit_checks({"checks": [{**valid, "evidence": [{"path": "a.md", "quote": "新内容。"}]}]},
                     groups, blocks, recheck=False)
    with pytest.raises(ValueError):
        audit_checks({"checks": [{**valid, "conditions_preserved": None}]}, groups, blocks, recheck=False)
    # A valid-looking quote from another original is not evidence for this
    # group, even when that exact text is present in the unrelated page.
    blocks["unrelated.md"] = visible_blocks("关键事实。")
    with pytest.raises(ValueError, match="not visible in this original"):
        audit_checks({"checks": [{**valid, "evidence": [
            {"path": "unrelated.md", "quote": "关键事实。"}]}]}, groups, blocks, recheck=False)
    # Exact booleans and built-in integer scores are required, on both review passes.
    class PretendBool:
        @property
        def __class__(self):
            return bool

    pretend = PretendBool()
    assert isinstance(pretend, bool)
    for key in ("facts_preserved", "conditions_preserved", "sources_preserved", "no_new_contradictions",
                "passed", "exception_justified"):
        for malformed in (0, 1, "true", pretend):
            with pytest.raises(ValueError):
                audit_checks({"checks": [{**valid, key: malformed}]}, groups, blocks, recheck=False)

    class OtherInteger(int):
        pass

    for recheck in (False, True):
        for malformed in (55, -1, True, False, 9.0, "9", OtherInteger(9)):
            with pytest.raises(ValueError, match="integer from 0 to 10"):
                audit_checks({"checks": [{**valid, "score": malformed}]}, groups, blocks, recheck=recheck)


@pytest.mark.asyncio
async def test_oversize_review_requires_actual_complete_paged_read(tmp_path):
    original = ("X" * 17000) + "\n" + ("Y" * 17000)
    groups, required, _ = _group_fixture(original)
    assert next(iter(groups.values()))["requires_complete_read"] is True
    assert ("baseline", "context/a.md") in required
    before, after = tmp_path / "baseline", tmp_path / "candidate"
    for tree, name, text in ((before, "a.md", original), (after, "a.md", "新内容。"),
                             (after, "detail.md", "详情证据。")):
        (tree / "context").mkdir(parents=True, exist_ok=True)
        (tree / "context" / name).write_text(text, encoding="utf8")
    observed = {}
    def observe(tree, path, start, end):
        observed.setdefault((tree, path), []).append((start, end))
    tool, = inspection_tools(after, before, {}, read_observer=observe)
    await tool.invoke({"action": "read", "tree": "baseline", "path": "context/a.md", "start": 1})
    assert not complete_reads(required, observed)
    await tool.invoke({"action": "read", "tree": "baseline", "path": "context/a.md", "start": 1,
                       "char_offset": 16000})
    await tool.invoke({"action": "read", "tree": "baseline", "path": "context/a.md", "start": 1,
                       "char_offset": 32000})
    assert not complete_reads(required, observed)
    for name in ("a.md", "detail.md"):
        await tool.invoke({"action": "read", "path": "context/" + name})
    assert complete_reads(required, observed)


def test_unchanged_length_exception_still_needs_independent_decision():
    body = "不能假定完整事实已自动证明。"
    blocks = {"a.md": visible_blocks(body)}
    groups, _ = build_review_groups(
        originals={"a.md": body}, original_blocks=blocks, final_bodies={"a.md": body},
        final_blocks=blocks, targets={"a.md": ["a.md"]},
        exceptions={"a.md": "不可拆分理由"}, force=set(), source_changes=set())
    final_blocks = blocks
    group, = groups.values()
    decision = _reply(group, body, path="a.md")
    assert audit_checks({"checks": [decision]}, groups, final_blocks, recheck=False)
    assert not audit_checks({"checks": [{**decision, "exception_justified": True}]},
                            groups, final_blocks, recheck=False)




@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.asyncio
async def test_native_long_split_needs_complete_actual_original_and_details(tmp_path, monkeypatch, complete):
    root = _library(tmp_path)
    page = root / _PATH
    base = page.read_text(encoding="utf-8")
    source_link = base[base.index("[来源]"):].strip()
    first = "批量导入演练范围：" + ("甲" * 8700)
    second = "正式操作的附加条件：" + ("乙" * 8700)
    original = "# 资料0\n\n" + _FACT + "\n\n" + first + "\n\n" + second + "\n\n" + source_link + "\n"
    page.write_text(original, encoding="utf-8")
    detail_path = "研发/资料详情.md"
    draft = "# 资料0\n\n" + _FACT + "\n\n" + first + "\n\n[详细条件](资料详情.md)\n\n" + source_link + "\n"
    detail = "# 资料详情\n\n" + second + "\n\n" + source_link + "\n"
    assert len(original) > 16384 and len(draft) < 16384 and len(detail) < 16384
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    assert directory["documents"][0]["long"]
    observed = []

    @asynccontextmanager
    async def reviewer(**kwargs):
        tool, = inspection_tools(kwargs["sandbox"], kwargs["baseline"], kwargs["changes"],
                                 read_observer=kwargs["read_observer"])
        async def review(query):
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            observed.append(group)
            assert group["requires_complete_read"]
            assert set(group["final_paths"]) == {_PATH, detail_path}
            if complete:
                for tree, path in (("baseline", _PATH), ("candidate", _PATH), ("candidate", detail_path)):
                    for offset in (0, 16000, 32000):
                        await tool.invoke({"action": "read", "tree": tree, "path": "context/" + path,
                                           "char_offset": offset})
            return json.dumps({"checks": [_reply(
                group, _FACT, evidence=[{"path": _PATH, "quote": _FACT},
                                        {"path": detail_path, "quote": "正式操作的附加条件："}])]})
        yield review

    async def writer(**kwargs):
        sandbox = kwargs["sandbox_path"]
        fs._extended_path(sandbox / "context" / _PATH).write_text(draft, encoding="utf-8")
        fs._extended_path(sandbox / "context" / detail_path).write_text(detail, encoding="utf-8")
        output = json.dumps({"completed": True, "reviewed": [_PATH],
                             "levels": {detail_path: "agent"}, "derived": {detail_path: _PATH}})
        errors = await kwargs["validate_result"](output, sandbox)
        if errors:
            raise _agent_error("; ".join(errors), repair_exhausted=True, fallback_allowed=False)
        return output

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert len(observed) == 1
    if complete:
        assert result["status"] == "completed" and result["saved"]
        assert page.read_text(encoding="utf-8") == draft and (root / detail_path).read_text("utf8") == detail
        assert context_levels.read_levels(tmp_path)[detail_path] == "agent"
    else:
        assert result["status"] == "failed" and result["validation_failed"]
        assert page.read_text(encoding="utf-8") == original and not (root / detail_path).exists()
        assert context_levels.read_levels(tmp_path)[_PATH] == "rules"



def test_source_attribution_delta_tracks_each_block_not_just_sets():
    old = "A [来源](x.md)\n\nB [来源](y.md)"
    swapped = "A [来源](y.md)\n\nB [来源](x.md)"
    assert visible_blocks(old) == visible_blocks(swapped)
    assert link_attribution_changed(old, [swapped])
    assert not link_attribution_changed(old + "\n\nA [来源](x.md)", [old])


@pytest.mark.asyncio
async def test_native_same_source_set_swapped_between_facts_requires_review(tmp_path, monkeypatch):
    root = _library(tmp_path)
    page = root / _PATH
    base = page.read_text("utf8")
    first = base[base.index("[来源]"):].strip()
    source_root = tmp_path / "workspace/source-meta"
    second_id = upsert_source_metadata(
        source_root, RawChangeItem(
            logical_id="second", revision_id="v1", operation="upsert", title="普通浏览",
            content="普通成员可浏览。", original_ref="file:///view.md", metadata={},
        ), provider="local_files", service_id="sample", observed_at="2026-01-01T00:00:00Z")
    second = f"[来源](../../source-meta/{second_id}.md)"
    before = f"# 资料0\n\n{_FACT} {first}\n\n普通成员可浏览。 {second}\n"
    draft = f"# 资料0\n\n{_FACT} {second}\n\n普通成员可浏览。 {first}\n"
    page.write_text(before, encoding="utf8")
    assert visible_blocks(before) == visible_blocks(draft)
    assert link_attribution_changed(before, [draft])
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    calls = []

    @asynccontextmanager
    async def reviewer(**_kwargs):
        async def review(query):
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            assert group["original_markdown"] == before and group["final_markdown"][_PATH] == draft
            calls.append(group)
            return json.dumps({"checks": [_reply(group, _FACT, passed=False, sources_preserved=False)]})
        yield review

    async def writer(**kwargs):
        sandbox = kwargs["sandbox_path"] / "context"
        fs._extended_path(sandbox / _PATH).write_text(draft, encoding="utf8")
        kwargs_source = {"final_context_root": root, "source_root": source_root}
        old = fs.maintenance_workspace.source_ids(root, _PATH, cache={}, **kwargs_source)
        new = fs.maintenance_workspace.source_ids(sandbox, _PATH, cache={}, **kwargs_source)
        assert old == new and len(old) == 2
        out = json.dumps({"completed": True, "reviewed": [_PATH]})
        errors = await kwargs["validate_result"](out, kwargs["sandbox_path"])
        assert "Independent semantic review" in errors[0]
        raise _agent_error("; ".join(errors), repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert len(calls) == 1 and result["validation_failed"]
    assert page.read_text("utf8") == before and context_levels.read_levels(tmp_path)[_PATH] == "rules"



@pytest.mark.parametrize("variant", ["source_swap", "explicit_downgrade"])
@pytest.mark.asyncio
async def test_native_unreviewed_page_cannot_be_reassociated_or_regraded(tmp_path, monkeypatch, variant):
    root = _library(tmp_path, 2)
    unselected = "研发/资料1.md"
    unselected_page = root / unselected
    raw = unselected_page.read_text("utf8")
    source_root = tmp_path / "workspace/source-meta"
    first = raw[raw.index("[来源]"):].strip()
    second_id = upsert_source_metadata(
        source_root, RawChangeItem(
            logical_id="second", revision_id="v1", operation="upsert", title="第二来源",
            content="普通成员可浏览。", original_ref="file:///view.md", metadata={},
        ), provider="local_files", service_id="sample", observed_at="2026-01-01T00:00:00Z")
    second = f"[来源](../../source-meta/{second_id}.md)"
    before = f"# 资料1\n\n{_FACT} {first}\n\n普通成员可浏览。 {second}\n"
    swapped = f"# 资料1\n\n{_FACT} {second}\n\n普通成员可浏览。 {first}\n"
    unselected_page.write_text(before, encoding="utf8")
    context_levels.write_levels(tmp_path, {_PATH: "rules", unselected: "agent"})
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    assert [doc["path"] for doc in directory["documents"]] == [_PATH]

    @asynccontextmanager
    async def reviewer(**_kwargs):
        pytest.fail("unselected knowledge cannot become an independent reviewed group")
        yield

    async def writer(**kwargs):
        output = {"completed": True, "reviewed": [_PATH]}
        if variant == "source_swap":
            target = fs._extended_path(kwargs["sandbox_path"] / "context" / unselected)
            target.write_text(swapped, encoding="utf8")
        else:
            output["levels"] = {unselected: "rules"}
        errors = await kwargs["validate_result"](json.dumps(output), kwargs["sandbox_path"])
        expected = ("semantic edit outside the selected review batch" if variant == "source_swap"
                    else "explicit processing level")
        assert expected in errors[0]
        raise _agent_error("; ".join(errors), repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert result["validation_failed"] and unselected_page.read_text("utf8") == before
    assert context_levels.read_levels(tmp_path)[unselected] == "agent"
    assert context_levels.read_levels(tmp_path)[_PATH] == "rules"


@pytest.mark.asyncio
async def test_unreviewed_exact_program_link_relocation_is_allowed(tmp_path):
    import shutil
    root = _library(tmp_path, 2)
    incoming = "研发/资料1.md"
    incoming_page = root / incoming
    incoming_page.write_text(incoming_page.read_text("utf8") + "\n[关联资料](资料0.md)\n", encoding="utf8")
    candidate = tmp_path / "candidate"
    shutil.copytree(root, candidate)
    target = "研发/归组/资料0.md"
    source = tmp_path / "workspace/source-meta"
    moved = {}
    await fs._agent_recluster_apply(candidate, {_PATH: target}, ["研发"],
                                   source_root=source, relocations=moved)
    assert moved[_PATH] == target
    assert km._unreviewed_link_only(root, candidate, source, incoming, moved)
    changed = candidate / incoming
    assert target in fs.maintenance_workspace.markdown_targets(changed, context_root=candidate)
    changed.write_text(changed.read_text("utf8") + "\n未经审核的正文。\n", encoding="utf8")
    assert not km._unreviewed_link_only(root, candidate, source, incoming, moved)

@pytest.mark.asyncio
@pytest.mark.parametrize("original_fragment,draft_fragment", [
    ("![Calibration curve](https://example.invalid/curve.png)", ""),
    ("![Calibration curve](https://example.invalid/curve.png)",
     "![Unrelated figure](https://example.invalid/different.png)"),
    ("- Admin may approve\n  - Only if offline\n- Member may view",
     "- Admin may approve\n- Only if offline\n- Member may view"),
    ("## Production\n\nOnly admins may approve.\n\n## Sandbox\n\nOnly admins may approve.",
     "## Production\n\nOnly admins may approve.\n\n## Sandbox"),
], ids=["remove-image", "change-image", "flatten-condition", "delete-cross-section-condition"])
async def test_native_review_rejects_opaque_or_contextual_knowledge_loss(tmp_path, monkeypatch,
                                                                 original_fragment, draft_fragment):
    root = _library(tmp_path)
    page = root / _PATH
    original = page.read_text("utf8") + "\n" + original_fragment + "\n"
    page.write_text(original, encoding="utf8")
    draft = original.replace(original_fragment, draft_fragment)
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    original_bytes = page.read_bytes()
    reviews = []

    @asynccontextmanager
    async def reviewer(**_kwargs):
        async def review(query):
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            reviews.append(group)
            assert original_fragment in group["original_markdown"]
            assert group["final_markdown"][_PATH] == draft
            return json.dumps({"checks": [_reply(group, _FACT, passed=False, facts_preserved=False)]})
        yield review

    async def writer(**kwargs):
        fs._extended_path(kwargs["sandbox_path"] / "context" / _PATH).write_text(draft, encoding="utf8")
        output = json.dumps({"completed": True, "reviewed": [_PATH]})
        errors = await kwargs["validate_result"](output, kwargs["sandbox_path"])
        assert errors
        raise _agent_error("meaningful knowledge loss", repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert len(reviews) == 1
    assert result["status"] == "failed" and result["validation_failed"]
    assert page.read_bytes() == original_bytes
    assert context_levels.read_levels(tmp_path)[_PATH] == "rules"


def test_adjacent_duplicate_only_and_structure_evidence_is_not_a_quote():
    assert not raw_semantic_changed("First.\n\nFirst.\n\nOther.\n", ["First.\n\nOther.\n"])
    assert raw_semantic_changed("A.\n\nA.\n\nB.\n", ["A.\n\nB.\n\nB.\n"])
    assert raw_semantic_changed("# One\n\nFact.\n\n# Two\n\nFact.\n", ["# One\n\nFact.\n\n# Two\n"])
    assert raw_semantic_changed("![Plot](https://example.invalid/p.png)\n\n"
                                "![Plot](https://example.invalid/p.png)\n",
                                ["![Plot](https://example.invalid/p.png)\n"])
    assert semantic_changed(visible_blocks("## Topic"), visible_blocks("# Topic"))
    assert semantic_changed(visible_blocks("> Only admins."), visible_blocks("Only admins."))
    assert semantic_changed(visible_blocks("1. Do X\n2. Do Y"), visible_blocks("3. Do X\n4. Do Y"))
    assert link_attribution_changed("![A](a.png)", ["![B](b.png)"])
    groups, _, blocks = _group_fixture("Original", "![Fact](https://example.invalid/p.png)")
    group, = groups.values()
    with pytest.raises(ValueError):
        audit_checks({"checks": [_reply(group, "Fact", path="a.md")]}, groups, blocks, recheck=False)

def test_only_managed_navigation_delta_is_not_an_authored_semantic_change():
    intro = "# Topic\n\nOnly admins.\n"
    begin, end = fs._DIRECTORY_OVERVIEW_START, fs._DIRECTORY_OVERVIEW_END
    before = intro + begin + "\nProgram nav old\n" + end
    after = intro + begin + "\nProgram nav new\n" + end
    groups, _ = build_review_groups(
        originals={"description.md": before}, original_blocks={"description.md": km._statements(before)},
        final_bodies={"description.md": after}, final_blocks={"description.md": km._statements(after)},
        targets={"description.md": ["description.md"]}, exceptions={}, force=set(), source_changes=set(),
        comparison_bodies={"description.md": (km._body(before), [km._body(after)])},
    )
    assert not groups

def test_recheck_explicit_rejection_cannot_be_overridden_by_score():
    body = "Only administrators may approve."
    group = {"id": "semantic:a.md", "final_paths": ["a.md"]}
    groups = {group["id"]: group}
    blocks = {"a.md": visible_blocks(body)}
    rejection = _reply(group, body, path="a.md", passed=False, score=9)
    failed = audit_checks({"checks": [rejection]}, groups, blocks, recheck=True)
    assert len(failed) == 1 and failed[0]["id"] == group["id"] and failed[0]["passed"] is False
    assert not audit_checks({"checks": [{**rejection, "passed": True}]}, groups, blocks, recheck=True)


@pytest.mark.asyncio
async def test_native_semantic_recheck_explicit_rejection_blocks_publication(tmp_path, monkeypatch):
    root = _library(tmp_path)
    page = root / _PATH
    original_bytes = page.read_bytes()
    original = page.read_text("utf-8")
    draft1 = original.replace(_FACT, "导入权限只对管理员开放。")
    draft2 = original.replace(_FACT, "唯有管理员拥有导入权限。")
    config = _config()
    directory = km.scan(tmp_path, config)[0]
    calls = []

    @asynccontextmanager
    async def reviewer(**_kwargs):
        async def review(query):
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            calls.append(group)
            if len(calls) == 1:
                return json.dumps({"checks": [_reply(group, "导入权限只对管理员开放。", passed=False,
                                                     score=5, conditions_preserved=False)]})
            assert len(calls) == 2 and group["final_markdown"][_PATH] == draft2
            # The candidate has a real matching visible quote, all facets true
            # and a high recheck score. Its explicit false verdict must win.
            return json.dumps({"checks": [_reply(group, "唯有管理员拥有导入权限。", passed=False, score=9)]})
        yield review

    async def writer(**kwargs):
        sandbox = kwargs["sandbox_path"]
        target = fs._extended_path(sandbox / "context" / _PATH)
        response = json.dumps({"completed": True, "reviewed": [_PATH]})
        for draft in (draft1, draft2):
            target.write_text(draft, encoding="utf-8")
            failures = await kwargs["validate_result"](response, sandbox)
            assert failures and "Independent semantic review" in failures[0]
        raise _agent_error("explicit recheck rejection", repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(km, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(km, "run_personal_context_agent", writer)
    result = await km.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                directory=directory, documents=directory["documents"], structure=False)
    assert len(calls) == 2
    assert result["status"] == "failed" and result["validation_failed"] and not result.get("saved")
    assert page.read_bytes() == original_bytes and context_levels.read_levels(tmp_path)[_PATH] == "rules"
