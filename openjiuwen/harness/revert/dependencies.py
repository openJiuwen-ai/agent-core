# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Package lists of dependency environments, and the commands that restore them.

Dependency directories stay out of the workspace scans. Instead each tool call
that changes an environment records the environment's package list before it and
which packages it changed. Reverting the call puts back only those packages in a
virtual environment or an npm project, so a later install of another package
stays. A pnpm or yarn project and a conda environment can only go back whole, to
their lockfile or revision; a later call on them shares that lockfile or revision
and is reverted along.

Two kinds of environment are read straight from disk, without running a package
manager:

- a Python virtual environment (a directory with ``pyvenv.cfg``): the
  ``*.dist-info`` entries of its ``site-packages``. A package installed from a
  local path, an archive URL or a git commit keeps that source (PEP 610
  ``direct_url.json``) and is reinstalled from it: asking an index for the same
  name could fetch an unrelated package;
- a Node ``node_modules`` next to a ``package.json``: the ``package.json`` of each
  top-level package; a package that did not come from a registry keeps its source
  from npm's hidden lockfile (``node_modules/.package-lock.json``). The caller
  first puts back the target's ``package.json`` and lockfile. An npm project is
  then restored by list with ``--no-save`` (npm would otherwise re-add what a
  changed ``package.json`` names); a pnpm or yarn project is installed from its
  lockfile and compared with the target's list;
- a conda environment (a directory with ``conda-meta/history``, whatever its
  name): the ``conda-meta/*.json`` records, and the environment's revision number
  under the reserved name ``""``. It is restored with ``conda install --revision``,
  which conda can do for any revision in its history, and compared with the list.

Global installs (``npm -g``, ``pnpm -g``, ``yarn global``, ``brew``, ``pip``
outside a virtual environment, conda environments outside the workspace) are
compared before and after the command that made them, and only that difference is
reversed. Everything here is synchronous; callers run it in a worker thread.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

from openjiuwen.harness.revert.effects import program_name, simple_commands, split_program
from openjiuwen.harness.revert.reasons import (
    COMMAND_FAILED,
    LEFT_DIFFERENT,
    LEFT_NOT_TARGET,
    MANAGER_CHANGED,
    NO_CONDA,
    NO_CONDA_REVISION,
    NO_MANAGER,
    NO_PIP,
    NOT_AN_ENV,
)

_RUN_TIMEOUT_S = 600
_LIST_TIMEOUT_S = 60

Packages = dict[str, str]
"""Package name to version. A package installed from a direct source has ``"<version> @ <source>"``,
where the source is a pip requirement URL, or ``editable <URL>`` for an editable install.
A conda environment also has its revision number under ``CONDA_REVISION``."""
CONDA_REVISION = ""
"""Not a package name: the key of a conda environment's revision number in its list."""
_SOURCE = " @ "
_EDITABLE = "editable "


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _run(argv: list[str], cwd: Path | None = None, timeout: int = _RUN_TIMEOUT_S) -> tuple[bool, str]:
    """Run a command; return whether it succeeded and the tail of its output, for error messages."""
    ok, stdout, stderr = _capture(argv, cwd, timeout)
    return ok, (stdout + stderr).strip()[-500:]


def _capture(argv: list[str], cwd: Path | None = None, timeout: int = _RUN_TIMEOUT_S) -> tuple[bool, str, str]:
    """Run a command; return whether it succeeded, its standard output and its error output apart.

    Listings parse the standard output only: package managers print notices,
    such as a newer version being available, on the error output.
    """
    # Windows runs npm, pnpm and yarn as .cmd scripts, which only a full path starts without a shell.
    if argv and "/" not in argv[0] and "\\" not in argv[0]:
        argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]
    try:  # No input: a package manager that would ask a question fails instead of waiting.
        completed = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False,
                                   stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)
    return completed.returncode == 0, completed.stdout, completed.stderr


# ---------------------------------------------------------------- environments


def is_conda_env(path: Path) -> bool:
    return (path / "conda-meta" / "history").is_file()


def env_kind(path: Path) -> str | None:
    """``"conda"``, ``"python"``, ``"node"`` or ``None`` for a dependency directory."""
    if is_conda_env(path):
        return "conda"
    if (path / "pyvenv.cfg").is_file():
        return "python"
    if path.name == "node_modules" and (path.parent / "package.json").is_file():
        return "node"
    return None


def _site_packages(path: Path) -> list[Path]:
    return sorted(p for p in path.glob("lib/python*/site-packages") if p.is_dir()) + \
        sorted(p for p in path.glob("Lib/site-packages") if p.is_dir())


def fingerprint(path: Path) -> str:
    """Cheap change marker: modification times of the directories installs touch."""
    kind = env_kind(path)
    if kind == "python":
        marks = [p for p in _site_packages(path)]
    elif kind == "node":
        marks = [path, path / ".package-lock.json"]
    elif kind == "conda":
        marks = [path / "conda-meta", path / "conda-meta" / "history"]
    else:
        return ""
    return ",".join(f"{p.stat().st_mtime_ns}" if p.exists() else "-" for p in marks)


def _direct_source(dist: metadata.Distribution) -> str | None:
    """Where a package installed from a path, a URL or a VCS came from (PEP 610); ``None`` for an index install."""
    try:
        data = json.loads(dist.read_text("direct_url.json") or "null")
    except ValueError:
        return None
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str):
        return None
    vcs = data.get("vcs_info")
    if isinstance(vcs, dict) and vcs.get("vcs") and vcs.get("commit_id"):
        return f"{vcs['vcs']}+{url}@{vcs['commit_id']}"
    dir_info = data.get("dir_info")
    if isinstance(dir_info, dict) and dir_info.get("editable"):
        return _EDITABLE + url
    return url


def _requirement(name: str, version: str) -> list[str]:
    """pip arguments that install ``name`` at ``version``, from its direct source when it has one."""
    if _SOURCE not in version:
        return [f"{name}=={version}"]
    source = version.split(_SOURCE, 1)[1]
    if source.startswith(_EDITABLE):
        return ["-e", source[len(_EDITABLE):]]
    if re.match(r"^[a-z]+\+", source):  # A VCS URL; pip rejects "name @ git+file:///..." but takes it bare.
        return [source]
    return [f"{name} @ {source}"]


def _npm_sources(path: Path) -> dict[str, str]:
    """Top-level packages of ``node_modules`` that did not come from a registry, with their source.

    A local directory is a link resolved relative to the project; git and other
    URLs are kept as npm recorded them. A registry tarball (``.../-/<name>.tgz``)
    has no source to keep.
    """
    try:
        entries = json.loads((path / ".package-lock.json").read_text(encoding="utf-8")).get("packages", {})
    except (OSError, ValueError, AttributeError):
        return {}
    sources = {}
    for key, entry in entries.items() if isinstance(entries, dict) else ():
        name = key[len("node_modules/"):] if key.startswith("node_modules/") else ""
        resolved = entry.get("resolved") if isinstance(entry, dict) else None
        if not name or "/node_modules/" in name or not isinstance(resolved, str):
            continue
        if entry.get("link") or not ("/-/" in resolved and resolved.endswith(".tgz")):
            sources[name] = resolved
    return sources


def _npm_spec(name: str, version: str) -> str:
    """What ``npm install`` takes to install ``name`` at ``version``, from its source when it has one."""
    return version.split(_SOURCE, 1)[1] if _SOURCE in version else f"{name}@{version}"


def list_packages(path: Path) -> Packages:
    """What the environment at ``path`` holds, read from disk."""
    kind = env_kind(path)
    packages: Packages = {}
    if kind == "python":
        for dist in metadata.distributions(path=[str(p) for p in _site_packages(path)]):
            name = dist.metadata.get("Name")
            if name:
                source = _direct_source(dist)
                packages[_normalize(name)] = dist.version + (_SOURCE + source if source else "")
    elif kind == "node":
        sources = _npm_sources(path)
        manifests = list(path.glob("*/package.json")) + list(path.glob("@*/*/package.json"))
        for manifest in manifests:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") and data.get("version"):
                name = manifest.parent.relative_to(path).as_posix()  # The directory npm installed it as.
                source = sources.get(name)
                packages[name] = str(data["version"]) + (_SOURCE + source if source else "")
    elif kind == "conda":
        for record in (path / "conda-meta").glob("*.json"):
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") and data.get("version"):
                packages[str(data["name"])] = str(data["version"])
        packages[CONDA_REVISION] = str(conda_revision(path))
    return packages


def conda_revision(prefix: Path) -> int:
    """The current revision of a conda environment: each block of ``conda-meta/history`` is one, from 0."""
    try:
        lines = (prefix / "conda-meta" / "history").read_text(encoding="utf-8").splitlines()
    except OSError:
        return -1
    return sum(1 for line in lines if line.startswith("==>")) - 1


@dataclass
class PackageChange:
    """What restoring one environment involves."""

    env: str
    """Workspace-relative path of the environment."""
    remove: list[str] = field(default_factory=list)
    install: dict[str, str] = field(default_factory=dict)
    """Package to the version to install."""
    note: str = ""
    """Why it cannot be restored, when it cannot."""


def diff_packages(env: str, current: Packages, target: Packages) -> PackageChange:
    current = {n: v for n, v in current.items() if n != CONDA_REVISION}
    target = {n: v for n, v in target.items() if n != CONDA_REVISION}
    return PackageChange(
        env=env,
        remove=sorted(set(current) - set(target)),
        install={name: version for name, version in sorted(target.items()) if current.get(name) != version},
    )


def shown_version(version: str) -> str:
    """A version as people read it: without the direct source of a package installed from a path or URL."""
    return version.split(_SOURCE, 1)[0]


def environment_manager(path: Path, planned_files: dict[Path, bool] | None = None) -> str:
    kind = env_kind(path)
    if path.name == "node_modules" and planned_files and path.parent / "package.json" in planned_files:
        kind = "node" if planned_files[path.parent / "package.json"] else None
    return node_manager(path.parent, planned_files) if kind == "node" else kind or "unknown"


def _undo(env: str, current: Packages, before: dict[str, str | None]) -> PackageChange:
    return PackageChange(
        env=env,
        remove=sorted(name for name, version in before.items() if version is None and name in current),
        install={name: version for name, version in sorted(before.items())
                 if version is not None and current.get(name) != version},
    )


def restore_packages(root: Path, env: str, before: dict[str, str | None], *,
                     manager: str | None = None, sources: list[str] | None = None) -> str | None:
    """Put back the packages one call changed; return an error, or ``None``.

    ``before`` maps each package the call changed to its version before the call,
    ``None`` when it was not installed. Other packages are not touched, and a
    package already as it was is left alone. For Python or npm environments;
    ``sources`` are pip options naming where the call took its packages from.
    """
    path = root / env
    change = _undo(env, list_packages(path), before)
    if not (change.remove or change.install):
        return None
    error = restore_environment(root, change, manager=manager, sources=sources)
    if error:
        return error
    left = _undo(env, list_packages(path), before)
    if left.remove or left.install:
        parts = [f"remove {n}" for n in left.remove] + \
                [f"install {n}=={shown_version(v)}" for n, v in left.install.items()]
        return LEFT_DIFFERENT.format(env=env, parts=", ".join(parts))
    return None


def _python_steps(path: Path, change: PackageChange, sources: list[str] | None = None) -> list[list[str]] | None:
    """pip commands for a virtual environment: its own pip, else ``uv pip`` aimed at it.

    ``sources``, such as ``--no-index --find-links DIR``, go with the install.
    """
    python = path / "bin" / "python"
    if not python.exists():
        python = path / "Scripts" / "python.exe"
    if not python.exists():
        return None
    installs = [arg for n, v in change.install.items() for arg in _requirement(n, v)]
    ok, _ = _run([str(python), "-m", "pip", "--version"], timeout=_LIST_TIMEOUT_S)
    if ok:
        pip = [str(python), "-m", "pip"]
        remove, install = [*pip, "uninstall", "-y"], [*pip, "install"]
    elif uv := shutil.which("uv"):
        remove = [uv, "pip", "uninstall", "--python", str(python)]
        install = [uv, "pip", "install", "--python", str(python)]
    else:
        return None
    return ([[*remove, *change.remove]] if change.remove else []) + \
        ([[*install, *(sources or []), *installs]] if installs else [])


_SOURCE_OPTIONS = {"-i": "--index-url", "--index-url": "--index-url", "--extra-index-url": "--extra-index-url",
                   "-f": "--find-links", "--find-links": "--find-links", "--trusted-host": "--trusted-host"}
"""Options of ``pip install`` (and ``uv pip install``) naming where packages come from, by their long names."""


_PYTHON_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})
_PIP_VALUE_OPTIONS = frozenset({"--python", "--log", "--keyring-provider", "--proxy", "--retries", "--timeout",
                                "--exists-action", "--trusted-host", "--cert", "--client-cert", "--cache-dir",
                                "--use-feature", "--use-deprecated", "--resume-retries"})
_UV_VALUE_OPTIONS = frozenset({"--cache-dir", "--color", "--python-preference", "--config-file", "--directory",
                               "--project", "--allow-insecure-host"})
"""The options that take a value before the command word of python, pip and uv."""


def _options(args: list[str], takes_value: frozenset[str]) -> tuple[list[str], list[str]]:
    """``args`` split before the first word that is not an option: the options, and that word with the rest."""
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] != "-":
        index += 2 if args[index] in takes_value else 1
    return args[:index], args[index:]


def _pip_argv(program: str, args: list[str]) -> tuple[list[str], list[str]] | None:
    """A ``pip``, ``python -m pip`` or ``uv pip`` command: its general options, and its command word with the rest.

    The options of python, pip and uv before their command words are skipped as they read them, e.g.
    ``python -I -m pip -q install foo`` gives ``(["-q"], ["install", "foo"])``. ``None`` for another command.
    """
    if program.startswith("python"):
        index = 0  # Python's options end at -m or -c, which take the rest.
        while index < len(args) and args[index].startswith("-") and args[index] not in ("-", "-m", "-c"):
            index += 2 if args[index] in _PYTHON_VALUE_OPTIONS else 1
        return _options(args[index + 2:], _PIP_VALUE_OPTIONS) if args[index:index + 2] == ["-m", "pip"] else None
    if program == "uv":
        _, rest = _options(args, _UV_VALUE_OPTIONS)
        return _options(rest[1:], _UV_VALUE_OPTIONS | _PIP_VALUE_OPTIONS) if rest[:1] == ["pip"] else None
    return _options(args, _PIP_VALUE_OPTIONS) if program in ("pip", "pip3") else None


def _pip_target(program: str, written: str, words: list[str], cwd: Path | None) -> str | None:
    """Where a pip run installs, as :func:`pip_sources` keys it: the interpreter given with ``--python`` (uv
    also ``-p``), else the program as written; a path made absolute against ``cwd``, a bare name as it is.
    ``uv pip`` without ``--python`` is ``uv``. ``None`` for a relative path in an unknown directory."""
    named = ("--python", "-p") if program == "uv" else ("--python",)
    python = None
    for index, word in enumerate(words):
        if word in named and index + 1 < len(words):
            python = words[index + 1]
            break
        if word.startswith("--python="):
            python = word[len("--python="):]
            break
    if python is not None:
        written = python
    elif program == "uv":
        return "uv"
    elif "/" not in written and "\\" not in written:
        return program  # Named as global_managers names it.
    if "/" not in written and "\\" not in written:
        return written  # An interpreter found on the path, such as python3.11.
    if os.path.isabs(written):
        return written  # As written: a global pip is named so too (``global_managers``).
    return os.path.normpath(cwd / written) if cwd is not None else None


def pip_sources(command: str, cwd: Path | None) -> dict[str, list[str]]:
    """Where each ``pip install`` of a shell command took packages from, as options to pass again, by where it
    installed (:func:`_pip_target`; a run without such options maps to ``[]``).

    ``--no-index``, ``--index-url``, ``--extra-index-url``, ``--find-links`` and ``--trusted-host``,
    written apart or with ``=``. A local ``--find-links`` is made absolute against ``cwd``, the
    directory the command ran in, followed through a ``cd`` before the install; it is left out when
    that directory is unknown. Sources in a requirements file or pip's configuration are not seen.
    """
    found: dict[str, list[tuple[str, ...]]] = {}
    for argv in simple_commands(command):
        program, args = split_program(argv)
        if program == "cd":
            target = os.path.expanduser(args[0]) if len(args) == 1 and args[0] != "-" else None
            if target is None or (cwd is None and not os.path.isabs(target)):
                cwd = None
            else:
                cwd = Path(os.path.normpath(cwd / target if cwd is not None else target))
            continue
        parsed = _pip_argv(program, args)
        if parsed is None or parsed[1][:1] != ["install"]:
            continue
        words = parsed[0] + parsed[1][1:]
        target = _pip_target(program, argv[len(argv) - len(args) - 1], words, cwd)
        if target is None:
            continue
        entries = found.setdefault(target, [])
        index = 0
        while index < len(words):
            word, value = words[index], None
            index += 1
            if word == "--no-index":
                entry: tuple[str, ...] = (word,)
            else:
                if "=" in word and word.split("=", 1)[0] in _SOURCE_OPTIONS:
                    word, value = word.split("=", 1)
                elif word in _SOURCE_OPTIONS:
                    value = words[index] if index < len(words) else None
                    index += 1
                elif word[:2] in ("-f", "-i") and len(word) > 2:
                    word, value = word[:2], word[2:]
                if word not in _SOURCE_OPTIONS or not value:
                    continue
                option = _SOURCE_OPTIONS[word]
                if option == "--find-links" and "://" not in value:
                    local = Path(os.path.expanduser(value))
                    if not local.is_absolute() and cwd is None:
                        continue
                    value = os.path.normpath(local if local.is_absolute() else cwd / local)
                entry = (option, value)
            if entry not in entries:
                entries.append(entry)
    return {target: [word for entry in entries for word in entry] for target, entries in found.items()}


def _merged(lists: list[list[str]]) -> list[str]:
    seen: set[tuple[str, ...]] = set()
    merged: list[str] = []
    for words in lists:
        index = 0
        while index < len(words):
            entry = tuple(words[index:index + (1 if words[index] == "--no-index" else 2)])
            index += len(entry)
            if entry not in seen:
                seen.add(entry)
                merged.extend(entry)
    return merged


def env_sources(sources: dict[str, list[str]], env: Path) -> list[str]:
    """The sources of the pip runs that installed into the environment at ``env``, named by a path inside it.

    Without such a run, those of the runs named by program alone, such as ``pip install`` with the
    environment activated, or ``uv pip install`` in its project.
    """
    real = Path(os.path.realpath(env))

    def inside(key: str) -> bool:  # A venv's python may link to the base one: its directory is the venv's.
        return (Path(os.path.normpath(key)).is_relative_to(os.path.normpath(env))
                or Path(os.path.realpath(os.path.dirname(key))).is_relative_to(real))

    paths = [key for key in sources if os.path.isabs(key)]
    chosen = [key for key in paths if inside(key)] or [key for key in sources if not os.path.isabs(key)]
    return _merged([sources[key] for key in chosen])


def global_sources(sources: dict[str, list[str]], written: list[str]) -> list[str]:
    """The sources of the pip runs of ``written``, global managers as :func:`global_managers` gives them."""
    return _merged([sources.get(shlex.split(manager[len("pip:"):])[0], []) for manager in written
                    if manager.startswith("pip:")])


NODE_LOCKFILES = {"package-lock.json": "npm", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn"}


def node_manager(project: Path, planned_files: dict[Path, bool] | None = None) -> str:
    """The package manager of a Node project, by its lockfile: ``npm``, ``pnpm`` or ``yarn``."""
    for name, manager in NODE_LOCKFILES.items():
        path = project / name
        present = planned_files[path] if planned_files and path in planned_files else path.exists()
        if present:
            return manager
    return "npm"


def _lockfile_install(program: str, manager: str, project: Path) -> list[str]:
    """Install exactly what the project's lockfile names, without changing the lockfile."""
    if manager == "pnpm":
        return [program, "install", "--frozen-lockfile", "--prefer-offline", "--config.confirmModulesPurge=false"]
    if (project / ".yarnrc.yml").exists():  # Yarn 2 and later.
        return [program, "install", "--immutable"]
    return [program, "install", "--frozen-lockfile", "--prefer-offline", "--non-interactive"]


def _conda_program() -> str | None:
    """conda, or mamba when only it is installed; both take ``--revision``."""
    return shutil.which("conda") or shutil.which("mamba")


def restore_problem(path: Path) -> str | None:
    """Why the environment at ``path`` cannot be restored, known before a revert is confirmed; ``None`` if it can."""
    kind = env_kind(path)
    if kind == "conda":
        return None if _conda_program() else NO_CONDA
    if kind == "python":
        return None if _python_steps(path, PackageChange(env="")) is not None else NO_PIP
    if kind == "node":
        manager = node_manager(path.parent)
        return None if shutil.which(manager) else NO_MANAGER.format(manager=manager)
    return NOT_AN_ENV


def restore_environment(root: Path, change: PackageChange, target: Packages | None = None, *,
                        manager: str | None = None, sources: list[str] | None = None) -> str | None:
    """Make one environment hold its target list again; return an error, or ``None``.

    An npm project and a virtual environment are changed by the list. A pnpm or
    yarn project is installed from its lockfile, which the caller has put back to
    the target's, and a conda environment goes back to the target's revision;
    ``target`` is then compared with what is installed. ``sources`` are pip options for a
    virtual environment's install.
    """
    path = root / change.env
    problem = restore_problem(path)
    if problem is not None:
        return problem
    verify = False
    observed = environment_manager(path)
    if manager is not None and observed != manager:
        return MANAGER_CHANGED
    manager = manager or observed
    if manager == "conda":
        revision = (target or {}).get(CONDA_REVISION, "")
        if not revision.isdigit():
            return NO_CONDA_REVISION
        verify = True
        steps = [[_conda_program(), "install", "-p", str(path), "--revision", revision, "-y", "-q"]]
    elif manager == "python":
        steps = _python_steps(path, change, sources) or []
    else:
        project = path.parent
        program = shutil.which(manager)
        steps = []
        if manager != "npm":
            verify = True
            steps.append(_lockfile_install(program, manager, project))
        else:
            if change.remove:
                steps.append([program, "uninstall", "--no-save", "--no-fund", "--no-audit", *change.remove])
            if change.install:
                steps.append([program, "install", "--no-save", "--no-fund", "--no-audit",
                              *(_npm_spec(n, v) for n, v in change.install.items())])
        path = project
    for argv in steps:
        ok, output = _run(argv, cwd=path)
        if not ok:
            return COMMAND_FAILED.format(command=shlex.join(argv), output=output)
    if verify and target is not None:
        left = diff_packages(change.env, list_packages(root / change.env), target)
        if left.remove or left.install:
            parts = [f"remove {n}" for n in left.remove] + [f"install {n}=={v}" for n, v in left.install.items()]
            return LEFT_NOT_TARGET.format(command=shlex.join(steps[0]), parts=", ".join(parts))
    return None


# --------------------------------------------------------------------- global


_PNPM_GLOBAL_VERBS = ("add", "i", "install", "remove", "rm", "uninstall", "un", "update", "up", "upgrade")


_CONDA_VERBS = ("install", "update", "upgrade", "remove", "uninstall", "create")


def _conda_selector(args: list[str]) -> str | None:
    """``-n NAME``, ``-p PATH`` or ``""`` (the active environment) of a conda command that changes an environment."""
    words = args[1:] if args[:1] == ["env"] else args
    if not words or words[0] not in _CONDA_VERBS:
        return None
    selector = ""
    for i, word in enumerate(words):
        value = words[i + 1] if i + 1 < len(words) else ""
        if word in ("-n", "--name") and value:
            selector = f"-n {value}"
        elif word.startswith("--name="):
            selector = f"-n {word[len('--name='):]}"
        elif word in ("-p", "--prefix") and value:
            selector = f"-p {value}"
        elif word.startswith("--prefix="):
            selector = f"-p {word[len('--prefix='):]}"
    if not selector and words[0] == "create":
        return None  # conda refuses it; `conda env create` takes the name from its file.
    return selector


def global_managers(command: str) -> list[str]:
    """Every global package manager a shell command installs with, in the order they first appear:
    ``npm``, ``pnpm``, ``yarn``, ``brew``, ``pip:<program>`` or ``conda:<selector>`` (``resolve_global``
    turns the program into its path and the selector into a prefix)."""
    return list(_global_uses(command))


def sudo_managers(command: str) -> set[str]:
    """The managers of ``global_managers`` that the command runs through ``sudo`` or ``doas``."""
    return {manager for manager, sudo in _global_uses(command).items() if sudo}


def _global_uses(command: str) -> dict[str, bool]:
    uses: dict[str, bool] = {}
    for argv in simple_commands(command):
        program, args = split_program(argv)
        index = len(argv) - len(args) - 1
        path = argv[index] if program else ""  # The program as written, e.g. .venv/bin/pip.
        manager = _global_manager_of(program, args, path)
        if manager is not None:
            sudo = any(program_name(word) in ("sudo", "doas") for word in argv[:max(index, 0)])
            uses[manager] = uses.get(manager, False) or sudo
    return uses


def _global_manager_of(program: str, args: list[str], path: str) -> str | None:
    if program in ("conda", "mamba"):
        selector = _conda_selector(args)
        if selector is not None:
            return f"conda:{selector}"
    if program == "npm" and args[:1] and args[0] in ("i", "install", "add", "uninstall", "remove", "rm") \
            and ("-g" in args or "--global" in args):
        return "npm"
    if program == "pnpm" and args[:1] and args[0] in _PNPM_GLOBAL_VERBS and ("-g" in args or "--global" in args):
        return "pnpm"
    if program == "yarn" and args[:1] == ["global"] and args[1:2] and args[1] in ("add", "remove", "upgrade"):
        return "yarn"
    if program == "brew" and args[:1] and args[0] in ("install", "uninstall", "upgrade", "reinstall"):
        return "brew"
    pip_args = _pip_argv(program, args) if program != "uv" else None
    if pip_args is not None and pip_args[1][:1] and pip_args[1][0] in ("install", "uninstall"):
        shown = program
        if "/" in path or "\\" in path:  # Given by its path: a relative one depends on where the command runs.
            if not os.path.isabs(path):
                return None
            shown = path  # Listed and reverted with the same interpreter.
        return f"pip:{shown}" if program in ("pip", "pip3") else f"pip:{shown} -m pip"
    return None


def _yarn_global() -> Packages | None:
    """Yarn's global packages, read from its global folder.

    ``yarn global list`` leaves out packages without executables, so the folder's
    ``package.json`` names the packages and its ``node_modules`` gives their versions.
    """
    ok, output, _ = _capture(["yarn", "global", "dir"], timeout=_LIST_TIMEOUT_S)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not ok or not lines:
        return None
    folder = Path(lines[-1])
    try:
        names = json.loads((folder / "package.json").read_text(encoding="utf-8")).get("dependencies") or {}
    except FileNotFoundError:
        return {}  # Nothing was ever installed globally.
    except (OSError, ValueError, AttributeError):
        return None
    installed = list_packages(folder / "node_modules")
    return {name: installed[name] for name in names if name in installed}


def resolve_global(manager: str, workspace: Path | None) -> str | None:
    """``conda:<prefix>`` for a conda command, ``pip:<path>`` for pip, other managers unchanged.

    pip is the one the shell finds on the path, whether or not the agent itself runs in
    a virtual environment. ``None`` for an environment inside the workspace, which is
    restored as a dependency environment, and when the environment cannot be told: a
    relative ``-p`` depends on the command's directory, unknown here.
    """
    if manager.startswith("pip:"):
        return _resolve_pip(manager, workspace)
    if not manager.startswith("conda:"):
        return manager
    selector = manager[len("conda:"):]
    if selector.startswith("-p "):
        prefix = Path(selector[3:]).expanduser()
        if not prefix.is_absolute():
            return None
    else:
        program = _conda_program()
        ok, output, _ = _capture([program, "info", "--json"], timeout=_LIST_TIMEOUT_S) if program else (False, "", "")
        try:
            info = json.loads(output) if ok else None
        except ValueError:
            info = None
        if not isinstance(info, dict) or not info.get("root_prefix"):
            return None
        if selector.startswith("-n ") and selector[3:] not in ("base", "root"):
            dirs = [Path(d) for d in info.get("envs_dirs") or []]
            existing = [d / selector[3:] for d in dirs if (d / selector[3:]).is_dir()]
            if not existing and not dirs:
                return None
            prefix = existing[0] if existing else dirs[0] / selector[3:]  # Where `create` puts a new one.
        elif selector.startswith("-n "):
            prefix = Path(info["root_prefix"])
        else:
            prefix = Path(info.get("default_prefix") or info["root_prefix"])
    if workspace is not None and prefix.resolve().is_relative_to(workspace.resolve()):
        return None
    return f"conda:{prefix}"


def _resolve_pip(manager: str, workspace: Path | None) -> str | None:
    program = shlex.split(manager[len("pip:"):])
    found = shutil.which(program[0])
    if found is None:
        return manager  # Its listing fails and says so.
    executable = Path(found)
    venv = executable.parent.parent
    if workspace is not None and (venv / "pyvenv.cfg").exists() and venv.resolve().is_relative_to(workspace.resolve()):
        return None
    return "pip:" + shlex.join([str(executable), *program[1:]])


def list_global(manager: str) -> Packages | None:
    """Globally installed packages of ``manager``; ``None`` when it cannot be listed.

    A conda environment that does not exist lists as empty, without a revision.
    """
    if manager.startswith("conda:"):
        prefix = Path(manager[len("conda:"):])
        return list_packages(prefix) if is_conda_env(prefix) else {}
    if manager == "npm":
        ok, output, _ = _capture(["npm", "ls", "-g", "--depth=0", "--json"], timeout=_LIST_TIMEOUT_S)
        try:
            deps = json.loads(output).get("dependencies", {}) if output else {}
        except ValueError:
            return None
        return {name: str(info.get("version", "")) for name, info in deps.items()} if ok or deps else None
    if manager == "pnpm":
        ok, output, _ = _capture(["pnpm", "ls", "-g", "--depth=0", "--json"], timeout=_LIST_TIMEOUT_S)
        try:
            entries = json.loads(output) if ok and output else None
        except ValueError:
            return None
        if not isinstance(entries, list):
            return None
        return {name: str(info.get("version", "")) for entry in entries if isinstance(entry, dict)
                for name, info in (entry.get("dependencies") or {}).items() if isinstance(info, dict)}
    if manager == "yarn":
        return _yarn_global()
    if manager == "brew":
        ok, output, _ = _capture(["brew", "list", "--versions"], timeout=_LIST_TIMEOUT_S)
        if not ok:
            return None
        return {line.split()[0]: line.split()[-1] for line in output.splitlines() if len(line.split()) >= 2}
    if manager.startswith("pip:"):
        program = shlex.split(manager[4:])
        ok, output, _ = _capture([*program, "list", "--format=json", "--disable-pip-version-check"],
                                 timeout=_LIST_TIMEOUT_S)
        if not ok:
            return None
        try:
            return {_normalize(p["name"]): p["version"] for p in json.loads(output)}
        except (ValueError, KeyError, TypeError):
            return None
    return None


def _conda_revert(prefix: str, before: Packages, after: Packages) -> tuple[str | None, list[str]]:
    """Back to the revision before the command; an environment it created is removed."""
    program = "conda" if shutil.which("conda") or not shutil.which("mamba") else "mamba"
    had, has = CONDA_REVISION in before, CONDA_REVISION in after
    if not had and has:
        return shlex.join([program, "remove", "-p", prefix, "--all", "-y"]), []
    if had and not has:
        return None, [f"the conda environment {prefix} was deleted"]
    change = diff_packages(prefix, after, before)
    if not had or not (change.remove or change.install):
        return None, []
    if not before[CONDA_REVISION].isdigit():
        return None, [f"the conda environment {prefix} has no readable history"]
    return shlex.join([program, "install", "-p", prefix, "--revision", before[CONDA_REVISION], "-y"]), []


def global_revert(manager: str, before: Packages, after: Packages, *, sudo: bool = False,
                  sources: list[str] | None = None) -> tuple[str | None, list[str]]:
    """A shell command reversing what changed between ``before`` and ``after``, and what it cannot reverse.

    With ``sudo``, as when the call installed through ``sudo``, each step runs through ``sudo -n``: it fails
    rather than waits when it needs a password. ``sources`` go with a pip install of the old versions.
    """
    command, cannot = _global_revert(manager, before, after, sources or [])
    if command and sudo:
        command = " && ".join(f"sudo -n {step}" for step in command.split(" && "))
    return command, cannot


def _global_revert(manager: str, before: Packages, after: Packages,
                   sources: list[str]) -> tuple[str | None, list[str]]:
    if manager.startswith("conda:"):
        return _conda_revert(manager[len("conda:"):], before, after)
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(n for n in set(before) & set(after) if before[n] != after[n])
    steps: list[str] = []
    cannot: list[str] = []
    if manager == "npm":
        if added:
            steps.append(shlex.join(["npm", "uninstall", "-g", *added]))
        if removed or changed:
            steps.append(shlex.join(["npm", "install", "-g", *(f"{n}@{before[n]}" for n in removed + changed)]))
    elif manager in ("pnpm", "yarn"):
        remove, add = (["pnpm", "remove", "-g"], ["pnpm", "add", "-g"]) if manager == "pnpm" else \
            (["yarn", "global", "remove"], ["yarn", "global", "add"])
        if added:
            steps.append(shlex.join([*remove, *added]))
        if removed or changed:
            steps.append(shlex.join([*add, *(f"{n}@{before[n]}" for n in removed + changed)]))
    elif manager == "brew":
        if added:
            steps.append(shlex.join(["brew", "uninstall", *added]))
        if removed:
            steps.append(shlex.join(["brew", "install", *removed]))
        cannot = [f"{n} {before[n]} -> {after[n]}" for n in changed]  # brew cannot reinstall an old version
    elif manager.startswith("pip:"):
        program = shlex.split(manager[4:])
        if added:
            steps.append(shlex.join([*program, "uninstall", "-y", *added]))
        if removed or changed:
            steps.append(shlex.join([*program, "install", *sources,
                                     *(f"{n}=={before[n]}" for n in removed + changed)]))
    return (" && ".join(steps) or None), cannot
