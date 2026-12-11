# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Skill Manifest 生成：按 harness 的 Skill 目录约定读取并校验 ``skill_permissions.json``。

目录结构与 ``SKILL.md`` 身份复核属于 harness 约定，因此加载逻辑留在 core；
声明格式校验、规范化与摘要计算由本包 :mod:`.schema` 提供。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .models import (
    SkillManifest,
    SkillTrustLevel,
)
from .schema import (
    SKILL_PERMISSION_FILENAME,
    SkillPermissionValidationError,
    compute_permissions_hash,
    compute_skill_md_hash,
    normalize_skill_permission,
    normalize_skill_risk,
)

logger = logging.getLogger(__name__)


def _read_skill_md_hash(skill_dir: Path) -> str:
    """计算 ``SKILL.md`` 摘要；缺失或读取失败时返回空串（身份复核将失败，fail-closed）。"""
    skill_md = skill_dir / "SKILL.md"
    try:
        return compute_skill_md_hash(skill_md.read_bytes())
    except OSError:
        logger.warning(
            "[skill_authorization] manifest.skill_md_unreadable skill_dir=%s",
            skill_dir,
        )
        return ""


def load_skill_manifest_from_contents(
    *,
    skill_name: str,
    source: str,
    version: str | None,
    trust: SkillTrustLevel | str,
    permission_text: str | None,
    skill_md_hash: str,
) -> SkillManifest:
    """由已读到的技能文件内容生成 ``SkillManifest``。

    与 :func:`load_skill_manifest` 的区别只在于文件的来源：本入口接收内容，
    因此调用方可以经 ``sys_operation`` 读取（本地部署读宿主文件，脑手分离读沙箱
    内的同一份文件），不再隐含"技能文件在宿主上"这一假设。

    ``permission_text`` 为 ``None`` 表示技能没有 ``skill_permissions.json``（空
    overlay 的可识别 Manifest，静默加载、不创建 Grant）；解析或校验失败返回
    ``authorizable=False`` 的 Manifest（fail-closed，不抛异常）。
    """
    trust_level = trust if isinstance(trust, SkillTrustLevel) else SkillTrustLevel(str(trust))

    if permission_text is None:
        empty_overlay: dict[str, object] = {}
        # 以空嵌套声明的摘要占位：裸 {} 不兼容嵌套包装的 schema 校验。
        empty_declaration: dict[str, object] = {"permissions": {}}
        return SkillManifest(
            skill_name=skill_name,
            source=source,
            version=version,
            trust=trust_level,
            permissions_hash=compute_permissions_hash(empty_declaration),
            skill_md_hash=skill_md_hash,
            authorizable=True,
            overlay=empty_overlay,
        )

    # ``SkillPermissionValidationError`` 是 ``ValueError`` 的子类，只捕获父类即可
    # 同时覆盖「声明不合法」与「JSON 解析失败」。
    try:
        raw = json.loads(permission_text)
        permissions_hash = compute_permissions_hash(raw)
        overlay = normalize_skill_permission(raw)
        risk_level, risk_status = normalize_skill_risk(raw)
    except ValueError as exc:
        errors = (
            tuple(exc.errors) if isinstance(exc, SkillPermissionValidationError)
            else (f"skill_permissions.json 解析失败: {exc}",)
        )
        logger.warning(
            "[skill_authorization] manifest.invalid skill=%s source=%s errors=%s",
            skill_name,
            source,
            errors,
        )
        return SkillManifest(
            skill_name=skill_name,
            source=source,
            version=version,
            trust=trust_level,
            permissions_hash="",
            skill_md_hash=skill_md_hash,
            authorizable=False,
            errors=errors,
        )

    return SkillManifest(
        skill_name=skill_name,
        source=source,
        version=version,
        trust=trust_level,
        permissions_hash=permissions_hash,
        skill_md_hash=skill_md_hash,
        authorizable=True,
        risk_level=risk_level,
        risk_status=risk_status,
        overlay=overlay,
    )


def load_skill_manifest(
    skill_dir: str | Path,
    *,
    trust: SkillTrustLevel | str,
    source: str | None = None,
    version: str | None = None,
    skill_name: str | None = None,
) -> SkillManifest | None:
    """从宿主上的 skill 目录加载并校验 ``skill_permissions.json``，生成 ``SkillManifest``。

    ``trust`` 由调用方判定（本模块不做来源可信性判断）；``source`` 缺省为目录
    绝对路径，``skill_name`` 缺省为目录名，``version`` 可空（本地 Skill）。

    文件缺失返回空 overlay 的可识别 Manifest（静默加载，不创建 Grant）；
    校验失败返回 ``authorizable=False`` 的 Manifest（fail-closed，不抛异常）。

    技能文件不在宿主上时（脑手分离）改用 :func:`load_skill_manifest_from_contents`，
    内容经 ``sys_operation`` 读取。
    """
    directory = Path(skill_dir)
    name = (skill_name or "").strip() or directory.name
    resolved_source = (source or "").strip() or str(directory)

    permission_file = directory / SKILL_PERMISSION_FILENAME
    permission_text: str | None = None
    if permission_file.is_file():
        try:
            permission_text = permission_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "[skill_authorization] manifest.parse_failed skill=%s file=%s error=%s",
                name,
                permission_file,
                exc,
            )
            return SkillManifest(
                skill_name=name,
                source=resolved_source,
                version=version,
                trust=trust if isinstance(trust, SkillTrustLevel) else SkillTrustLevel(str(trust)),
                permissions_hash="",
                skill_md_hash=_read_skill_md_hash(directory),
                authorizable=False,
                errors=(f"skill_permissions.json 解析失败: {exc}",),
            )

    return load_skill_manifest_from_contents(
        skill_name=name,
        source=resolved_source,
        version=version,
        trust=trust,
        permission_text=permission_text,
        skill_md_hash=_read_skill_md_hash(directory),
    )

