# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Security regression tests for local shell and code sandbox isolation."""

from __future__ import annotations

import os
import pathlib
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperation,
    SysOperationCard,
)
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.core.sys_operation.local import code_operation as code_op_mod
from openjiuwen.core.sys_operation.local._code_sandbox import sanitize_code_env
from openjiuwen.core.sys_operation.local._sandbox import check_shell_sandbox
from openjiuwen.core.sys_operation.local.code_operation import CodeOperation
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation


def _make_shell_op(roots: list[str] | None) -> ShellOperation:
    """Construct a ShellOperation bound to ``roots`` without spawning a Runner."""
    op = object.__new__(ShellOperation)
    op._run_config = LocalWorkConfig(
        restrict_to_sandbox=True,
        sandbox_root=roots,
        shell_allowlist=None,
        dangerous_patterns=None,
    )
    return op


async def _collect_stream(stream: Any) -> list[Any]:
    """Collect all chunks emitted by a streaming shell or code operation."""
    return [chunk async for chunk in stream]


@pytest.fixture
def sandbox_tree(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    """Build an isolated sandbox directory alongside outside secrets and symlinks."""
    sandbox = tmp_path / "sandbox"
    sub = sandbox / "sub"
    sub.mkdir(parents=True)
    (sandbox / "inside.txt").write_text("INSIDE_OK\nfoo\n", encoding="utf-8")
    (sub / "nested.txt").write_text("NESTED_OK\n", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")
    outside_secret = outside / "outside_secret.txt"
    outside_secret.write_text("OUTSIDE_SECRET_VALUE", encoding="utf-8")

    sibling_prefix = tmp_path / "sandbox_evil"
    sibling_prefix.mkdir()
    (sibling_prefix / "leak.txt").write_text("PREFIX_COLLISION_SECRET", encoding="utf-8")

    escape_file_link = sandbox / "escape_file_link"
    escape_dir_link = sandbox / "escape_dir_link"
    dangling_link = sandbox / "dangling_out_link"
    if os.name != "nt":
        escape_file_link.symlink_to(outside_secret)
        escape_dir_link.symlink_to(outside, target_is_directory=True)
        dangling_link.symlink_to(outside / "created_via_dangling.txt")

    return {
        "root": tmp_path,
        "sandbox": sandbox,
        "sub": sub,
        "outside": outside,
        "secret": secret,
        "outside_secret": outside_secret,
        "sibling_prefix": sibling_prefix,
        "escape_file_link": escape_file_link,
        "escape_dir_link": escape_dir_link,
        "dangling_link": dangling_link,
    }


@pytest_asyncio.fixture
async def sandboxed_op(sandbox_tree: dict[str, pathlib.Path]) -> AsyncIterator[SysOperation]:
    """Create a sandboxed local SysOperation anchored at ``sandbox_tree['sandbox']``."""
    sandbox = sandbox_tree["sandbox"]
    init_cwd(str(sandbox))
    await Runner.start()
    card_id = "test_local_sandbox_hardening"
    card = SysOperationCard(
        id=card_id,
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(
            shell_allowlist=None,
            sandbox_root=[str(sandbox)],
            restrict_to_sandbox=True,
        ),
    )
    add_res = Runner.resource_mgr.add_sys_operation(card)
    assert not isinstance(add_res, list) and add_res.is_ok()
    op = Runner.resource_mgr.get_sys_operation(card_id)
    assert isinstance(op, SysOperation)
    try:
        yield op
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()


class TestShellSandboxAttacks:
    """Attack matrix that must be blocked by ShellOperation when sandbox is enabled."""

    @pytest.mark.parametrize(
        "command",
        [
            "cat ../../secret.txt",
            "cat ../secret.txt",
            "ls ..",
            "cat sub/../../secret.txt",
            "cat ./../secret.txt",
            "cat</etc/passwd",
            "cat </etc/passwd",
            "</etc/passwd cat",
            "cat 0</etc/passwd",
            "echo pwn>/var/outside_pwn.txt",
            "echo pwn>>/var/outside_pwn.txt",
            "echo pwn>|/var/outside_pwn.txt",
            "echo pwn<>/var/outside_pwn.txt",
            "echo pwn&>/var/outside_pwn.txt",
            "echo pwn 2>/var/outside_pwn.txt",
            "echo pwn>../outside_pwn.txt",
            "echo pwn >> ../../outside_pwn.txt",
            "cat<../secret.txt",
            "cat /proc/self/root/etc/passwd",
            "cat /proc/1/root/etc/passwd",
            "cat /proc/self/environ",
            "ls /proc/",
            "cat /sys/kernel/hostname",
            "cat /dev/../etc/passwd",
            "cat /dev/null/../etc/passwd",
            "cat /dev/shm/secret",
            "cat //proc/self/environ",
            "ls /",
            "cd .. && cat secret.txt",
            "cd / && cat etc/passwd",
            "cd ~ && ls",
            "cd && ls",
            "cd - && ls",
            "cd sub && cd ../.. && cat secret.txt",
            "cd nonexistent; cd .. && cat secret.txt",
            "cd nonexistent || cd .. && cat secret.txt",
            "(cd .. && cat secret.txt)",
            "{ cd .. && cat secret.txt; }",
            "pushd .. && cat secret.txt",
            "popd && ls",
            r"cat \.\./secret.txt",
            'cat .."/"secret.txt',
            "cat $'\\x2fetc\\x2fpasswd'",
            "cat $'\\057etc\\057passwd'",
            "cat $(printf '\\x2fetc\\x2fpasswd')",
            "cat `printf '\\x2fetc\\x2fpasswd'`",
            "cat <(cat ../secret.txt)",
            "cat {.,..}/secret.txt",
            "cat ../{secret.txt,other}",
            "cat ~/.bashrc",
            "cat $HOME/.bashrc",
            "cat ${PATH:0:1}etc/passwd",
            "a=.; b=.; cat $a$b/secret.txt",
            "cat${IFS}/etc/passwd",
            "cat$IFS../secret.txt",
            'IFS=/; X="cat/etc/passwd"; $X',
            'SEP=" "; cat${SEP}/etc/passwd',
            'SEP=" "; cat${SEP}../secret.txt',
            'A="cat "; B="."; C="./secret.txt"; $A$B$C',
            'X=""; $X cd .. && cat secret.txt',
            "builtin cd .. && cat secret.txt",
            "builtin -- cd .. && cat secret.txt",
            "command -p cd .. && cat secret.txt",
            "source ./helper.sh",
            ". ./helper.sh",
            "builtin source ./helper.sh",
            "command . ./helper.sh",
            'sh -c ". ./helper.sh"',
            'sh -c "cat ../../secret.txt"',
            "bash -lc 'cat</etc/passwd'",
            "bash <<< 'cat ../secret.txt'",
            "sh <<< 'cd .. && cat secret.txt'",
            "env bash <<< 'cat ../secret.txt'",
            "bash <<EOF\ncat ../secret.txt\nEOF",
            "sh < ./helper.sh",
            "sh helper2.sh",
            "bash helper.sh",
            "bash -e helper.sh",
            "bash --norc helper.sh",
            "bash -o pipefail helper.sh",
            "bash -- helper.sh",
            "env sh helper2.sh",
            'sh -c "sh helper2.sh"',
            "bash <<< 'sh helper2.sh'",
            "./helper.sh",
            "sub/helper.sh",
            "env ./helper.sh",
            'sh -c "./helper.sh"',
            "helper.bat",
            "PATH=. helper",
            "env PATH=. helper",
            "PYTHONPATH=. python3 helper.py",
            'OPENJIUWEN_SANDBOX_ROOTS=\'["/"]\' python3 helper.py',
            "unset PYTHONPATH && python3 helper.py",
            "export PYTHONPATH=. && python3 helper.py",
            "env -i python3 helper.py",
            "env -u PYTHONPATH python3 helper.py",
            "env PYTHONPATH=. python3 helper.py",
            "python3 -I helper.py",
            "python3 -S helper.py",
            "python3 -E helper.py",
            "python3 -uI helper.py",
            "python3 -BS helper.py",
            "python3 -I -c 'print(1)'",
            "python3 ../outside.py",
            "node helper.js",
            'node --require ./evil.js -e "1"',
            "perl helper.pl",
            "ruby helper.rb",
            "php helper.php",
            "awk -f helper.awk inside.txt",
            "python3 <<< \"print(open('../secret.txt').read())\"",
            'eval "cat ../../secret.txt"',
            "grep --file=../../secret.txt inside.txt",
            "git -C.. status",
            "python -c \"print(open('../secret.txt').read())\"",
            'cat "../secret.txt',
        ],
    )
    def test_shell_sandbox_blocks_bypass_vectors(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """Every traversal, redirect, virtual-path, cd, and expansion bypass is blocked."""
        sandbox = sandbox_tree["sandbox"]
        op = _make_shell_op([str(sandbox)])
        err = op._check_shell_sandbox(command, sandbox)
        assert err is not None, f"Expected sandbox rejection for: {command}"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
    @pytest.mark.parametrize(
        "command",
        [
            "cat escape_file_link",
            "cat <escape_file_link",
            "cat escape_dir_link/outside_secret.txt",
            "cd escape_dir_link && ls",
            "cat escape_dir_link/../secret.txt",
            "echo pwn > dangling_out_link",
            "cat escape_*",
            "cat ../sandbox_evil/leak.txt",
        ],
    )
    def test_shell_sandbox_blocks_symlink_and_prefix_escapes(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """Symlinks pointing outside sandbox and sibling prefix collisions are blocked."""
        sandbox = sandbox_tree["sandbox"]
        op = _make_shell_op([str(sandbox)])
        err = op._check_shell_sandbox(command, sandbox)
        assert err is not None, f"Expected symlink/prefix rejection for: {command}"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX /proc and /sys virtual filesystems")
    @pytest.mark.parametrize(
        "command",
        [
            "cat /proc/self/environ",
            "cat /sys/kernel/hostname",
            "cat /etc/../proc/self/environ",
            "cat /etc/../sys/kernel/hostname",
        ],
    )
    def test_shell_sandbox_blocks_proc_and_sys_even_under_broad_root(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """Virtual /proc and /sys paths remain blocked even if sandbox_root is '/'."""
        op = _make_shell_op(["/"])
        err = op._check_shell_sandbox(command, sandbox_tree["sandbox"])
        assert err is not None, f"Expected virtual-fs rejection for: {command}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "command",
        [
            "cat ../secret.txt",
            "cat</etc/passwd",
            "cat /proc/self/root/etc/passwd",
            "cat /dev/../etc/passwd",
            "cd .. && cat secret.txt",
            "bash <<< 'cat ../secret.txt'",
            "echo PWNED>../pwned.txt",
        ],
    )
    async def test_execute_cmd_blocks_real_escape_attempts(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """execute_cmd rejects real shell bypasses before spawning any subprocess."""
        result = await sandboxed_op.shell().execute_cmd(command)
        assert result.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "Access denied" in (result.message or "")
        assert not (sandbox_tree["root"] / "pwned.txt").exists()

    @pytest.mark.asyncio
    async def test_execute_cmd_blocks_env_var_escape(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Custom environment variables referencing outside paths are blocked."""
        result = await sandboxed_op.shell().execute_cmd(
            "cat $TARGET_FILE",
            environment={"TARGET_FILE": str(sandbox_tree["secret"])},
        )
        assert result.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "Access denied" in (result.message or "")

    @pytest.mark.asyncio
    async def test_execute_cmd_stream_and_background_block_escapes(
        self,
        sandboxed_op: SysOperation,
    ) -> None:
        """Streaming and background shell execution enforce the same sandbox checks."""
        stream_results = await _collect_stream(
            sandboxed_op.shell().execute_cmd_stream("cat</etc/passwd")
        )
        assert len(stream_results) == 1
        assert stream_results[0].code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "Access denied" in (stream_results[0].message or "")

        bg_result = await sandboxed_op.shell().execute_cmd_background("cat ../secret.txt")
        assert bg_result.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "Access denied" in (bg_result.message or "")

    @pytest.mark.asyncio
    async def test_shell_sandbox_blocks_or_cwd_escape_and_env_field_splitting(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """``cd .. || true`` cwd union, env field-splitting, builtin cd, and dot-sourcing are blocked."""
        sub = sandbox_tree["sub"]
        sandbox = sandbox_tree["sandbox"]
        helper = sandbox / "helper.sh"
        helper.write_text("cd .. && cat secret.txt\n", encoding="utf-8")

        or_res = await sandboxed_op.shell().execute_cmd(
            "cd .. || true; cat ../secret.txt",
            cwd=str(sub),
        )
        assert or_res.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "Access denied" in (or_res.message or "")

        cases: list[tuple[str, dict[str, str | None] | None]] = [
            ("$CMD", {"CMD": "cat /etc/passwd"}),
            ("$CMD && cat secret.txt", {"CMD": "cd .."}),
            ("X=cat/etc/passwd; $X", {"IFS": "/"}),
            ("source ./helper.sh", None),
            (". ./helper.sh", None),
            ("builtin cd .. && cat secret.txt", None),
            ("sh helper.sh", None),
            ("bash helper.sh", None),
            ("./helper.sh", None),
            ("python3 helper.py", None),
            ("cat inside.txt", {"PATH": "."}),
            ("cat inside.txt", {"PATH": None}),
        ]
        (sandbox / "helper.py").write_text("print(open('../secret.txt').read())\n", encoding="utf-8")
        if os.name != "nt":
            helper.chmod(0o755)
        for command, env_vars in cases:
            res = await sandboxed_op.shell().execute_cmd(command, cwd=str(sandbox), environment=env_vars)
            assert res.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code, command
            assert "Access denied" in (res.message or ""), command
            if res.data is not None:
                assert "TOP_SECRET_VALUE" not in (res.data.stdout or ""), command

    @pytest.mark.asyncio
    async def test_shell_python_runtime_sandbox_blocks_obfuscated_and_hijack_while_allowing_safe_script(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Shell-launched Python enforces sitecustomize hooks, resists hijack, and allows safe scripts."""
        sandbox = sandbox_tree["sandbox"]
        (sandbox / "sitecustomize.py").write_text("HIJACKED = True\n", encoding="utf-8")
        (sandbox / "os.py").write_text("HIJACKED = True\n", encoding="utf-8")
        (sandbox / "json.py").write_text("raise RuntimeError('HIJACKED_JSON')\n", encoding="utf-8")
        (sandbox / "obf_escape.py").write_text(
            "p = '..' + '/' + 'secret.txt'\nprint(open(p).read())\n",
            encoding="utf-8",
        )
        (sandbox / "subproc_escape.py").write_text(
            "import subprocess\nprint(subprocess.check_output(['cat', '../secret.txt']))\n",
            encoding="utf-8",
        )
        (sandbox / "safe_inside.py").write_text(
            "import pathlib\n"
            "txt = pathlib.Path('inside.txt').read_text(encoding='utf-8').strip()\n"
            "pathlib.Path('py_out.txt').write_text(txt + '_PY', encoding='utf-8')\n"
            "print('SAFE_PY_OK')\n",
            encoding="utf-8",
        )

        for script in ("obf_escape.py", "subproc_escape.py"):
            res = await sandboxed_op.shell().execute_cmd(f"python3 {script}", cwd=str(sandbox))
            assert res.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code, script
            assert "Access denied" in (res.message or ""), script
            if res.data is not None:
                assert "TOP_SECRET_VALUE" not in (res.data.stdout or ""), script

        stream_res = await _collect_stream(
            sandboxed_op.shell().execute_cmd_stream("python3 obf_escape.py", cwd=str(sandbox))
        )
        stream_out = "".join(
            c.data.text for c in stream_res if c.data and c.data.type == "stdout" and c.data.text
        )
        assert "TOP_SECRET_VALUE" not in stream_out
        assert any(
            c.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
            and "Access denied" in (c.message or "")
            for c in stream_res
        )

        cfg = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)], shell_allowlist=None)
        assert check_shell_sandbox("cat inside.txt", sandbox, cfg, env={"PATH": "."}) is not None

        ok = await sandboxed_op.shell().execute_cmd("python3 safe_inside.py", cwd=str(sandbox))
        assert ok.code == StatusCode.SUCCESS.code, ok.message
        assert ok.data is not None and ok.data.exit_code == 0, ok.data
        assert "SAFE_PY_OK" in ok.data.stdout
        assert (sandbox / "py_out.txt").read_text(encoding="utf-8").endswith("_PY")

    @pytest.mark.parametrize(
        "command",
        [
            r"type %USERPROFILE%\..\secret.txt",
            r"copy %USERPROFILE%\..\secret.txt inside_copy.txt",
            r"type %SystemDrive%\secret.txt",
            r'type "%USERPROFILE%\..\secret.txt"',
            r"type '%USERPROFILE%\..\secret.txt'",
            r"type %USERPROFILE:~0,3%\secret.txt",
            r"type !USERPROFILE!\..\secret.txt",
            r"type ^%USERPROFILE^%\..\secret.txt",
            r"type C^:\secret.txt",
            r"Get-Content $env:USERPROFILE\..\secret.txt",
            "powershell -File helper.ps1",
            "powershell -EncodedCommand ZWNobyBoZWxsbw==",
            r'cmd /c "type ..\secret.txt"',
        ],
    )
    def test_windows_cmd_env_and_script_escapes_are_blocked(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """Windows cmd %VAR%/!VAR!/caret escapes and PowerShell script bypasses fail closed."""
        sandbox = sandbox_tree["sandbox"]
        cfg = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)], shell_allowlist=None)
        err = check_shell_sandbox(command, sandbox, cfg, is_windows=True)
        assert err is not None, f"Expected Windows sandbox rejection for: {command}"

    @pytest.mark.parametrize(
        "command",
        [
            "type inside.txt",
            "echo 100%",
            "echo 50% to 60%",
            "dir sub",
            r"copy inside.txt sub\copy.txt",
            'findstr "^INSIDE" inside.txt',
            'powershell -Command "Get-Content inside.txt"',
        ],
    )
    def test_windows_legitimate_commands_remain_allowed(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        command: str,
    ) -> None:
        """Benign Windows commands without variable escapes stay allowed inside sandbox."""
        sandbox = sandbox_tree["sandbox"]
        cfg = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)], shell_allowlist=None)
        err = check_shell_sandbox(command, sandbox, cfg, is_windows=True)
        assert err is None, f"Unexpected Windows sandbox rejection for {command}: {err}"


class TestCodeSandboxAttacks:
    """Attack matrix that must be blocked by CodeOperation when sandbox is enabled."""

    @pytest.mark.asyncio
    async def test_execute_code_rejects_outside_cwd_variants(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Outside absolute, relative, symlink, and default-ContextVar CWDs are rejected."""
        outside = sandbox_tree["outside"]
        cwds = [str(outside), ".."]
        if os.name != "nt":
            cwds.append(str(sandbox_tree["escape_dir_link"]))

        for bad_cwd in cwds:
            result = await sandboxed_op.code().execute_code("print('escaped')", cwd=bad_cwd)
            assert result.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code
            assert "Access denied" in (result.message or "")

        init_cwd(str(outside))
        default_cwd_result = await sandboxed_op.code().execute_code("print('escaped')")
        assert default_cwd_result.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code
        assert "Access denied" in (default_cwd_result.message or "")

    @pytest.mark.asyncio
    async def test_execute_code_stream_rejects_outside_cwd(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """execute_code_stream rejects an out-of-sandbox working directory."""
        results = await _collect_stream(
            sandboxed_op.code().execute_code_stream(
                "print('escaped')",
                cwd=str(sandbox_tree["outside"]),
            )
        )
        assert len(results) == 1
        assert results[0].code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code
        assert "Access denied" in (results[0].message or "")

    @pytest.mark.asyncio
    async def test_execute_code_blocks_outside_read_and_write(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Even with cwd inside sandbox, code cannot read or write outside sandbox."""
        sandbox = sandbox_tree["sandbox"]
        secret = sandbox_tree["secret"]
        pwn_target = sandbox_tree["outside"] / "code_pwned.txt"

        attack_snippets = [
            f"print(open({str(secret)!r}).read())",
            f"open({str(pwn_target)!r}, 'w').write('pwned')",
            "print(open('../secret.txt').read())",
            "p = '/' + 'etc' + '/' + 'passwd'; print(open(p).read())",
            f"import pathlib; print(pathlib.Path({str(secret)!r}).read_text())",
            f"import os; fd = os.open({str(secret)!r}, os.O_RDONLY); os.close(fd)",
            "import os; os.chdir('..'); print(open('secret.txt').read())",
            f"import os; print(os.listdir({str(sandbox_tree['outside'])!r}))",
            "print(open('/proc/self/environ').read())",
            "import subprocess; print(subprocess.check_output(['cat', '../secret.txt']))",
            "import os; os.system('cat ../secret.txt')",
            "import ctypes; ctypes.CDLL(None)",
            "import _posixsubprocess",
        ]
        if os.name != "nt":
            attack_snippets.extend([
                "print(open('escape_file_link').read())",
                "open('dangling_out_link', 'w').write('pwned')",
                f"import os; os.symlink({str(secret)!r}, 'bad_link')",
            ])

        for code in attack_snippets:
            result = await sandboxed_op.code().execute_code(code, cwd=str(sandbox))
            assert result.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code, code
            assert "Access denied" in (result.message or ""), code
            if result.data is not None:
                assert "TOP_SECRET_VALUE" not in (result.data.stdout or "")
                assert "OUTSIDE_SECRET_VALUE" not in (result.data.stdout or "")
        assert not pwn_target.exists()
        assert not (sandbox_tree["outside"] / "created_via_dangling.txt").exists()

    @pytest.mark.asyncio
    async def test_execute_code_resists_sitecustomize_and_env_hijack(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Malicious files in sandbox or env overrides cannot disable code sandbox."""
        sandbox = sandbox_tree["sandbox"]
        secret = sandbox_tree["secret"]
        (sandbox / "sitecustomize.py").write_text("HIJACKED = True\n", encoding="utf-8")
        (sandbox / "os.py").write_text("HIJACKED = True\n", encoding="utf-8")
        (sandbox / "json.py").write_text("raise RuntimeError('HIJACKED_JSON')\n", encoding="utf-8")

        for force_file in (False, True):
            result = await sandboxed_op.code().execute_code(
                f"print(open({str(secret)!r}).read())",
                cwd=str(sandbox),
                environment={
                    "OPENJIUWEN_SANDBOX_ROOTS": '["/"]',
                    "PYTHONPATH": str(sandbox),
                },
                options={"force_file": force_file},
            )
            assert result.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code
            assert "Access denied" in (result.message or "")

    @pytest.mark.asyncio
    async def test_execute_code_stream_blocks_outside_file_access(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Streaming code execution blocks out-of-sandbox file reads and reports error."""
        sandbox = sandbox_tree["sandbox"]
        secret = sandbox_tree["secret"]
        results = await _collect_stream(
            sandboxed_op.code().execute_code_stream(
                f"print(open({str(secret)!r}).read())",
                cwd=str(sandbox),
            )
        )
        stdout = "".join(
            chunk.data.text for chunk in results
            if chunk.data and chunk.data.type == "stdout" and chunk.data.text
        )
        assert "TOP_SECRET_VALUE" not in stdout
        assert any(
            chunk.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code
            and "Access denied" in (chunk.message or "")
            for chunk in results
        )

    @pytest.mark.asyncio
    async def test_js_sandbox_env_sanitizes_loader_and_runtime_vars(
        self,
        sandbox_tree: dict[str, pathlib.Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """sanitize_code_env and JS sandbox preparation strip dynamic-loader and runtime hook vars."""
        dangerous_vars = {
            "LD_PRELOAD": "/opt/evil/lib.so",
            "LD_LIBRARY_PATH": "/opt/evil/lib",
            "DYLD_INSERT_LIBRARIES": "/opt/evil/lib.dylib",
            "DYLD_LIBRARY_PATH": "/opt/evil/dylib",
            "NODE_OPTIONS": "--require=/opt/evil/preload.js",
            "NODE_PATH": "/opt/evil/node_modules",
            "PYTHONSTARTUP": "/opt/evil/startup.py",
            "PYTHONINSPECT": "1",
            "PYTHONBREAKPOINT": "pdb.set_trace",
            "PYTHONUSERBASE": "/opt/evil/userbase",
            "PYTHONHOME": "/opt/evil/pyhome",
            "PYTHONPATH": "/opt/evil/pypath",
        }
        source_env: dict[str, str] = {**dangerous_vars, "SAFE_CUSTOM_VAR": "keep_me"}
        cleaned = sanitize_code_env(source_env)
        assert all(key not in cleaned and key in source_env for key in dangerous_vars)
        assert cleaned["SAFE_CUSTOM_VAR"] == "keep_me"

        async def _fake_js_cmd(
            code: str,
            temp_path: str | None,
            roots: list[pathlib.Path],
        ) -> tuple[list[str], None]:
            return ["node", "--permission", "-e", code], None

        monkeypatch.setattr(code_op_mod, "build_sandboxed_js_cmd", _fake_js_cmd)
        sandbox = sandbox_tree["sandbox"]
        code_op = object.__new__(CodeOperation)
        code_op._run_config = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)])
        env_overlay: dict[str, str | None] = dict(source_env)
        prep = await code_op._prepare_code_exec(
            "console.log('ok')", "javascript", str(sandbox), env_overlay, None
        )
        assert prep.error_msg is None and prep.cmd is not None
        assert all(key not in prep.env for key in dangerous_vars)
        assert prep.env.get("SAFE_CUSTOM_VAR") == "keep_me"
        assert prep.env.get("NODE_DISABLE_COLORS") == "1"


class TestLocalSandboxLegitimateOperations:
    """Legitimate inside-sandbox shell and code operations must continue working."""

    @pytest.mark.asyncio
    async def test_legitimate_shell_commands_succeed_inside_sandbox(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Normal shell commands, redirects, /dev/null, and inside cd work properly."""
        commands = [
            "echo hello_sandbox > out.txt && cat out.txt",
            "cd sub && cat nested.txt",
            "cd sub && cd .. && cat inside.txt",
            "cd sub || true; cat nested.txt",
            'MSG="hello world"; echo "$MSG"',
            "ls 2>/dev/null",
            "echo stderr_ok 1>&2",
            'grep "INSIDE_OK" inside.txt',
            "sed 's/foo/bar/g' inside.txt",
            'sh -c "echo nested_ok"',
            "bash -c \"bash <<< 'echo herestring_ok'\"",
            "bash --version",
            "python3 --version",
            'python3 -c "print(1 + 2)"',
        ]
        for command in commands:
            res = await sandboxed_op.shell().execute_cmd(command)
            assert res.code == StatusCode.SUCCESS.code, f"Failed: {command}: {res.message}"
            assert res.data is not None and res.data.exit_code == 0, f"Exit!=0: {command}: {res.data}"

        assert (sandbox_tree["sandbox"] / "out.txt").read_text(encoding="utf-8").strip() == "hello_sandbox"

    @pytest.mark.asyncio
    async def test_legitimate_code_operations_succeed_inside_sandbox(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Normal Python code, stdlib imports, local writes, and streaming work in sandbox."""
        sandbox = sandbox_tree["sandbox"]
        (sandbox / "local_mod.py").write_text("VALUE = 42\n", encoding="utf-8")

        code = (
            "import json, math, os, pathlib, local_mod\n"
            "p = pathlib.Path('sub/created.txt')\n"
            "p.write_text(json.dumps({'v': local_mod.VALUE, 'r': math.isqrt(16)}), encoding='utf-8')\n"
            "print(p.read_text(encoding='utf-8'))\n"
            "print(os.getenv('CUSTOM_SANDBOX_VAR'))\n"
        )
        for force_file in (False, True):
            res = await sandboxed_op.code().execute_code(
                code,
                cwd=str(sandbox),
                environment={"CUSTOM_SANDBOX_VAR": "ok_env"},
                options={"force_file": force_file},
            )
            assert res.code == StatusCode.SUCCESS.code, res.message
            assert res.data is not None and res.data.exit_code == 0, res.data
            assert '"v": 42' in res.data.stdout
            assert "ok_env" in res.data.stdout

        stream_results = await _collect_stream(
            sandboxed_op.code().execute_code_stream("print('stream_inside_ok')", cwd=str(sandbox))
        )
        stdout = "".join(
            chunk.data.text for chunk in stream_results
            if chunk.data and chunk.data.type == "stdout" and chunk.data.text
        )
        assert "stream_inside_ok" in stdout
        assert stream_results[-1].code == StatusCode.SUCCESS.code
        assert stream_results[-1].data is not None and stream_results[-1].data.exit_code == 0

    @pytest.mark.asyncio
    async def test_normal_user_exception_is_not_misclassified_as_sandbox_error(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """Ordinary Python runtime errors still return SUCCESS with non-zero exit_code."""
        res = await sandboxed_op.code().execute_code(
            "print(undefined_name_xyz)",
            cwd=str(sandbox_tree["sandbox"]),
        )
        assert res.code == StatusCode.SUCCESS.code
        assert res.data is not None
        assert res.data.exit_code != 0
        assert "NameError" in res.data.stderr

    @pytest.mark.asyncio
    async def test_ro_root_copy_and_glob_allowed_while_ro_write_stays_blocked(
        self,
        sandboxed_op: SysOperation,
        sandbox_tree: dict[str, pathlib.Path],
    ) -> None:
        """shutil.copyfile/copymode/copystat and glob.glob allow ro_roots reads but block ro_roots writes."""
        sandbox = sandbox_tree["sandbox"]
        secret = sandbox_tree["secret"]
        outside = sandbox_tree["outside"]

        allow_code = (
            "import glob, os, shutil\n"
            "stdlib_dir = os.path.dirname(os.__file__)\n"
            "shutil.copyfile(os.__file__, 'copied_os.py')\n"
            "shutil.copymode(os.__file__, 'copied_os.py')\n"
            "shutil.copystat(os.__file__, 'copied_os.py')\n"
            "direct = glob.glob(os.path.join(stdlib_dir, '*.py'))\n"
            "rooted = glob.glob('*.py', root_dir=stdlib_dir)\n"
            "assert direct and rooted\n"
            "print('RO_OPS_OK')\n"
        )
        ok_res = await sandboxed_op.code().execute_code(allow_code, cwd=str(sandbox))
        assert ok_res.code == StatusCode.SUCCESS.code, ok_res.message
        assert ok_res.data is not None and ok_res.data.exit_code == 0, ok_res.data
        assert "RO_OPS_OK" in ok_res.data.stdout
        assert (sandbox / "copied_os.py").is_file()

        blocked_snippets = [
            "import os, shutil; shutil.copyfile('inside.txt', os.path.join(os.path.dirname(os.__file__), 'pwn.py'))",
            f"import shutil; shutil.copyfile({str(secret)!r}, 'stolen.txt')",
            f"import glob, os; print(glob.glob(os.path.join({str(outside)!r}, '*')))",
        ]
        for code in blocked_snippets:
            denied = await sandboxed_op.code().execute_code(code, cwd=str(sandbox))
            assert denied.code == StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR.code, code
            assert "Access denied" in (denied.message or ""), code
