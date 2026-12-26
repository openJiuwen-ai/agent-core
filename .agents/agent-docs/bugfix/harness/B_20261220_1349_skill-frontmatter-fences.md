---
id: B_20261220_1349_skill-frontmatter-fences
title: 已安装的Skill在Harness校验或目录展示中丢失元数据
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/skills/mount.py
- openjiuwen/harness/rails/skills/skill_use_rail.py
- tests/unit_tests/harness/test_skill_mount.py
designs: []
design_note: 修正Harness读取现有SKILL.md格式时的边界判断，沿用安装、校验和目录读取契约。
---

# 已安装的Skill在Harness校验或目录展示中丢失元数据

## 现象与根因

[#2842](https://atomgit.com/openJiuwen/agent-core/issues/2842)中，安装器以UTF-8-sig读取声明名称，保留源文件字节。Harness要求文本直接以三个连字符开头，遇到文件首的BOM就把有效头部当成缺失。[#2843](https://atomgit.com/openJiuwen/agent-core/issues/2843)中，按子串切分又会把描述里的三个连字符当作结束标记，导致描述截断或带引号的YAML解析失败。

## 处理与边界

共享读取入口识别可选的文件首BOM，只用独立、顶格的分隔行划分YAML与正文，保留缩进多行值和正文中的分隔符。目录扫描在首批64行没有读到结束标记时，使用相同的起始行规则决定是否继续读取。必需技能的校验仍由宿主文件系统提供内容，读取上限不变。没有改写源文件，也没有忽略非法YAML。

## 复验

在develop@48c89e7e上运行6个新增场景，修复前均失败。修复后在Windows、Python 3.11.14上运行挂载、技能目录、相关Rail、协商技能及团队技能测试，191项通过，2项因本机不具备符号链接权限跳过。另将两个本地Skill的原件、带BOM副本、描述含三个连字符的副本以及同时具备两种输入的副本依次交给CLI与Provider安装，再检查必需技能校验和本地、挂载两种目录展示，8组均通过。

独立安装器测试在Windows的原版和候选均有6项受Unix执行位或符号链接权限影响，7项通过。同一组安装器源码及测试在Ubuntu、Python 3.12.3上13项通过。未运行全仓系统测试。
