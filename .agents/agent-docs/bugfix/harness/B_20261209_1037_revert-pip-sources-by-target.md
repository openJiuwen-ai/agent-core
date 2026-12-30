---
id: B_20261209_1037_revert-pip-sources-by-target
title: pip 自身选项写在 install 前时包源丢失，一条命令装两个环境时包源混用
type: B
author: Song Haoran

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

# 包源按安装目标记录 修复记录

本文用到的词：
- **包源**：`pip install` 上说明包从哪里来的选项，如 `--no-index --find-links ./wheels`。撤销时重装旧版本要带上它们，
  否则离线安装的包找不回来（`B_20261209_0940_revert-install-sources`）。
- **安装目标**：一次 pip 安装装进哪个环境。命令里写成 `.venv/bin/pip`、`other/.venv/bin/python -m pip`、`pip3` 等。

例子（2026-12-09 检视发现）：工作区里有 `.venv` 和 `other/.venv`，离线安装：
`.venv/bin/python -m pip install --no-index -f ./wheels foo==1.1 && other/.venv/bin/python -m pip install --no-index -f ./other-wheels bar==2.1`。

## 现象与影响

1. 包源只在 `install` 紧跟程序时才认得。`pip -q install --no-index -f wheels foo`、`python3 -I -m pip install …`、`uv -q pip install …`
   这类先写 pip、python、uv 自己选项的命令，包源一个都没记下，离线环境里撤销重装旧版本失败。
   同样的写法也不被认作全局 pip 安装（这是修复前就有的问题）：全局装的包没有记录，也不会撤销。
2. 一条命令里的所有包源合成一份，每个环境重装时都带上全部。例子撤销时 `.venv` 的命令带了两个 `--find-links`，
   pip 只认最后一个，于是到 `other-wheels` 里找 `foo==1.0`，失败。

## 根因与修复决策

- 识别 pip 命令时只看紧跟程序的词。修复：先跳过 python（到 `-m pip` 为止）、uv、pip 写在子命令前的选项，带值的选项连值一起跳过，
  再看子命令。包源读取和全局 pip 识别共用这一步（`_pip_argv`）。`python -c …`、`python -m pipx …` 不算。
- 包源只记一份列表。修复：`OperationRecord.pip_sources` 按安装目标记录，键为：
  - `--python` 指定的解释器（uv 也认 `-p`）；
  - 否则命令里写的程序：带路径的按执行目录转为绝对路径（目录未知时不记），只有名字的记规范化后的程序名，如 `pip3`、`python3`；`uv pip` 不带 `--python` 记 `uv`。

  没有包源的安装也记一条空列表。重装时：
  - 工作区里的环境取键在该环境目录下的那些（比较路径本身，以及解释器所在目录的真实路径，因为虚拟环境的 python 常是指向基础解释器的链接）；
    一个也没有时，取只写了程序名的那些（例如激活环境后的 `pip install`、在项目里运行的 `uv pip install`）。
  - 全局 pip 取它在命令里那种写法对应的键，例如 `pip:pip3` 取键 `pip3` 的包源。同一程序有多种写法时合并。

  例子修复后：`.venv` 只带 `-f <ws>/wheels`，`other/.venv` 只带 `-f <ws>/other-wheels`，两个环境都装回旧版本。

字段由 `install_sources`（列表）改名为 `pip_sources`（按目标的字典）。旧记录里的列表在读取时被忽略：这些记录重装时不再带包源，
与 `B_20261209_0940` 之前相同。该字段只在今天的提交里出现过，没有发布。

**没选的方案**：保留一份列表、只修正选项识别。一条命令装多个环境不常见，但包源混用时撤销会失败，且结果取决于选项顺序，难以排查。

**仍不覆盖**：requirements 文件、pip 配置文件和环境变量里的包源；`uv --directory` 改变的执行目录（相对路径仍按命令所在目录计算）。

## 回归验证

`tests/unit_tests/harness/revert/test_revert_install_sources.py`：
- 例子的离线集成用例：两个环境各从自己的 wheels 目录装回旧版本，结果完全完成；
- `pip -q`、`pip --cache-dir … --trusted-host …`、`python3 -I -X utf8 -m pip --disable-pip-version-check`、`uv -q pip install --python …`、
  `pip --python …` 的包源和安装目标；
- 按环境取包源：按路径匹配、只按程序名时回退、按路径记过但没有包源时不回退；全局 pip 只取自己那条命令的包源；
- `pip -q install`、`python3 -I -m pip … install` 被认作全局安装，`python3 -c`、`python3 -m pipx`、`pip -q download` 不算。

用修复前的代码运行，离线集成用例失败（到另一个目录找 `foo==1.0`），两种带选项的全局安装没有被识别。撤销测试目录（`tests/unit_tests/harness/revert/`）全部 315 个用例通过。
