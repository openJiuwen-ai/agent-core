---
id: B_20261202_1123_symphony-first-graph-binding
title: 首次技能图谱构建前的目录绑定
type: B
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules:
- openjiuwen/symphony
files:
- openjiuwen/symphony/inventory.py
- openjiuwen/symphony/observation/service.py
- tests/unit_tests/symphony/test_runtime_config_integration.py
designs: []
design_note: 修复首次绑定前读取图谱快照的文件副作用，并兼容旧版本留下的目录。
---

# 首次技能图谱构建前的目录绑定

[JiuwenSwarm #7412](https://gitcode.com/openJiuwen/jiuwenswarm/issues/7412) 报告 Windows 0.2.10 的模型连通性测试通过后，技能图谱构建因产物目录无法绑定而失败。

读取未发布图谱的快照时，版本查询会创建图谱目录及发布锁，随后报告图谱尚未发布。首次构建要求先绑定目录和技能集合，因此把这些残留识别为未绑定的产物。发布前先读快照可在临时工作区复现两条报错。

观测服务改用只读发布指针查找静态版本。首次绑定时允许空图谱目录，或仅含单链接、零字节普通发布锁文件的图谱目录。会在既有绑定锁下重新检查目录内容，带未知工件或链接的目录仍拒绝绑定。检查遗留图目录时，沿用运行时产物目录对普通 `.DS_Store` 文件的处理。目录在列出后消失意味着没有待接管的图工件，状态查询和首次绑定可继续。真实的权限和 I/O 错误继续交给调用方，Swarm 升级可在下次启动重试。旧图谱内容继续由宿主的升级逻辑校验和导入。

回归覆盖全量和增量首次构建、空目录和发布锁残留、已发布快照读取，以及拒绝未知产物和异常锁文件。新增用例在基线 `57ee93807` 上能重现快照写入目录和残留无法绑定。检视回归另外覆盖普通 `.DS_Store` 与空发布锁共存、目录在读取时消失，以及权限错误仍能被调用方识别。Windows 安装包原地升级仍需在依赖更新后验证。
