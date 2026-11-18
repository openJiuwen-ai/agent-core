"""Prepare a three-page Chinese fixture and run real-model layered evaluation.

Credentials come only from OPENAI_API_KEY / OPENAI_BASE_URL. Candidate edits
are predetermined fixture corrections, not claims of model-generated repairs.
"""

import argparse
import json
from datetime import datetime
from pathlib import Path


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


STYLE = """
* { box-sizing: border-box; }
body { margin:0; width:1280px; height:720px; background:#f5f7fb;
       color:#142339; font-family:'Microsoft YaHei',Arial,sans-serif; }
main { padding:54px 60px; }
.eyebrow { color:#3563c5; font-size:20px; margin:0 0 14px; }
h1 { font-size:42px; margin:0 0 24px; }
.subtitle { font-size:25px; line-height:1.6; color:#475569; margin:0 0 36px; }
.cards { display:grid; grid-template-columns:repeat(3,1fr); gap:24px; }
.card { background:#fff; border:1px solid #d5dfed; border-radius:16px; padding:28px; }
h2 { font-size:28px; margin:0 0 16px; }
p { font-size:24px; line-height:1.65; margin:0; }
.number { font-size:46px; font-weight:bold; color:#2558bd; margin:8px 0; }
footer { position:absolute; left:60px; bottom:30px; color:#526174; font-size:18px; }
.callout { position:absolute; left:1100px; top:480px; width:300px; padding:20px;
           border:2px solid #3563c5; background:#fff; font-size:24px; }
"""


def html(title, subtitle, content, index):
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{title}</title><style>{STYLE}</style></head><body><main>"
        '<p class="eyebrow">PRESENTATION RSI · 接口联调样例</p>'
        f'<h1 id="title">{title}</h1><p id="subtitle" class="subtitle">{subtitle}</p>{content}'
        f'</main><footer id="footer">示例数据，仅用于评估验证 · {index} / 3</footer></body></html>'
    )


def prepare(root):
    run = root / "input" / "v0"
    (run / "slide_code").mkdir(parents=True, exist_ok=False)
    (run / "source_pack").mkdir()
    source = """# Agent 三层架构：联调参考材料

本材料是本次评估的唯一事实来源，数据是教学示例，不代表真实产品性能。

## 架构与职责
系统由用户层、编排层、工具层三个层次组成。
用户层负责接收用户请求并展示结果。
编排层负责制定执行计划、调度工具并汇总执行结果。
工具层负责执行检索、计算等具体操作。

## 示例性能
在固定测试条件下，端到端平均时延为 120 ms。
示例吞吐量为每秒 60 个请求，写作 60 req/s。
示例任务成功率为 98%。这些指标不能推广到其他负载或环境。

## 调用流程与结论
请求首先进入用户层，然后由编排层制定计划并调用工具层。
工具层将执行结果返回编排层，编排层汇总后交给用户层展示。
结论：通过分层职责与双向结果回传，形成清晰的请求处理闭环。
"""
    (run / "source_pack/paper_full.md").write_text(source, encoding="utf-8")
    slides = [
        {
            "slide_id": 1,
            "role": "method",
            "primary_proposition": "Agent 由用户层、编排层和工具层组成",
            "must_cover_subset": ["用户层接收请求并展示结果", "编排层制定计划并调度", "工具层执行检索、计算"],
        },
        {
            "slide_id": 2,
            "role": "result",
            "primary_proposition": "固定条件下的示例性能为 120 ms、60 req/s 和 98%",
            "must_cover_subset": ["平均时延 120 ms", "吞吐量 60 req/s", "成功率 98%", "仅为固定条件下的示例数据"],
        },
        {
            "slide_id": 3,
            "role": "conclusion",
            "primary_proposition": "通过三层协作和结果回传形成请求处理闭环",
            "must_cover_subset": ["用户层到编排层再到工具层", "结果经编排层返回用户层", "分层职责形成处理闭环"],
        },
    ]
    write_json(run / "blueprint.json", {"slides": slides})
    write_json(
        run / "run_manifest.json",
        {
            "case": "agent_three_layer_demo",
            "blueprint": "blueprint.json",
            "source_dir": "source_pack",
        },
    )
    pages = [
        html(
            "Agent 三层架构",
            "三层分工明确：接收请求、编排执行、调用工具。",
            """
<section class="cards">
<article class="card"><h2 id="user_title">用户层</h2><p id="user">接收用户请求<br>展示处理结果</p></article>
<article class="card"><h2 id="orchestrator_title">编排层</h2><p id="orchestrator">制定执行计划<br>调度工具并汇总结果</p></article>
<article class="card"><h2 id="tool_title">工具层</h2><p id="tool">执行检索、计算<br>返回具体执行结果</p></article>
</section>""",
            1,
        ),
        html(
            "固定条件下的示例性能",
            "仅为教学示例，不能推广到其他负载或环境。",
            """
<section class="cards">
<article class="card"><h2 id="latency_title">端到端平均时延</h2><p id="latency" class="number">80 ms</p></article>
<article class="card"><h2 id="throughput_title">示例吞吐量</h2><p id="throughput" class="number">60 req/s</p></article>
<article class="card"><h2 id="success_title">示例任务成功率</h2><p id="success" class="number">98%</p></article>
</section>""",
            2,
        ),
        html(
            "从请求到结果的处理闭环",
            "用户层 → 编排层 → 工具层；结果再经编排层返回用户层。",
            """
<section class="cards">
<article class="card"><h2 id="request_title">① 接收请求</h2><p id="request">用户层接收任务<br>交给编排层处理</p></article>
<article class="card"><h2 id="execute_title">② 计划与执行</h2><p id="execute">编排层制定计划<br>调用工具层执行</p></article>
<article class="card"><h2 id="return_title">③ 汇总与展示</h2><p id="return">结果返回编排层<br>汇总后由用户层展示</p></article>
</section><aside id="conclusion" class="callout">分层职责与结果回传，形成处理闭环。</aside>""",
            3,
        ),
    ]
    for index, page in enumerate(pages, 1):
        (run / f"slide_code/slide_{index:02d}.html").write_text(page, encoding="utf-8")
    candidates = root / "input" / "candidates"
    candidates.mkdir()
    (candidates / "slide_02.html").write_text(pages[1].replace(">80 ms<", ">120 ms<"), encoding="utf-8")
    (candidates / "slide_03.html").write_text(pages[2].replace("left:1100px", "left:880px"), encoding="utf-8")
    write_json(
        candidates / "slide_02_contract.json",
        {
            "removed_tokens": {"80": 1},
            "added_tokens": {"120": 1},
        },
    )
    write_json(
        root / "fixture_manifest.json",
        {
            "description": "Three-page Chinese fixture; candidates are predetermined corrections, not generated repairs.",
            "intentional_findings": [
                {"slide_id": 2, "kind": "numeric_accuracy", "before": "80 ms", "expected": "120 ms"},
                {"slide_id": 3, "kind": "out_of_bounds", "before_left": 1100, "candidate_left": 880},
            ],
        },
    )
    return run


def execute(root, model):
    from openjiuwen.rsi.artifact_rsi.ppt_opt import check_step, check_submission, check_turn, review_run
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import get_client
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.visual import call_visual_review

    run = root / "input/v0"
    candidates = root / "input/candidates"
    client = get_client()
    summary = {"model": model, "started_at": datetime.now().astimezone().isoformat(), "stages": {}}

    def save(stage, result):
        summary["stages"][stage] = {
            key: result.get(key)
            for key in (
                "status",
                "coverage_complete",
                "report_path",
                "native_report_path",
            )
        }
        summary["stages"][stage]["issue_count"] = len(result.get("issues", []))
        write_json(root / "flow_summary.json", summary)
        print(json.dumps({"stage": stage, **summary["stages"][stage]}, ensure_ascii=False), flush=True)

    def reviewer(snapshot):
        return call_visual_review(
            client, model, Path(snapshot["original_png"]), Path(snapshot["png"]), snapshot["validity"]
        )

    initial = review_run(run, root / "review_initial", {"model": model, "content_workers": 3, "request_limit": 3})
    save("review_run", initial)
    steps = []
    for sid, kind in [(2, "content"), (3, "layout")]:
        before = run / f"slide_code/slide_{sid:02d}.html"
        candidate = candidates / f"slide_{sid:02d}.html"
        request = {
            "schema_version": "1.0",
            "step_id": f"step-{sid}",
            "edit_kind": kind,
            "before": {"slide_id": sid, "html_path": str(before)},
            "candidate": {"slide_id": sid, "html_path": str(candidate)},
            "semantic_base_html_path": str(candidate if kind == "content" else before),
            "output_dir": str(root / f"check_step_{sid}"),
        }
        if kind == "content":
            request["edit_contract_path"] = str(candidates / "slide_02_contract.json")
        result = check_step(request)
        steps.append(result)
        save(f"check_step_{sid}", result)
    pages = [
        {
            "slide_id": sid,
            "html_path": str(run / "slide_code/slide_01.html" if sid == 1 else candidates / f"slide_{sid:02d}.html"),
        }
        for sid in (1, 2, 3)
    ]
    options = {"content_model": model, "spatial_model": model, "content_workers": 3, "request_limit": 3}
    turn = check_turn(
        {
            "schema_version": "1.0",
            "turn_id": "demo-turn-1",
            "target_slide_ids": [2, 3],
            "step_report_paths": [step["report_path"] for step in steps],
            "pages": pages,
            "source_run": str(run),
            "options": options,
            "output_dir": str(root / "check_turn"),
        },
        reviewer,
    )
    save("check_turn", turn)
    submission = check_submission(
        {
            "schema_version": "1.0",
            "submission_id": "demo-submission-1",
            "pages": pages,
            "source_run": str(run),
            "options": options,
            "output_dir": str(root / "check_submission"),
        },
        reviewer,
    )
    save("check_submission", submission)
    summary["finished_at"] = datetime.now().astimezone().isoformat()
    write_json(root / "flow_summary.json", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_root", type=Path, help="A new directory for fixtures and reports")
    parser.add_argument("--model", required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--run-prepared", action="store_true")
    args = parser.parse_args()
    root = args.output_root.resolve()
    if not args.run_prepared:
        prepare(root)
    if not args.prepare_only:
        execute(root, args.model)
    print(f"Artifacts: {root}", flush=True)


if __name__ == "__main__":
    main()
