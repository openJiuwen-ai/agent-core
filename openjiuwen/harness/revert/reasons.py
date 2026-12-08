# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Why (part of) an operation cannot be reverted, in English and Chinese.

Records, plans and the model's list keep the English text. A confirmation shown to a
person reads it in their language with :func:`reason_text`. A reason with fields is a
``str.format`` template; the modules that give a reason format these constants, so a
translation always matches the text it translates.
"""
from __future__ import annotations

import re
from string import Formatter

FINAL_REVERT = "it is a revert; a revert cannot be reverted"
INTERRUPTED = (
    "it was interrupted before its outcome was recorded; what it changed is unknown, so it cannot be reverted safely"
)
ACTS_OUTSIDE = "it acts outside the workspace in a way that cannot be reverted"
NO_REVERT_COMMAND = "no revert command was given for its effect outside the workspace"
NO_SIDE_EFFECT = ("it did not declare its effect outside the workspace (side_effect); only what it changed in the "
                  "workspace and in its listed paths is reverted")
FAILED_CALL_COMMAND = ("the call failed, so its reverse command was not kept; if it created something anyway, "
                       "delete that by hand")
REVERSE_NOT_ONE_LINE = "its reverse command was not one line, so it was not kept"
STILL_RUNNING = "it is still running"
NO_PROCESS_HANDLE = "the background process has no local ownership handle"
MCP_NOT_READ_ONLY = "an MCP tool its server does not mark read-only"
DECLARED_NONE = "declared without effect, but {reason}"
OUTWARD_COMMAND = "`{program}` acts outside the workspace"
GIT_PUSH = "`git push` publishes commits"
PUBLISHES = "`{command}` publishes outside this machine"
WRITING_REQUEST = "`{program}` sends a request that writes"
CRON_UPDATED = "it changed a cron job whose earlier settings were not recorded"
CRON_REMOVED = "it deleted a cron job, which cannot be brought back"
CRON_RUN = "it started a run of a cron job, which cannot be taken back"
CRON_WAKE = "it sent a message into the session, which cannot be taken back"
CRON_UNKNOWN = "it ran the unknown cron action {action}"
ENV_DELETED = "the environment {env} was deleted; recreate it by hand"
NOT_STORED = "the earlier content of {path} was not stored"
NOT_BACKED_UP = "{path} was not backed up: {error}"
LIST_UNREAD_BEFORE = ("the {manager} global package list could not be read before the call, so what the call "
                      "installed, removed or changed with {manager} is unknown and is not reverted")
LIST_UNREAD_AFTER = ("the {manager} global package list could not be read after the call, so what the call "
                     "installed, removed or changed with {manager} is unknown and is not reverted")
PROCESS_UNAVAILABLE = "the worker no longer holds the original process ownership handle"
UNOBSERVED_SUBTREE = "changes inside {path} could not be observed; its contents may still be changed"
TOO_LARGE = "larger than {size} bytes"
TOO_MANY = "more than {count} entries"
UNREADABLE = "cannot back up {path}: {error}"
HOLDS_WORKSPACE = "it holds the workspace"
IN_STORAGE = "it overlaps the revert storage"
IN_SANDBOX = "the workspace runs in a sandbox, outside this machine"
GLOBAL_IN_SANDBOX = ("the call ran in a sandbox, so what it installed, removed or changed there with {managers} "
                     "is not recorded and is not reverted")

_ZH = {
    PROCESS_UNAVAILABLE: "当前 worker 已没有原进程的所有权凭据",
    UNOBSERVED_SUBTREE: "{path} 内的文件改动无法核对，其内容可能仍有改动",
    FINAL_REVERT: "撤销不能再撤",
    INTERRUPTED: "执行中断，改动结果未知，无法安全撤销",
    ACTS_OUTSIDE: "工作区外的效果仍然有效",
    NO_REVERT_COMMAND: "工作区外的改动缺少反向命令",
    NO_SIDE_EFFECT: "调用未声明工作区外的效果（side_effect），只撤销它在工作区和所列路径里的改动",
    FAILED_CALL_COMMAND: "调用失败，没有保留它的反向命令；如果它仍新建了什么，请手动删除",
    REVERSE_NOT_ONE_LINE: "反向命令不是单行命令，没有保留",
    STILL_RUNNING: "仍在执行",
    NO_PROCESS_HANDLE: "后台进程没有本机的所有权凭据",
    PUBLISHES: "{command} 已发布到本机以外",
    MCP_NOT_READ_ONLY: "MCP 服务未将该工具标为只读",
    DECLARED_NONE: "声明为无外部效果，但{reason}",
    OUTWARD_COMMAND: "{program} 的效果发生在工作区外",
    GIT_PUSH: "git push 已发布提交",
    WRITING_REQUEST: "{program} 已发送写入请求",
    CRON_UPDATED: "定时任务的原设置未记录",
    CRON_REMOVED: "已删除的定时任务无法恢复",
    CRON_RUN: "已触发的定时任务无法撤回",
    CRON_WAKE: "已发送的会话消息无法撤回",
    CRON_UNKNOWN: "无法识别定时任务动作 {action}",
    ENV_DELETED: "环境 {env} 已被删除，需要手动重建",
    NOT_STORED: "未备份 {path} 的原内容",
    NOT_BACKED_UP: "未备份 {path}（{error}）",
    LIST_UNREAD_BEFORE: "调用前无法读取 {manager} 的全局包清单，相关包变动无法撤销",
    LIST_UNREAD_AFTER: "调用后无法读取 {manager} 的全局包清单，相关包变动无法撤销",
    TOO_LARGE: "超过 {size} 字节",
    TOO_MANY: "条目数超过 {count}",
    UNREADABLE: "无法备份 {path}：{error}",
    HOLDS_WORKSPACE: "路径包含工作区",
    IN_STORAGE: "路径与撤销存储目录重叠",
    IN_SANDBOX: "工作区位于沙箱内，无法在本机备份",
    GLOBAL_IN_SANDBOX: "调用在沙箱内执行，它用 {managers} 在沙箱里安装、卸载或升级的包没有记录，不会撤销",
}


def _pattern(template: str) -> re.Pattern[str]:
    """What ``template.format(...)`` gives, with one group per field."""
    parts: list[str] = []
    seen: set[str] = set()
    for literal, field, _spec, _conversion in Formatter().parse(template):
        parts.append(re.escape(literal))
        if field:  # A field named twice must hold the same value twice.
            parts.append(f"(?P={field})" if field in seen else f"(?P<{field}>.+)")
            seen.add(field)
    return re.compile("".join(parts), re.DOTALL)


_PATTERNS = [(_pattern(en), zh) for en, zh in _ZH.items()]


def reason_text(reason: str, cn: bool) -> str:
    """``reason`` in Chinese when ``cn``; a reason not known here, and the values in one, stay as they are."""
    if not cn:
        return reason
    for pattern, zh in _PATTERNS:
        match = pattern.fullmatch(reason)
        if match:  # A field may hold a reason itself, e.g. the error of an unread path.
            return zh.format(**{name: reason_text(value, cn) for name, value in match.groupdict().items()})
    return reason
