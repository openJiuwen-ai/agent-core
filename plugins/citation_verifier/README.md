# 引用核验插件 · CitationVerifierPlugin

> 面向 openJiuwen 生态的通用 **Plugin（插件）** 贡献件  
> 作者：**guzhangMVP**（openJiuwen 智能体创新大赛参赛作品「规审蜂群 SpecSwarm」衍生）  
> 许可证：Apache-2.0 ｜ 版本：1.0.0 ｜ 依赖：**仅 Python 标准库**（Python 3.8+）

## 一、解决什么问题

大模型与多智能体系统在合规审查、知识问答、研报生成等场景中，最常见的可靠性缺陷是**编造或错引来源编号**（幻觉引用）。本插件把「结论所回引的条文/来源是否真实存在于给定语料」抽象为一项**确定性、可审计、跨领域通用**的原子能力，可作为 Agent 输出前的校验门或人工复核（HITS）的前置条件。

插件从「规审蜂群 SpecSwarm」的 `verify_citation` 工具抽象泛化而来，**已完全去除公路规范领域耦合**：语料、索引字段、别名、严格度均可由使用者配置，同一份代码可迁移到工程标准、医疗指南、法律条文、研报引用等场景。

## 二、功能特性

| 能力 | 说明 |
|---|---|
| 多格式语料加载 | `list[dict]` / `.json` / `.jsonl` / `.csv`，支持增量加载 |
| 可配置引用索引 | 自定义 `id_fields`（如 `code+article`、`guideline_id+clause_num`） |
| 别名与大小写兼容 | 支持简写别名映射，避免误杀合法简写 |
| 确定性核验 | 逐条判定 `valid` / `invalid` / `unverified`，零随机性 |
| 幻觉拦截与修正建议 | 反向注入的假编号会被拦截，并基于 `difflib` 给出最接近的合法编号 |
| 自由文本抽取核验 | `lint()` 从文本中识别 `[编号]` 与 `《规范》第X条` 并逐条核验 |
| 可审计解释 | `explain()` 输出完整判定步骤，便于 Agent 给出可核查理由 |

## 三、安装与依赖

```bash
# 零第三方依赖，Python 3.8+ 即可直接运行
python -m unittest discover -s tests -v   # 11/11 通过
python examples/demo.py                   # 双领域演示
```

将本目录加入 `PYTHONPATH`，或直接 `from citation_verifier import CitationVerifierPlugin`。

## 四、输入输出定义

**入口类**：`citation_verifier.CitationVerifierPlugin`

| 方法 | 入参 | 返回 |
|---|---|---|
| `load_corpus(sources, id_fields=None)` | 语料列表或文件路径 | `{added, total, id_fields}` |
| `verify(claim)` | `dict`（含 `citation/source/ref/reference/cite`）／ `(结论, 引用)` 二元组／引用字符串 | `{valid, status, citation, matched, reason, suggestion, plugin}` |
| `verify_batch(claims)` | 上述 claim 的可迭代集合 | `{total, valid, invalid, unverified, pass_rate, results}` |
| `lint(text, patterns=None)` | 自由文本、可选正则列表 | `{found, valid, invalid, items}` |
| `get_stats()` | 无 | `{plugin, version, corpus_size, alias_count, id_fields, load_calls, strict}` |
| `explain(citation)` | 引用字符串 | `{citation, valid, matched, steps, reason, suggestion}`（空引用固定判 `invalid`，与 `verify` 一致） |

`status` 语义：`valid` = 命中真实来源；`invalid` = 缺失引用或编号不存在（默认严格模式）；`unverified` = 宽松模式下编号未命中。

## 五、使用示例

```python
from citation_verifier import CitationVerifierPlugin

# 场景一：工程标准合规审查（默认 id_fields = code + article）
p = CitationVerifierPlugin(
    [{"code": "JTG D60", "article": "3.1.2", "clause": "特大桥设计洪水频率 1/300"}],
    aliases={"JTG D60 3.1.2": ["D60-3.1.2"]},
)
print(p.verify({"item": "设计洪水频率", "citation": "JTG D60 3.1.2"})["valid"])  # True
print(p.verify({"item": "假编号", "citation": "JTG D60 9.9.9"})["suggestion"])    # JTG D60 3.1.2

# 场景二：医疗指南问答（仅换索引字段，核心逻辑零改动）
m = CitationVerifierPlugin(
    [{"guideline_id": "CDS-2024", "clause_num": "5.2", "content": "空腹血糖控制目标"}],
    id_fields=("guideline_id", "clause_num"),
)
print(m.verify({"conclusion": "空腹血糖目标", "citation": "CDS-2024 5.2"})["valid"])  # True
```

完整可运行示例见 `examples/demo.py`，单元测试见 `tests/test_plugin.py`（11 项断言全部通过）。

## 六、与 openJiuwen 生态的关系（如实声明）

- 本插件按 openJiuwen 社区「插件（Plugin）」贡献方向封装，参照官方 `agent-core/plugins/medical_kb` 的插件组织方式提供 `manifest.yaml`、`plugin.json`、入口类、README、示例与测试。
- 本插件为**自包含、零依赖的通用能力组件**，可通过工具/插件注册方式接入 Agent 业务链路；**当前未声明已调用 openJiuwen SDK 运行时**，避免虚构平台集成记录。
- 同作品另沉淀了 SwarmSkill `spec-review-swarm`（多智能体蜂群协作流程），与本插件形成「流程层 + 原子能力层」互补。

## 七、目录结构

```text
citation-verifier-plugin/
├── README.md
├── LICENSE                 # Apache-2.0
├── manifest.yaml           # 生态资产清单
├── plugin.json             # 机器可读清单
├── citation_verifier/
│   ├── __init__.py
│   └── core.py             # 核心实现
├── examples/demo.py        # 工程标准 + 医疗指南双领域演示
└── tests/test_plugin.py    # 11 项单元测试
```

## 八、提交链接

- 独立开源仓：<https://atomgit.com/guzhangMVP/citation-verifier-plugin>
- 官方 agent-core 插件 PR：见提交材料《生态使用与贡献说明》与答辩 PPT 生态页
