# Presentation RSI Review 评估

生成、Brief 用户确认、预算和多轮优化入口见 [有状态优化流程](presentation_rsi_flow.md)。

实现对应 `Presentation_RSI_Backend_API_Design_V1.0` §7。四个同步入口位于
`openjiuwen.rsi.artifact_rsi.ppt_opt`：

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import (
    review_run, check_step, check_turn, check_submission,
)
```

用户指令的逐项验收使用新增独立入口 `check_instructions`，详见
[指令遵从性评估](presentation_instruction_review.md)。`review_run`、`check_turn`、
`check_submission` 可接收结构化 requirements，并分别输出质量问题与指令问题；
传入要求时使用 1.1 汇总报告，未传入时保持下文原有协议。`check_step` 的职责保持不变。

## 安装和模型配置

安装 `openjiuwen[ppt-review]` 并运行 `python -m playwright install chromium`。
通过 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 配置 OpenAI 或兼容服务。
默认模型为设计稿中的 `gpt-5.5`；必须按服务实际支持情况配置。
当前迁移版模型传输支持 `api="openai"`；其他服务须提供 OpenAI 兼容地址。
模型调用使用有限超时、禁用 SDK 自动重试，内容输出协议错误最多补试一次。

接口是同步、可能耗时的函数。异步应用应使用后台作业或 `asyncio.to_thread`，
HTTP 层负责鉴权、业务资源解析和请求幂等，不接收客户端任意本地路径。

## 输入目录

```text
run_path/
  run_manifest.json
  blueprint.json
  source_pack/
    paper_full.md
    figures/                 # 可选：源图和 sidecar
    tables/                  # 可选：源表和元数据
  slide_code/
    slide_01.html
  slide_png/                 # 可选：PNG 与同名 .state.json
  judge_context.json         # 可选：生成时冻结的上下文
```

manifest 示例：

```json
{"case":"deck_001","blueprint":"blueprint.json","source_dir":"source_pack"}
```

blueprint 示例：

```json
{"slides":[{"slide_id":1,"role":"method","primary_proposition":"Agent has three layers.","must_cover_subset":["User","Orchestration","Tool"]}]}
```

页码从 1 开始。页面需为静态 HTML；真实浏览器视口为 1280×720，页面 JavaScript
禁用，HTTP/HTTPS 资源请求被阻断。图片、CSS、字体应作为可读取的本地资源提供。
接口冻结本地资源图，核验原文件与冻结文件的哈希；没有证据时不会构造空的源材料。
PPTX 转换及解析不属于本模块，PNG 也不能替代 HTML 和源材料输入。

## 四个入口

### 内容评估

```python
report = review_run(run_path, output_dir, options={
    "model": "gpt-5.5", "content_workers": 3,
    "request_limit": 4, "timeout": 1800, "cache_enabled": True,
})
```

执行 C01～C05、D01～D06、E01～E04 和 `content.editorial_copy`。
`slides` 可选择页码，`probes` 可选择内容检查项；缩减覆盖不能成为完整通过。
`mode="off"` 不运行内容检查，返回 incomplete。
`source_run` 始终绑定 run_path。

### 操作检查

```python
page_before = {"slide_id": 1, "html_path": "/server/before.html"}
page_candidate = {"slide_id": 1, "html_path": "/server/candidate.html"}
step = check_step({
    "schema_version": "1.0", "step_id": "step-1", "edit_kind": "layout",
    "before": page_before, "candidate": page_candidate,
    "semantic_base_html_path": page_before["html_path"],
    "edit_contract_path": None, "output_dir": "/server/reviews/step-1",
})
```

layout 要求语义基线与 before 一致。content/joint 还要求可信上游生成的
`edit_contract_path`，含 `removed_tokens` 和 `added_tokens` 非负计数字典。
接口核对候选和语义基线的渲染文本是否均符合合同，不批准合同本身。
默认不调用模型。通过后仍需按 `required_turn_reviews` 执行 turn 复审。

### 轮次检查

```python
turn = check_turn({
    "schema_version": "1.0", "turn_id": "turn-1", "target_slide_ids": [1],
    "step_report_paths": [step["report_path"]], "pages": [page_candidate],
    "source_run": "/server/runs/deck_001", "baseline_report_path": None,
    "options": {}, "output_dir": "/server/reviews/turn-1",
}, reviewer=reviewer)
```

step 报告按实际操作顺序传入。核验目标页覆盖、多步操作衔接、冻结证据和最终候选哈希。
pages 的非目标页使用当前版本。若需完整内容覆盖，应传完整 deck。
纯布局轮次可指定 `routes=["spatial"]`；content/joint 不允许关闭必要的 content 路由。
基线只接受原生联合 2.0 报告，不能传内容报告或分层摘要。

### 最终复审

```python
final = check_submission({
    "schema_version": "1.0", "submission_id": "submission-1",
    "pages": final_pages, "source_run": "/server/runs/deck_001",
    "baseline_report_path": None, "options": {},
    "output_dir": "/server/reviews/submission-1",
}, reviewer=reviewer)
```

pages 必须与 blueprint 页集合完全一致。固定运行两路和全部内容 probe，
拒绝 routes/probes/mode 覆盖。支持初稿直接复审，不要求 turn 报告。

reviewer 为同步 Python 依赖：`reviewer(page_snapshot) -> dict`，返回
`valid`、`verdict`、`issues`，可含 scope、typography、composition。
其实际模型须与 `options.spatial_model` 一致；包内 `visual.call_visual_review`
提供含原图、当前图和诊断裁剪的实现。[可运行示例](../../../examples/rsi/ppt_review/review_example.py)
展示真实模型 reviewer 的装配。

## 状态和运行输出

有确认阻断问题为 failed；无阻断问题但执行或证据不完整为 incomplete；
所有适用检查完成且没有阻断问题才 passed。`coverage_complete` 与质量是否通过独立。
没有基线时 `content_regression=not_applicable`，不表示已经验证无退化。

内容报告 schema 为 1.0；原生联合报告为 2.0；分层报告为独立的 1.0。
spatial-only turn 可以在自身请求范围通过，但保留原生联合报告的未完整覆盖状态。
报告不输出总分，不生成 EditPlan，不改变 current/best 或任务、版本状态。

```text
output_dir/
  request.json
  report.json                # 与返回 dict 内容一致
  frozen/                    # 页面、依赖资源和源材料
  snapshots/                 # PNG 与 state
  native/                    # turn/submission
    report.json
    content/
      request.json
      result.json
      worker.log
      progress.json
      request_slots/
```

内容入口的 worker 文件位于 output_dir 根目录；step 的 native_report_path 为 null。
目录与文件按实际执行生成，失败时不保证存在所有文件。
输入协议错误、资源不可读取、输出目录已存在，通过框架 BaseError 抛出；
执行中可报告的渲染、模型和完整性错误落入报告。报告写入失败直接抛错。
每次重试必须使用新目录，幂等结果复用由外层应用负责。

## 源码和验证

核心文件为 `evaluation/coordinator.py`、`checks.py`、`snapshot.py`、
`source_context.py`、`probes.py`、`worker.py`、`guards.py`、`regression.py`。
ReDeck 源模型、证据索引和 prompt 放在私有 `_source/`，保留其相对资源布局，
避免复制后找不到 prompt。`third_party/` 保存 MIT 许可证与原文件 SHA-256。
运行时不依赖 ReDeck 仓库、CLI 或本地源路径。

验证命令：

```powershell
python -m pytest tests/unit_tests/rsi/artifact_rsi/ppt_opt/evaluation tests/system_tests/rsi/artifact_rsi/ppt_opt/evaluation -q
```

浏览器集成测试使用真实 Chromium 和模拟模型响应；真实模型效果及服务支持的模型名，
需在部署环境中另行验收。

## 优化轮次中的旧问题复核

每个 trial 的本轮评估目录会生成 `issue_verification.json`，评估报告通过
`native_reports.verification` 指向它。按 `issue_id` 查询即可看到该旧问题的检查来源、
目标页、指令 ID、结论和证据。复核覆盖基线中状态为 `open`、`planned`、`regressed` 的问题。

确定性布局检查使用本轮目标页的计数；视觉模型按旧问题查看目标页截图。指令检查关联
`requirement_id`、要求定义和实际检查范围。本地文案检查复用目标页的规则扫描结果。
固定和动态探针按旧 ID 回传结论；多个来源都确认修复才可关闭。证据缺失或调用失败时，
复核记录保留 `uncertain` 和原因，问题继续显示为未关闭。
