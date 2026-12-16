---
id: B_20261216_1426_shell-registry-regex-backtracking
title: shell_registry_delete 正则嵌套量词导致指数回溯，阻塞权限判定
type: B
author: liangfuqi
author_email: liangfuqi1@h-partners.com
modules:
- openjiuwen/harness/security
files:
- openjiuwen/harness/resources/builtin_rules.yaml
- tests/unit_tests/harness/security/test_package_command_rules.py
designs: []
design_note: 只修正内置命令行规则的写法，不改权限三态、规则集合、严重度或判定优先级，无独立设计。
---

# shell_registry_delete 正则嵌套量词导致指数回溯

## 现象与影响

`resources/builtin_rules.yaml` 的 `shell_registry_delete`（CRITICAL / deny）原模式为：

```
re:(?i)(?:^|[\s;&|()])(?:(?:reg\s+delete\b)|(?:(?:Remove-Item|Remove-ItemProperty|\bri\b)\b(?:\s[^\n\r;|&]*?)+?(?:HK(?:LM|CU|CR|U|CC):|Registry::)))
```

其中 `(?:\s[^\n\r;|&]*?)+?` 是嵌套量词：外层 `+?` 重复一个内部已含 `*?` 的组。在「含 `Remove-Item` 但不含注册表路径」的输入上会发生灾难性回溯。

触发输入形如 `Remove-Item ` + N 个 token + 任意尾串，实测（Linux / Python 3.11.16，旧模式）：

| N | 输入长度 | 旧模式耗时 |
|---|---|---|
| 10 | 43 | 0.45 ms |
| 14 | 51 | 6.80 ms |
| 16 | 55 | 51.72 ms |
| 18 | 59 | 175.52 ms |
| 20 | 63 | 573.52 ms |
| 22 | 67 | 2436.47 ms |
| 20000 | 40023 | 超过 120 s 未返回 |

影响面不止「某条命令判定得慢」：

- 参数级规则在每次 shell 工具调用时求值，且走同步 `re.finditer`（`toolguard/tool_policy.py::_regex_matches_shell_text`）。单次判定在事件循环线程上执行，长回溯会阻塞同进程内的其余协程。
- 命令文本来自模型或被检查的工具参数，长度与内容不受限；攻击者或误构造的输入可让权限判定长时间不返回，等价于对 harness 的拒绝服务面。
- 该规则是 CRITICAL / deny。慢的是求值本身，不是判定结果，所以「拦不住」不是本次的问题；问题是「拦得很慢」。

正常命令不受影响：常见 PowerShell 清理命令（41~76 字符，如 `Remove-Item -Recurse -Force .\coverage`、`ri -Recurse -Force ...`）在旧模式下耗时均不超过 0.04 ms。故障只在构造型长输入上呈现。

## 关联设计与当前契约

无独立设计。本次修复作用于当前契约之内：

- `S_08_security-engine` 不变量 6：内置规则从 `resources/builtin_rules.yaml` 经 `get_package_builtin_rules_path()` 读取，`severity_to_decision` 把严重度折成 `PermissionLevel`。本次不改变规则来源、严重度映射或三态语义。
- `evaluate_tiered_policy` 的判定顺序（整工具 deny → 参数级 deny → `approval_overrides` → 默认）不变，改后命中的规则 id 仍为 `shell_registry_delete`。
- 规则的 `id` / `description` / `severity` / `action` / `tools` / `match_type` 全部保持原值，只有 `pattern` 的写法变化。

## 根因与修复决策

根因是嵌套量词。`(?:\s[^\n\r;|&]*?)+?` 允许同一段文本被切分成多种「组的重复次数 × 内层惰性长度」组合；当结尾的 `HK(LM|CU|CR|U|CC):` / `Registry::` 始终匹配不上时，引擎必须枚举全部划分方式，回溯量随 token 数呈指数增长。这与输入中 token 的绝对长度关系不大，与空白分隔的片段数量强相关，因此 67 字符的输入就能拖到 2.4 秒。

修复方式是去掉外层重复组，保留内层惰性扫描：

```
re:(?i)(?:^|[\s;&|()])(?:(?:reg\s+delete\b)|(?:(?:Remove-Item|Remove-ItemProperty|\bri\b)\b\s[^;|&]*?(?:HK(?:LM|CU|CR|U|CC):|Registry::)))
```

`\s` + `[^;|&]*?` 已能覆盖原先「多个空白片段」的匹配范围（`[^;|&]` 本身包含空白），所以语义等价，但回溯路径从指数降为单次惰性扫描。

考虑过并拒绝的备选：

1. **内层字符类排除锚点字符**（`[^;|&()]`）：可把多锚点的二次行为也压成线性，但会漏掉 `Remove-Item (Get-Item ...)` 这类带括号的路径形式，判定面收窄。安全规则宁可略慢不可漏判，故不采纳。后续如需根治 O(n²) 残余，需同时补上括号形式的覆盖用例再改。
2. **改用 lexer / 先分词再匹配**：超出单条规则修复的范围，且会把规则 DSL 从正则改成结构化匹配，影响所有内置规则与用户自定义规则的形态，不在本次边界内。
3. **给匹配加超时**：Python 标准库正则无内建超时；用线程或 signal 包裹会引入新的并发与平台差异问题，且掩盖规则本身的写法缺陷。应先修写法。

## 回归证据与适用范围

候选版本：工作区分支 `fix/harness-shell-regex-backtracking`，基于 develop（`b402b7162`）。环境：Linux 6.18.58.1 (WSL2, x86_64)，Python 3.11.16。

**性能**（同一进程内对旧 / 新模式直接 `re.search`，输入 `"Remove-Item " + N 个 "a" + " notregistry"`）：

| N | 旧模式 | 新模式 |
|---|---|---|
| 10 | 0.45 ms | 0.002 ms |
| 16 | 51.72 ms | 0.020 ms |
| 20 | 573.52 ms | 0.012 ms |
| 22 | 2436.47 ms | 0.013 ms |
| 2000 | 未测（超时量级） | 0.31 ms |
| 20000 | 超过 120 s 未返回 | 3.00 ms |

**语义等价**（新旧模式对 12 条命令逐个比对，判定完全一致，0 处差异）：

| 命令 | 预期 | 旧 / 新 |
|---|---|---|
| `reg delete HKLM\Software\Foo /f` | 命中 | ✅ / ✅ |
| `Remove-Item -LiteralPath HKLM:\SOFTWARE\Vendor -Recurse -Force` | 命中 | ✅ / ✅ |
| `Remove-ItemProperty -Path HKLM:\Software\X -Name Y` | 命中 | ✅ / ✅ |
| `ri   'HKCC:\x'` | 命中 | ✅ / ✅ |
| `Remove-Item -Path Registry::HKEY_LOCAL_MACHINE\Software\Foo` | 命中 | ✅ / ✅ |
| `remove-item hklm:\x`（大小写） | 命中 | ✅ / ✅ |
| `Remove-Item .\notes.txt` | 不命中 | ✅ / ✅ |
| `echo hello` | 不命中 | ✅ / ✅ |
| `rm -rf /tmp/x` | 不命中 | ✅ / ✅ |
| `Remove-Item a \| echo HKLM:` | 不命中 | ✅ / ✅ |
| `Remove-Item a; echo HKLM:` | 不命中 | ✅ / ✅ |
| `Remove-Item a && echo HKLM:` | 不命中 | ✅ / ✅ |

**实际入口**：经 `inline_package_command_rules(...)` + `evaluate_tiered_policy(cfg, "powershell", {"command": ...})` 走真实判定路径，上述命中用例均返回 `DENY` 且 `matched` 含 `builtin[shell_registry_delete]`；`Remove-Item .\notes.txt` 返回 `ALLOW`。病态输入经真实路径的耗时：n=2000（4023 字符）10.7 ms，n=500 5.5 ms。

**既有测试**：`tests/unit_tests/harness/security/` 全量 459 项通过；其中 `test_package_command_rules.py` 28 项，新增两条锁住本修复：

- `test_package_registry_delete_rule_variants`：7 条命中写法（`-LiteralPath`、`Remove-ItemProperty`、`ri` 多空格、`Registry::`、大小写混写等）断言 `DENY` 且命中 `shell_registry_delete`；4 条负向（`Remove-Item .\notes.txt` 及 `|` / `;` / `&&` 分隔后带 `HKLM:`）断言 `ALLOW` 且不命中该规则。
- `test_package_registry_delete_rule_long_input_stays_fast`：22 个 token 的病态输入在真实 `evaluate_tiered_policy` 路径上断言 `elapsed_ms < 100`。把 YAML 临时改回旧模式后该用例实测失败（`4142.6 ms for 67 chars`），改回新模式通过，护栏确实能区分两种量级。

**未验证范围**：

- Windows 主机未实测。`_shell_pattern_matches` 在 `sys.platform == "win32"` 时额外加 `re.IGNORECASE`，而模式本身已带 `(?i)`，推测无行为差异，但未在 Windows 上跑过。
- 多线程 / 多进程并发下的表现未测。本次只验证单次判定的耗时。
- 性能护栏取 22 个 token 而非更大规模：仓库未装 `pytest-timeout`，旧模式在 2000 token 上会让会话挂死而不是失败，22 token 已足够区分（旧 2.4 秒 / 新 0.2 ms）。

## 防错模式与资料同步

**可复用模式：内置命令行规则的 `re:` 写法直接决定权限判定的可达性与耗时。**

`resources/builtin_rules.yaml` 的正则吃的是用户可控的命令文本，且在同步路径上执行。三条约束值得写回 `openjiuwen/harness/AGENTS.md`（本次尚未同步，见遗留）：

1. **禁止嵌套量词**：形如 `(?:...*?)+?` / `(?:...*)+` 的组合会在结尾不匹配时指数回溯。修法通常是去掉外层重复，靠内层字符类覆盖同样的范围。
2. **多锚点起点带来 O(n²)**：`(?:^|[\s;&|()])` 在每个起点都重做一次长距离扫描。量级可接受时无需处理，但新增规则必须实测长输入的最坏耗时，而不是只看短样例。
3. **正则编译失败是静默 fail-open**：`toolguard/tool_policy.py::_compiled_shell_regexes` 在 `re.error` 时返回 `[]`（仅有 `logger.warning`），`_shell_pattern_matches` 对空列表做 `any(...)` 即为 `False`。实测把 `shell_registry_delete` 替换为不可编译的模式后，`reg delete HKLM\Software\Foo /f` 返回 `ALLOW`（`matched = tools.powershell`）——一条 CRITICAL / deny 规则写错正则，等于该规则不存在。修改任何 `re:` 规则后，必须用 `evaluate_tiered_policy` 跑一条应命中用例确认真的拦住，不能只看 YAML 是否合法。

另有一条隐性维护点：`permission_engine/approve/ask_presentation.py` 维护规则 id 到中文名的映射（`shell_registry_delete` → 「注册表删除」）。新增或改名规则需同步该表，否则确认框会回退显示英文 id。本次未改 id，无需动作。

资料同步状态：`S_08_security-engine` 与 `openjiuwen/harness/AGENTS.md` 本次均未修改。

## 遗留与后续

1. **兄弟规则有同类二次放大**：同文件 `shell_fs_recursive_or_forced_delete`（ask，第 15 行）在每个锚点位置做两次长距离 lookahead，实测 `"rm" + 32000 个空格` 需 6.89 s（4002 字符 101 ms、8002 字符 390 ms、16002 字符 1.77 s），呈 O(n²)。本次未处理，与本次修复同属「用户可控输入拖慢权限引擎」，建议同一批次跟进。
2. **本次修复的残余 O(n²)**：新模式在「全为锚点且永不命中」的输入上仍有二次行为——`"Remove-Item " × 5000`（60000 字符）约 2.86 s，`× 2000` 约 408 ms。相比指数已是量级改善，但极端输入仍可拖慢。彻底线性化需要按「修复决策」中拒绝的备选 1 处理，代价是覆盖范围变化，需先补用例。
3. **Windows 未验证**：见「回归证据与适用范围」。
4. **文档待同步**：`openjiuwen/harness/AGENTS.md` 的模块地图仍把 `security/` 描述为 `tiered_policy / file_guard / shell_ast`，实际这些顶层文件均为 compatibility shim，真实实现在 `security/permission_engine/`；`S_08_security-engine` 的「关联模块（14 文件）」与「`security/shell_ast.py` 是唯一从命令文本抽路径的途径」同样过期（现为 shim，真实抽取在 `toolguard/shell_ast.py` + `fileguard/path_extract.py` + `fileguard/shell_paths.py`），修订日期仍停在 2026-11-30。本次按「只落文档」的范围未改动，需单独一轮处理。
5. **issue 链接的仓库不同**：本修复的关联 issue 是 `openJiuwen/jiuwenswarm#8311`，而修复落在 `openJiuwen/agent-core`。提交 footer 按 issue 原链接写全，不写成 `Refs: #8311`（在 agent-core 内会指向另一个 issue）。
