---
id: B_20261209_0222_revert-storage-and-unreadable-scans
title: 撤销存储与扫描：备份副本他人可读、一个不可进入的目录让之后所有调用被跳过
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/objects.py
  - openjiuwen/harness/revert/workspace.py
  - openjiuwen/harness/revert/manifest.py
  - openjiuwen/harness/revert/lock.py
  - openjiuwen/harness/revert/external.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_storage_and_scan.py
  - tests/unit_tests/harness/revert/test_revert_host.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销存储与扫描 修复记录

本文用到的词：
- **存储目录**：`storage_dir`，撤销数据所在的目录，缺省 `~/.openjiuwen/revert`。里面有 `revert.db`（记录）、
  `objects/`（文件副本）、`locks/`（工作区锁文件）。
- **副本**：扫描时为工作区文件和声明的外部路径存的内容，按 sha256 命名，撤销时写回。
- **扫描**：每次可能有改动的调用前后各读一遍工作区，两次结果之差是这次调用的改动。
- **stat 缓存**：上次扫描记下的大小、修改时间等；没变的文件直接沿用上次的摘要，不再读内容。

贯穿全文的例子：项目 `shop/` 里有 `.env`（内容 `TOKEN=secret`）和目录 `private/`。模型依次调用：

| 编号 | 调用 |
|---|---|
| #1 | `printf x > .env` |
| #2 | `chmod 600 private`（去掉了目录的进入权限） |
| #3 | `printf x > other.txt` |
| #4 | `chmod 700 private` |

## 现象与影响

修复前：

- **#1 的副本别人能读**：`.env` 改前的内容存成 `objects/…` 下一个 0444 的文件，存储目录按默认 umask 建成 0755，`revert.db` 是 0644。
  同一台机器上的其他用户能读到 `TOKEN=secret`。
- **#2 之后的调用全被跳过**：扫描对 `private/` 里的条目取 `lstat` 时报 `PermissionError`，扫描失败，#3、#4 记不下意图，
  被当作"记录失败"跳过，没有执行（日志 `cannot record the intent of bash; the call is skipped`）。用来修复的 #4 也执行不了，只能人去终端里改。
- 其他同类问题：
  - 扫描时目录或链接刚好被删掉，`lstat`/`readlink` 报 `FileNotFoundError`，同样让这次调用被跳过。
  - Linux 上名字不是 UTF-8 的文件，记录里存不下（`model_dump_json` 报错），这条记录丢失。
  - 声明的外部路径在一个不能进入的目录下时，判断它是不是链接就报 `PermissionError`，调用被跳过，原因写得像是记录出错。
  - 文件被改写后又把修改时间设回原值（`touch -r`、`cp -p`），大小不变时 stat 缓存认为没变，改动漏记。
  - 一个文件克隆失败（例如在另一个卷上）后，之后所有文件都改为复制，超过 `file_size_cap` 的不再存副本，撤销时写不回。
  - macOS 上软链接的权限随建链时的 umask 变化，撤销重建的链接权限和原来不同，被判为没撤好。
  - 缺省存储目录没有解析链接；家目录是链接时，"存储目录不能在工作区里"的检查可能被绕过。
  - Windows 上：副本是只读文件，删除会话时删不掉；没有跨进程的工作区锁。
  - 锁文件打不开（如 `locks` 位置被一个文件占了）时直接抛异常；加锁出错时一律说"另一个进程在用"。

## 关联设计与当前契约

S_20 不变量 10 写工作区锁，11 写存储在工作区外，27 写扫描无法读取目录时的处理（只覆盖了 `chmod 000` 这类连列目录都不行的情况）。
设计 §5.5 数据位置表写了副本路径，没写权限。本次修订 S_20 不变量 10、11、27 与数据表，设计 D-12、§5.5，F 文档实施演进。

## 根因与修复决策

**存储只给本用户**（#1）。副本是改前文件的完整内容，可能是密钥。`objects.make_private_dir` 建目录时给 0700（缺的上级目录也一样）；
存储目录、`objects/`、`locks/` 都这样建，`objects/` 与 `locks/` 是撤销自己的目录，旧版本建成 0755 的也改回 0700。
副本改为 0400，`revert.db` 先以 0600 建好再交给 SQLite（SQLite 给日志文件同样的权限），旧库改为 0600。
宿主自己给的存储目录如果已存在，不改它的权限：里面的 `objects/`、`locks/` 和 `revert.db` 已经只给本用户。

**扫描读不了的目录按"读不了"记，不再让调用失败**（#2–#4）。扫描逐个目录读取，先把一个目录的结果收进临时清单，整个目录读完才合并。
读某个条目时报权限错误或其他 `OSError`，或者目录里有名字不是 UTF-8 的条目，就把这个目录记进 `unreadable_dirs`，不记录、不进入它里面的任何东西；
它自己的条目（类型、权限）由上一级目录记录。这与不变量 27 对 `chmod 000` 目录的处理一致：读不到的内容不推断为删除；
调用前后跨越可读边界时，撤销单列出"其中的改动无法核对"。条目在扫描过程中消失（`FileNotFoundError`）时跳过这一个。

例子里：#2 记录 `private` 的权限 0755 → 0600，可撤；#3 照常执行并记录 `other.txt`；#4 记录权限改回，并列出 `private` 里的改动无法核对。
撤销 #2 时 #4 被连带，两次权限都恢复，`private` 回到 0755。

**其余**：

- 声明的外部路径：判断是不是链接时出错就当作不是链接，接着备份；备份读不了时照常写明原因（`could not read …`），调用照常执行。
- stat 缓存比较 ctime（inode 最后变化的时间，工具无法设回）。清单条目多存一个 `ctime_ns`，旧记录没有它时为 0，第一次扫描重新读内容。
- 克隆失败只在文件系统根本不支持（`ENOTSUP`、`EOPNOTSUPP`、`ENOSYS`、`ENOTTY`）时停用；跨卷（`EXDEV`）等只影响这一个文件。
- 比较软链接时不看权限位：Linux 上链接一律 0777，macOS 上取决于建链时的 umask，都不影响通过链接访问。
- 缺省存储目录同样解析链接。
- 工作区锁改用依赖里已有的 `portalocker`：POSIX 上仍是 `flock`，Windows 上有了跨进程锁。锁被别的进程持有时原因不变；
  锁文件打不开或加锁出错时，原因写 `the workspace lock file … could not be opened/locked: …`，本轮照常运行、不记录（同"被占用"的处理）。
- 删除会话时删除副本目录：Windows 上先去掉只读标志再删。

考虑过但没有采用：

- 存储目录已存在时一律改成 0700：宿主可能把它放在自己管理的目录里，改权限超出撤销的职责；里面的内容已经单独保护。
- 读不了的条目单独跳过、其余照常记录：跳过的东西被删除时撤销无从得知；整个目录记为读不了，跨越边界时会列出无法核对。
- 名字不是 UTF-8 的条目改用字节存储：要改记录、撤销单和宿主界面里所有路径的类型，代价远大于这类文件的出现频率。
- 每个副本写完 `fsync`：首次扫描大工作区时每个文件一次 `fsync`，太慢；SQLite 自己保证记录的持久性。见"遗留与后续"。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-revert-pr` 上本次的修复与测试提交。swarm 无需改动（它给的存储目录 `<user_workspace>/tool-revert` 里的内容随之变为只给本用户）。

单元测试（新增 `test_revert_storage_and_scan.py`，13 项）：

- 一轮之后存储目录、`objects/`、`locks/` 为 0700，`revert.db` 为 0600，副本为 0400；旧版本建成 0755 的目录改回 0700；缺省存储目录解析链接。
- 例子里的四次调用：#3 照常执行，四次都有结果；撤销 #3 删除 `other.txt`；撤销 #2 连带 #4，两个权限动作，目录回到原权限。
- 扫描中消失的目录、链接和文件被跳过；有非 UTF-8 名字的目录记为读不了，里面的文件不记录；改写后设回修改时间能被发现；
  链接比较不看权限；旧的 7 项清单条目可读；跨卷克隆失败不停用克隆、文件系统不支持时停用；只读副本去掉只读标志后能删；
  锁文件建不了时返回原因；不能进入的目录下的外部路径不报错。
- 修改的旧测试：`test_revert_host.py` 去掉模拟"没有文件锁"的参数（Windows 现在也有跨进程锁）。
- 修复前的代码上 13 项全部失败（其中权限一项正是现象里的"调用被跳过"）。

撤销模块、rail 事件路由与工具注解测试共 231 项通过。

## 防错模式与资料同步

- 存密钥副本的地方默认只给本用户；扫描遇到读不了的东西要记下"读不了"，不能让被记录的调用失败。
- 已同步：S_20 不变量 10、11、27 与数据表；设计 D-12、§5.5、§10；`F_20261130_0350_tool-undo` 实施演进。

## 遗留与后续

- 副本写完不 `fsync`，断电后可能有内容不完整的副本，撤销时写回错误内容。
- 副本没有回收：每个会话各存一份，只在删除会话时整体删除。
- 两个存储目录不同的管理器互相看不到对方的锁，可能同时记录同一个工作区。
- 在 Windows 上未实际运行验证（锁、只读副本的删除按 `portalocker` 与 `shutil` 的文档实现）。
