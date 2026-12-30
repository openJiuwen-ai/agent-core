# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import asyncio
from typing import Dict, Optional, Union, List

from pathlib import Path
import yaml
from pydantic import BaseModel


def parse_include_tools(yaml_data: Optional[dict]) -> List[str]:
    """Parse ``metadata.include_tools`` from a SKILL.md front matter mapping.

    The single shared parser for every Skill production path (SkillManager
    and SkillUseRail alike), so both construct Skills with the same
    include_tools contract. Accepts a space or comma separated string or a
    list of names; unknown shapes yield an empty list — a skill without the
    field declares no gated tools.
    """
    if not isinstance(yaml_data, dict):
        return []
    metadata = yaml_data.get("metadata")
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get("include_tools")
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.replace(",", " ").replace(";", " ").split()
    elif isinstance(raw, (list, tuple)):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.extend(item.replace(",", " ").replace(";", " ").split())
    else:
        return []
    return [part for part in (str(p).strip() for p in parts) if part]



class Skill(BaseModel):
    """Represents a skill with its metadata.

    Attributes:
        name: The name of the skill.
        description: The description of the skill.
        directory: The directory path where the skill is located.
        include_tools: Tool names declared in the SKILL.md front matter under
            ``metadata.include_tools`` (space or comma separated). Skill-gated
            tool disclosure (SkillUseRail) resolves these names to concrete
            tools when the skill is activated.
    """
    name: str
    description: str = None
    directory: Path
    include_tools: List[str] = []

    def asdict(self, include_directory: bool = True):
        skill_dict = {
            'name': self.name,
            'description': self.description,
            'include_tools': list(self.include_tools or []),
        }
        if (include_directory):
            skill_dict['directory'] = str(self.directory)
        return skill_dict

    def __str__(self):
        return f"Skill: {self.name}\nDescription: {self.description}\nDirectory: {self.directory}"

    def __repr__(self):
        return (f"[Skill: {self.name} / Description: {self.description[:min(len(self.description), 30)] + '...'} "
                f"/ Directory: {self.directory}]")


class SkillManager:
    """Manages skill registration and retrieval.

    This class maintains a registry of skills and provides methods to register,
    unregister, and query skills. Skills are loaded from YAML files containing
    metadata such as name and description.
    """

    def __init__(
            self,
            sys_operation_id: str
    ):
        """Initialize the skill registry.

        Args:
            env: The environment type, either "local" or "sandbox". Defaults to "sandbox".
        """
        self._registry: Dict[str, Skill] = {}
        self._sys_operation_id = sys_operation_id
        self.description = ""

    def set_sys_operation_id(self, sys_operation_id: str) -> None:
        self._sys_operation_id = sys_operation_id

    async def _load_yaml(self, path: Path, session_id: str):
        from openjiuwen.core.runner.runner import Runner
        sys_operation = Runner.resource_mgr.get_sys_operation(self._sys_operation_id)

        result = await sys_operation.fs().read_file(str(path), mode="text", encoding="utf-8")

        if result.code != 0:
            raise FileNotFoundError(result.message)

        content = result.data.content if result.data is not None else None
        if content is None:
            raise FileNotFoundError(f"read_file is None：{path}")

        text = content if isinstance(content, str) else str(content)

        if text.startswith("---"):
            _, yaml_block, body = text.split("---", 2)
            return yaml.safe_load(yaml_block), body.lstrip()
        return None, text

    async def _load_description(self, path: Path, session_id: str) -> str:
        """Load the description from a skill file's YAML front matter.

        Args:
            path: The path to the skill file (typically Skill.md).
            session_id: The session ID for file operations.

        Returns:
            The description string from the YAML front matter.

        Raises:
            KeyError: If the file does not contain a description field in the YAML front matter.
        """
        self.description = ""
        yaml_data, _ = await self._load_yaml(path, session_id)
        if yaml_data is None or "description" not in yaml_data:
            raise KeyError("Skill.md file does not contain a description field")
        return yaml_data['description']

    async def _create_skill_from_path(self, path: Path, session_id: str) -> Optional[Skill]:
        """Create a Skill object from a file path.

        Args:
            path: The path to the skill directory or file.
            session_id: The session ID for file operations.

        Returns:
            A Skill object if the description is successfully loaded;
            ``None`` when the front matter carries ``description:`` with an
            empty/null value — the skill is skipped, matching the legacy
            ``_load_description`` + ``is not None`` semantics.

        Raises:
            KeyError: If the front matter has no description key (same
                contract as ``_load_description``).
        """
        self.description = ""
        yaml_data, _ = await self._load_yaml(path, session_id)
        if yaml_data is None or "description" not in yaml_data:
            raise KeyError("Skill.md file does not contain a description field")
        description = yaml_data["description"]
        if description is None:
            # ``description:`` present but empty: skip the skill rather than
            # feeding None into the str-typed field (ValidationError).
            return None
        skill_dir = path.parent
        # include_tools uses the shared parser so this production path
        # agrees with SkillUseRail's on what a Skill carries.
        return Skill(
            name=skill_dir.name,
            description=description,
            directory=skill_dir,
            include_tools=parse_include_tools(yaml_data),
        )

    @staticmethod
    def _find_skill_md(file_items) -> tuple[bool, Optional[str]]:
        """Return (found, path) for the first skill.md entry in file_items."""
        for f in file_items:
            if f.name.lower() == "skill.md":
                return True, f.path
        return False, None

    async def _add_to_registry(self, skill: Skill, overwrite: bool) -> None:
        """Add a skill to the registry, raising ValueError on duplicate when overwrite is False."""
        if (not overwrite) and (skill.name in self._registry):
            raise ValueError(f"Skill already exists: {skill.name}")
        self._registry[skill.name] = skill

    @staticmethod
    def _local_scan_root(root: Path, local_cwd: Path) -> Path:
        """Match LocalFsOperation's lexical normalization before it follows symlinks."""
        import os

        joined = root if root.is_absolute() else local_cwd / root
        return Path(os.path.normpath(str(joined))) if joined.is_absolute() else root

    def _resolve_logical_skill_dir(self, dir_path: str, fallback_dir: Path, local_cwd: Optional[Path]) -> Path:
        """Keep the registration path even when the filesystem lists a resolved SKILL.md."""
        import os
        from pathlib import PurePosixPath, PureWindowsPath

        if local_cwd is not None:
            logical_dir = self._local_scan_root(Path(dir_path), local_cwd)
            valid = logical_dir.is_absolute() and logical_dir.name not in ("", ".", "..")
            return logical_dir if valid else fallback_dir

        # Only the gateway can resolve parent traversal across remote symlinks.
        slash_path = dir_path.replace("\\", "/")
        win_path = PureWindowsPath(dir_path)
        if win_path.drive:
            leaf = win_path.name
            is_abs = bool(win_path.root)
        else:
            leaf = PurePosixPath(slash_path).name
            is_abs = slash_path.startswith("/")
        has_unresolved_parent = ".." in slash_path.split("/") or leaf in ("", ".")
        matches_relative_fallback = not is_abs and fallback_dir.name == leaf
        if has_unresolved_parent or matches_relative_fallback:
            return fallback_dir
        normalized = slash_path if "\\" in dir_path and os.name != "nt" else dir_path
        return Path(normalized.rstrip("/\\") or normalized)

    async def _register_skill_from_md(
            self, skill_md_path: Optional[str], session_id: str, overwrite: bool,
            dir_path: str, local_cwd: Optional[Path]
    ) -> None:
        """Register a skill from a skill.md path; no-op if path is falsy or skill cannot be loaded."""
        if not skill_md_path:
            return
        skill = await self._create_skill_from_path(Path(str(skill_md_path)), session_id)
        if skill is not None:
            logical_dir = self._resolve_logical_skill_dir(dir_path, skill.directory, local_cwd)
            logical_name = logical_dir.name if logical_dir is not None else ""
            has_valid_name = logical_name not in ("", ".", "..")
            identity_changed = skill.name != logical_name or skill.directory != logical_dir
            if has_valid_name and identity_changed:
                skill = skill.model_copy(update={"name": logical_name, "directory": logical_dir})
            await self._add_to_registry(skill, overwrite)

    async def _try_register_dir_as_skill(
            self, fs, dir_path: str, session_id: str, overwrite: bool, local_cwd: Optional[Path] = None
    ) -> bool:
        """Attempt to register dir as a skill directory.

        Returns True if a skill.md file was found (registration may still be skipped
        if the path is invalid or the skill cannot be loaded).
        """
        files_res = await fs.list_files(dir_path, recursive=False)
        if files_res.code != 0:
            return False
        file_items = files_res.data.list_items if files_res.data is not None else None
        if not file_items:
            return False
        found, skill_md_path = self._find_skill_md(file_items)
        if not found:
            return False
        await self._register_skill_from_md(skill_md_path, session_id, overwrite, dir_path, local_cwd)
        return True

    async def register(
            self,
            skill_path: Union[Path, List[Path]],
            session_id: str = None,
            overwrite: bool = False
    ):
        """Register skill metadata.

        Args:
            skill_path: The path(s) to the skill(s) to register. Can be a single Path
                or a list of Paths.
            session_id: The session ID for file operations.
            overwrite: If True, overwrite existing skill when it already exists;
                otherwise raise an exception.

        Raises:
            ValueError: If skill already exists and overwrite is False.
        """
        from openjiuwen.core.runner.runner import Runner
        from openjiuwen.core.sys_operation import OperationMode
        from openjiuwen.core.sys_operation.cwd import get_cwd

        sys_operation = Runner.resource_mgr.get_sys_operation(self._sys_operation_id)
        fs = sys_operation.fs()
        is_local = getattr(sys_operation, "mode", None) == OperationMode.LOCAL
        local_cwd = Path(get_cwd()) if is_local else None

        async def _register_root(root: Path):
            scan_root = self._local_scan_root(root, local_cwd) if local_cwd is not None else root
            dirs_res = await fs.list_directories(str(scan_root), recursive=False)
            if dirs_res.code != 0:
                # root is not a directory — treat it as a direct skill.md file path
                skill = await self._create_skill_from_path(root, session_id)
                if skill is not None:
                    await self._add_to_registry(skill, overwrite)
                return

            dir_items = dirs_res.data.list_items if dirs_res.data is not None else None

            # Check if root itself is a skill directory (directly contains skill.md).
            # This supports passing the skill directory instead of its parent.
            if await self._try_register_dir_as_skill(fs, str(scan_root), session_id, overwrite, local_cwd):
                return

            # root is a parent directory — iterate subdirectories for multiple skills
            if not dir_items:
                return
            register_tasks = [
                self._try_register_dir_as_skill(fs, str(d.path), session_id, overwrite, local_cwd)
                for d in dir_items
                if d.path and d.name
            ]
            if register_tasks:
                await asyncio.gather(*register_tasks)

        if skill_path is not None and isinstance(skill_path, Path):
            await _register_root(skill_path)

        if skill_path is not None and isinstance(skill_path, list):
            for p in skill_path:
                await _register_root(p)

    def unregister(self, name: str):
        """Unregister a skill.

        Args:
            name: The name of the skill to unregister.

        Returns:
            bool: True if successfully unregistered, False otherwise.
        """
        if name in self._registry:
            del self._registry[name]

    def get(self, name: str) -> Optional[Skill]:
        """Get skill metadata by name.

        Args:
            name: The name of the skill.

        Returns:
            Optional[Skill]: The skill object if found, None otherwise.
        """
        if name in self._registry:
            return self._registry[name]
        return None

    def get_all(self) -> List[Skill]:
        """Get all registered skill metadata.

        Returns:
            List[Skill]: A list of all registered skill objects.
        """
        return list(self._registry.values())

    def get_names(self) -> List[str]:
        """Get all registered skill names.

        Returns:
            List[str]: A list of all registered skill names.
        """
        return list(self._registry.keys())

    def has(self, name: str) -> bool:
        """Check if a skill is registered.

        Args:
            name: The name of the skill to check.

        Returns:
            bool: True if the skill is registered, False otherwise.
        """
        return name in self._registry

    def clear(self) -> None:
        """Clear all registered skills from the registry."""
        self._registry.clear()

    def count(self) -> int:
        """Get the number of registered skills.

        Returns:
            int: The number of registered skills.
        """
        return len(self._registry)
