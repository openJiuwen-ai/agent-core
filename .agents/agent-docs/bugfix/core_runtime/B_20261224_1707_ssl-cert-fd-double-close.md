---
id: B_20261224_1707_ssl-cert-fd-double-close
title: SSL 证书加载在 fdopen 成功后二次关闭文件描述符
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/common/security
files:
  - openjiuwen/core/common/security/ssl_utils.py
  - tests/unit_tests/core/common/security/test_ssl_utils.py
designs: []
design_note: 最小改动修正 fd 所有权归属，无独立设计。
---

# SSL 证书加载在 fdopen 成功后二次关闭文件描述符

## 现象与根因

来源：[AtomGit issue #2932](https://atomgit.com/openJiuwen/agent-core/issues/2932)。

`SslUtils._secure_load_cert` 的 `except Exception` 分支无条件执行
`os.close(fd)`。但 `with os.fdopen(fd, "rb") as f:` 一旦成功，fd 的所有权
已移交文件对象，`with` 退出时 fd 就会被文件对象关闭；此后 `if not ca_pem`
（"file content is empty"）或 `f.read()` 抛出的任何异常进入 except 分支，
再对同一 fd 执行 `os.close` 会抛 `OSError [Errno 9] Bad file descriptor`，
把原始错误掩盖掉（原始错误只剩在 `__context__` 里）。多线程场景下该 fd
编号可能已被系统复用，`os.close` 会误关其他线程正在使用的文件。

根因：except 分支没有区分"fdopen 是否已接管 fd"，把两种所有权状态当成
一种处理。

## 修复与边界

`openjiuwen/core/common/security/ssl_utils.py`：在 try 前引入
`fd_owned_by_file = False`，并在 `os.fdopen` 成功进入 `with` 块后置为
`True`；except 分支仅在 `not fd_owned_by_file`（即 fstat/校验阶段失败、
fdopen 从未接管）时才 `os.close(fd)`。fdopen 成功后的异常一律由文件对象
负责关闭 fd，except 不再插手。

边界：

- `os.open` 失败分支（try 之前）原本就没有 close 逻辑，不受影响。
- `os.fdopen` 自身抛异常时 fd 仍未被接管，`fd_owned_by_file` 保持
  `False`，仍会正确关闭 fd。
- 只改 fd 所有权处理，未重构其余校验逻辑。

## 验证

复现脚本（临时目录，模拟"fdopen 成功但 read 返回空"的截断竞争）：

- 修复前：`RESULT-TYPE: OSError` / `RESULT-MSG: [Errno 9] Bad file descriptor` /
  `IS-EBADF: True`，原始 FrameworkError 被压入 `__context__`。
- 修复后：`RESULT-TYPE: FrameworkError` /
  `RESULT-MSG: [188000] common ssl_context initialization failed, reason: failed to read certificate file` /
  `IS-EBADF: False`。

回归测试（Windows x64，仓库根目录）：

```
PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest \
  tests/unit_tests/core/common/security/test_ssl_utils.py -p no:cacheprovider
# => 4 passed, 2 warnings in 1.86s
```

新增用例均使用 monkeypatch 记录 `os.open`/`os.close` 的 fd 编号（只记录、
转发真实调用），不使用随机 fd 编号触碰测试进程的其他 fd：

- `test_secure_load_cert_post_fdopen_failure_keeps_original_error`：
  fdopen 后异常保留原始错误（`__cause__` 含 "file content is empty"），
  except 未再 close，fd 由文件对象关闭（fstat 报 EBADF 证明无泄漏）。
- `test_secure_load_cert_pre_fdopen_failure_closes_fd`：fdopen 前异常
  （空文件触发大小校验失败）时 fd 仍被关闭且仅一次（`closed == opened`）。

反向验证：临时还原 ssl_utils.py 到未修复版本后，新用例
`test_secure_load_cert_post_fdopen_failure_keeps_original_error` 失败
（`1 failed, 3 passed`），证明用例确实捕获该缺陷；恢复修复后全绿。
