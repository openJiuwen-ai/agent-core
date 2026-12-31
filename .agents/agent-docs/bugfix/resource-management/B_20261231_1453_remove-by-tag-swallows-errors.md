---
id: B_20261231_1453_remove-by-tag-swallows-errors
title: 按标签删除资源失败时吞掉异常并返回成功
type: B
author: litu
author_email: lijinghang2@huawei.com
modules:
  - resource-management
files:
  - openjiuwen/core/runner/resources_manager/resource_manager.py
  - tests/unit_tests/core/runner/resources_manager/test_resource_manager_remove.py
designs: []
design_note: 恢复资源删除结果如实反映失败的既有契约，不改变公开接口；无独立设计。
---

# 按标签删除资源失败时吞掉异常并返回成功

GitCode Issue #3011，PR #4884（分支 `fix/resource-remove-report-error`）。

## 现象与影响

`ResourceMgr` 的删除入口（如 `remove_prompt`、`remove_workflow`）都汇入 `_inner_remove_resources`。传入 `tag` 时先按标签查出待删资源 id，再逐个执行 `_tag_mgr.remove_resource(remove_id)` 摘除标签、`_dispatch_remove(resource_type, remove_id)` 删除底层资源。修复前，`_dispatch_remove` 抛错时异常被吞掉：

```python
try:
    self._tag_mgr.remove_resource(remove_id)
    self._dispatch_remove(resource_type, remove_id)
except Exception as e:
    if not remove_by_tag:
        error = e
removed_card = self._id_to_card.pop(remove_id, None)
```

`remove_by_tag` 为真时 `error` 保持 `None`，后面按成功处理：

- `tool`、`prompt` 属于 `_ID_RETURN_TYPES`，调用方收到 `Ok(remove_id)`，误以为资源已删除。
- 其他类型在 `_id_to_card` 中有记录时，`pop` 出来的 card 非空，调用方收到 `Ok(removed_card)`；若该 id 没有 card 记录，则因 `if removed_card or not remove_by_tag` 不成立，这一项既不返回 `Ok` 也不返回 `Error`，结果列表比待删资源少。
- 成功分支还会写 `remove resource succeed` 的 INFO 日志，没有 ERROR 日志，线上看不出哪条资源没有删掉。

同时，删除前的标签映射已经被 `_tag_mgr.remove_resource` 摘掉，`_id_to_card` 记录也被无条件 `pop`。底层资源实际没有删掉，却既不在标签索引里也不再被 card 表记录，调用方按原标签重试找不到它，形成无法通过重试自愈的中间态。

## 关联设计与当前契约

无独立设计文档（`designs: []`）。依据 `ResourceMgr` 现有删除契约：按 ID 或按标签删除，底层删除抛出的异常必须通过 `Error` 结果返回调用方并在 ERROR 日志中带上资源 id、类型、标签与 card；按 ID 删除失败后不再保留 `_id_to_card` 记录，这是既有行为，`test_remote_agent` 等调用方依赖它。本修复让按标签删除也遵守“结果如实反映失败”，并让失败后的登记状态可以重试，不新增接口或配置。

## 根因与修复决策

根因有两处：异常赋值被 `if not remove_by_tag` 限制，只有按 ID 删除才记录错误；循环尾部的 card `pop` 与标签摘除都是无条件执行，没有和删除成败绑定。

修复后的 `_inner_remove_resources` 对两种删除方式统一处理异常：

- 任何 `Exception` 都写入局部变量 `error`，后续不再进入成功分支；先写带原始异常的 ERROR 日志，再追加 `Error(error)`，`Error.msg()` 保留调用方需要区分的原始异常对象与类型。
- 按标签删除失败时不 `pop` card，改用 `_id_to_card.get(remove_id)` 保留记录；并把 `_tag_mgr.remove_resource` 的返回值保存为 `removed_tags`，失败时调用 `_tag_mgr.tag_resource(remove_id, removed_tags)` 把摘掉的标签挂回去，使调用方用同一标签重试时能再次查到该资源。失败日志里的 `card` 取保留的记录，便于定位。
- 按 ID 删除失败以及任意删除方式成功时，仍执行 `_id_to_card.pop(remove_id, None)`，保持按 ID 失败后释放记录的既有语义。
- 只有 `error` 为空才写成功 INFO 日志；错误项继续走 `results.append(Error(error))`，同一批中其他 id 的处理不受影响。

没有只把 `if not remove_by_tag` 去掉就结束：第一版只记录异常并保留 card 时，标签映射仍已被摘掉，按标签重试会静默返回空列表、资源永远删不掉；因此失败分支同时回滚标签。也没有把按 ID 删除失败改成保留 card，那会改变既有调用方依赖的行为，本 PR 明确保持按 ID 路径不变。

## 回归证据与适用范围

代码候选为 PR #4884 的提交 `51e2cc4eb`（分支 `fix/resource-remove-report-error`）；本记录与测试注释的随后更新不改动代码。PR 流水线在该代码提交上为 `ci-successful`，机器人复审的“保留 card 却未回滚标签”问题已在同一提交中修复。

本地环境为 Windows 11、Python 3.12.14 虚拟环境。新增用例只构造真实 `ResourceMgr`、`PromptTemplate`、`WorkflowCard`，用 `patch.object(ResourceMgr, "_dispatch_remove", side_effect=RuntimeError("boom"))` 模拟底层删除失败，不依赖外部服务：

| 用例 | 场景 | 观察结果 |
|---|---|---|
| `test_remove_by_tag_reports_error_when_delete_fails` | 注册带标签 `t` 的 prompt，按 `tag="t"` 删除时底层抛 `RuntimeError("boom")` | 返回 1 条结果，`is_err()` 为真，`msg()` 是原始 `RuntimeError` |
| `test_remove_by_id_reports_error_when_delete_fails` | 按 ID 删除 prompt 时底层抛同一异常 | 返回 `Error` 且 `msg()` 为原始 `RuntimeError`；`_id_to_card.get("p-by-id")` 为 `None`，既有行为不变 |
| `test_remove_by_tag_keeps_card_when_delete_fails` | 注册带标签 `t` 的 workflow `w-retry`，首次按标签删除失败后撤掉故障重试 | 首次 `is_err()` 为真且 `_id_to_card.get("w-retry")` 非空；重试返回 1 条 `Ok`，之后 card 记录为 `None`，证明标签已挂回、按标签可再次命中并完成删除 |

执行 `pytest tests/unit_tests/core/runner/resources_manager/test_resource_manager_remove.py -q` 为 3 passed；执行 `pytest tests/unit_tests/core/runner/resources_manager -q` 为 12 passed（含 3 条新增用例与同目录既有 9 条）。把 `resource_manager.py` 换回修复前版本再跑新增用例为 2 failed / 1 passed：两条按标签删除用例失败（首次返回 `Ok` 而非 `Error`；失败后 card 未保留、重试无法命中），按 ID 删除用例在修复前即通过，用于锁定既有行为不被本次修改破坏。

适用范围限 `ResourceMgr._inner_remove_resources` 的同步删除路径。用例只让 `_dispatch_remove` 抛 `RuntimeError`，未覆盖真实注册表在 `remove_*` 内部部分成功后再抛错的副作用、标签回滚 `tag_resource` 自身失败、多个资源 id 混合成功与失败以及并发增删；也未直接断言日志输出，只通过代码路径确认失败不再写成功日志。`tool` 与 `prompt` 共用 `_ID_RETURN_TYPES` 分支，用例只直接覆盖了 prompt 与 workflow 两种类型。

## 防错模式与资料同步

可复用的模式：资源删除等多步操作中，第一步修改辅助索引后第二步失败，必须回滚第一步或保留可重试的一致状态；异常结果和日志要由真实失败驱动，不能依赖与删除方式绑定的条件赋值。本次只把模式记在本记录，未修改模块 AGENTS 或新增 spec。

资料同步：新增本记录并通过 `sync_documents.py --document` 更新 `.agents/agent-docs/` 下的索引。PR 测试文件模块注释原先引用的内部编号在本仓没有对应文档，已改为引用本记录 id。

## 遗留与后续

无已知功能遗留。若后续要覆盖标签回滚自身失败或真实注册表的半删除状态，应在 `ResourceMgr` 模块补充故障注入用例后再调整实现，不在本 PR 扩大范围。
