---
id: B_20261209_0940_revert-install-sources
title: 撤销重装旧版本时没有沿用原调用的包源
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/dependencies.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/models.py
  - tests/unit_tests/harness/revert/test_revert_install_sources.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销沿用原调用包源 修复记录

本文用到的词：
- **包源选项**：`pip install` 用来指定从哪里取包的参数：`--no-index`（不查索引）、`--index-url`/`-i`、`--extra-index-url`、
  `--find-links`/`-f`（本地目录或网页）、`--trusted-host`。
- **按包恢复**：虚拟环境撤销时只把这次调用改过的包装回调用前版本、卸载调用新装的，其余包不动（S_20 不变量 14）。

例子（2026-12-09 WorkSwarm 实测）：工作区里的 `.venv` 有 foo 1.0。智能体执行
`.venv/bin/python -m pip install --no-index --find-links ./wheels foo==1.1`，下一轮又从同一目录装了 bar 2.0。只撤第一次调用。

## 现象与影响

撤销执行的是 `.venv/bin/python -m pip install foo==1.0`，没有 `--no-index --find-links`，pip 去默认索引找，
报 `Could not find a version that satisfies the requirement foo==1.0 (from versions: none)`。动作失败，撤销单为部分完成，
磁盘上仍是 foo 1.1 和 bar 2.0。离线环境、内网镜像或本地 wheel 目录安装的包都会这样。全局 pip（不在工作区虚拟环境里的 pip）生成的撤销命令同样不带这些选项。

## 根因与修复决策

记录调用时只存了包清单，没有存装包的来源；重装旧版本的命令只有包名和版本。

修复：shell 调用记录时从命令里读出 `pip install`、`python -m pip install`、`uv pip install` 的包源选项，存进
`OperationRecord.install_sources`（`dependencies.pip_source_options`）。按包恢复虚拟环境、生成全局 pip 的撤销命令时，把它们放在安装命令里再传一次。
例子中撤销执行 `.venv/bin/python -m pip install --no-index --find-links <工作区>/wheels foo==1.0`，foo 回到 1.0，bar 2.0 保留。

- **相对路径改成绝对路径**。撤销在环境目录里执行 pip，不在原调用的目录；`./wheels` 按调用的执行目录（`OperationRecord.cwd` 的同一算法）
  转成绝对路径，命令里装包前的 `cd <目录>` 也跟着算。执行目录未知（`workdir` 不是目录、`cd -`、`cd $X` 这类）时丢掉相对的本地目录，网址和绝对路径照留。
- **只留取包来源，不留其他安装参数**。`--upgrade`、`--no-deps`、`--pre` 等改变的是装哪些包、装什么版本；撤销装的是确切的旧版本，不需要它们。
- **一条命令里多次 `pip install` 的选项合并去重**。同一调用的包源记在一起，撤销时一起传。
- 旧版本在原来源里确实没有时，动作照旧失败，错误信息里的命令带着 `--find-links <目录>`，说明去哪里找过；补齐后对同一操作重新撤销即可完成。

**不覆盖**：写在 requirements 文件里的 `--find-links`、pip 配置文件或 `PIP_INDEX_URL` 这类环境变量给的来源；npm 的 `--registry`。
这些情况仍按默认来源重装，失败时报错、操作保持可重试。

## 回归验证

`tests/unit_tests/harness/revert/test_revert_install_sources.py`，用一个只认 `--find-links` 目录的假 pip：

- 例子原样：撤 foo 升级后 foo 为 1.0、bar 2.0 保留、撤销单 `COMPLETED`；
- 目录里没有旧版本：撤销单 `PARTIAL`，错误带 `--find-links <绝对目录>`；放入旧版本后重撤完成；
- 选项解析：`=` 与分开写、`-fDIR`、`cd` 后的相对目录、执行目录未知、多次安装去重、`pip download` 不算；
- 全局 pip 的撤销命令带上这些选项。

把 `manager.py` 换回修复前的版本，两条端到端用例以实测里的同一条报错失败。撤销测试目录（`tests/unit_tests/harness/revert/`）全部 257 个用例通过。
