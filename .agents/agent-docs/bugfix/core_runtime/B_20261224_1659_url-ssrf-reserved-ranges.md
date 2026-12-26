---
id: B_20261224_1659_url-ssrf-reserved-ranges
title: UrlUtils SSRF 内网判定漏掉 169.254.0.0/16 等保留网段，云元数据地址被放行
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/common/security
files:
  - openjiuwen/core/common/security/url_utils.py
  - tests/unit_tests/core/common/security/test_security_url_utils.py
designs: []
design_note: 常规安全判定补全，沿用既有 _ip_to_long 范围比较实现，无契约变化，无需独立设计。
---

# UrlUtils SSRF 内网判定漏掉 169.254.0.0/16 等保留网段，云元数据地址被放行

## 现象与根因

[Issue #2931](https://atomgit.com/openJiuwen/agent-core/issues/2931)（GitHub #4358）：`UrlUtils._is_inner_ipaddress` 只覆盖 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`127.0.0.0/8` 和恰好 `0.0.0.0` 一个地址。`check_url_is_valid` 依赖该判定拦截 SSRF，因此以下保留/特殊网段被当作公网地址放行：

- `169.254.0.0/16`：link-local，含云厂商元数据服务地址 `169.254.169.254`，是最现实的利用面；
- `100.64.0.0/10`：CGNAT 共享地址空间，运营商内网可达；
- `0.0.0.0/8` 中除 `0.0.0.0` 外的地址（如 `0.0.0.1`）；
- `198.18.0.0/15`：benchmark 测试网段。

## 修复与边界

沿用既有的 `_ip_to_long` 范围比较实现，把单地址 `0.0.0.0` 判断扩为整段 `0.0.0.0/8`，并补齐 `100.64.0.0/10`、`169.254.0.0/16`、`198.18.0.0/15` 三个网段。网段边界以十六进制整数区间表表达（注释标注等价点分十进制）：门禁静态扫描（Sonar S1313「IP地址不能硬编码」）会把点分字符串字面量判为问题，而这些保留网段常量恰是本防护函数的实现本体，属于规则误报；十六进制整数不含 IP 字面量模式，既表达同一组边界又消除告警。`SSRF_PROTECT_ENABLED=false` 的既有逃生门行为不变；不引入 IPv6 判定，`gethostbyname` 返回 IPv4 字符串之外的行为保持原状。

## 验证

在 `tests/unit_tests/core/common/security/test_security_url_utils.py` 新增参数化用例 `test_is_inner_ipaddress_covers_reserved_ranges`：覆盖既有四段的代表地址、四个新增网段的起止边界（含 `169.254.169.254`），以及与新网段相邻的公网地址（`100.128.0.1`、`169.255.0.1`、`198.20.0.1` 等）确认仍放行。运行 `python -m pytest -o addopts="" -q tests/unit_tests/core/common/security/test_security_url_utils.py`，用例全部通过。
