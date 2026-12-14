---
id: B_20261214_2323_fix_bare_except_and_mutable_defaults
title: 修复 common/utils 及示例中的 bare except 与 mutable default 陷阱
type: B
author: zhangzj
author_email: zhangzhijun9@huawei.com
modules:
  - common/utils
files:
  - openjiuwen/core/common/utils/schema_utils.py
  - examples/MANGO/textgrad/model.py
  - examples/MANGO/textgrad/tasks/multimodal/mathvista.py
  - examples/MANGO/mango_benchmark/math.py
  - tests/system_tests/runner/test_runner.py
designs: []
design_note: 本次修复为代码质量与可维护性修复，未涉及接口契约或设计方案变更。
---

# 修复 common/utils 及示例中的 bare except 与 mutable default 陷阱

## 现象与影响

在代码质量扫描中发现 `agent-core` 仓库存在以下问题：

1. `openjiuwen/core/common/utils/schema_utils.py` 第 112 行使用 `except:` 捕获所有异常，会意外吞掉 `KeyboardInterrupt`、`SystemExit` 等控制流异常。
2. `examples/MANGO/textgrad/model.py` 中 `forward` / `async_forward` 使用 `memory=[]` 作为默认参数，存在函数调用间共享列表的风险。
3. 示例与测试代码中多处 `except:` 属于同样的反模式。

这些问题不会导致当前功能失败，但会隐藏真实的控制流异常或引入状态污染风险。

## 关联设计与当前契约

无独立设计方案。本次修复遵循 Python 官方推荐做法：

- 用 `except Exception:` 替代 `except:`，避免吞掉 `BaseException` 子类中的控制流异常。
- 用 `memory=None` + 函数内判断初始化替代 `memory=[]`，消除 mutable default argument 陷阱。

## 根因与修复决策

| 位置 | 根因 | 修复方式 |
|---|---|---|
| `schema_utils.py:112` | bare except 隐藏控制流异常 | `except Exception:` |
| `textgrad/model.py:43,55` | mutable default list | `memory=None`，函数内初始化空列表 |
| `mathvista.py` 6 处 | bare except | `except Exception:` |
| `math.py` 7 处 | bare except | `except Exception:` |
| `test_runner.py:353` | bare except | `except Exception:` |

备选方案：保持现状。拒绝原因：`bare except` 和 `mutable default` 是明确的 Python 反模式，修复成本低、收益明确。

## 回归证据与适用范围

- 使用 `python -m compileall -q` 对修改文件进行语法检查，全部通过。
- 修复不涉及公共 API、配置或运行时行为变化，仅提升异常处理精确性和函数默认参数安全性。
- 未运行完整测试套件（环境未配置 uv/依赖）。

## 防错模式与资料同步

- 所属模块 AGENTS.md 已强调避免吞掉异常、避免全局可变状态。本次修复与该规则一致。
- 无需同步 spec 或 feature，因未改变公共契约。

## 遗留与后续

- 仓库中可能仍存在其他 `except Exception:` 过宽的问题，建议后续逐步审计。
- 未引入新的 lint 或静态检查配置。
