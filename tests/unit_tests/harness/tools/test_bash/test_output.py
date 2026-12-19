# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import getpass
import os
import stat
import tempfile
from pathlib import Path

import pytest

from openjiuwen.harness.tools.shell.bash import _output as bash_output
from openjiuwen.harness.tools.shell.bash._output import (
    _output_dir,
    _output_dir_name,
    persist_large_output,
    truncate_output,
)
from openjiuwen.harness.tools.shell.powershell import _output as powershell_output

requires_posix_modes = pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX permission bits are not enforced on Windows",
)


@pytest.fixture
def temp_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the process temporary directory at an isolated tmp_path."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    # gettempdir() memoises its answer; clear it so the env var is re-read.
    monkeypatch.setattr(tempfile, "tempdir", None)
    return tmp_path


class TestTruncateOutput:

    def test_short_text_unchanged(self) -> None:
        text = "hello world"
        assert truncate_output(text, 1000) == text

    def test_exact_limit_unchanged(self) -> None:
        text = "x" * 100
        assert truncate_output(text, 100) == text

    def test_long_text_has_gap_marker(self) -> None:
        text = "x" * 500
        result = truncate_output(text, 250)
        assert "lines omitted" in result

    def test_head_and_tail_preserved(self) -> None:
        lines = [f"line-{i}" for i in range(100)]
        text = "\n".join(lines)
        result = truncate_output(text, 200)
        assert result.startswith("line-0")
        assert "line-99" in result
        assert "lines omitted" in result

    def test_total_length_reasonable(self) -> None:
        text = "x" * 500
        result = truncate_output(text, 250)
        # head(200) + gap marker + tail(50) + newlines — should be in reasonable range
        assert len(result) < 300

    def test_empty_text(self) -> None:
        assert truncate_output("", 100) == ""

    def test_custom_head_ratio(self) -> None:
        text = "A" * 300 + "B" * 300
        result = truncate_output(text, 200, head_ratio=0.5)
        assert result.startswith("A")
        assert result.endswith("B" * 100)

    def test_multiline_omitted_count(self) -> None:
        lines = [f"L{i}" for i in range(50)]
        text = "\n".join(lines)
        result = truncate_output(text, 60)
        # the gap marker should report how many newlines were in the omitted region
        assert "lines omitted" in result


class TestPersistLargeOutput:
    """The persisted-output directory lives in a world-writable temp root.

    A fixed name there belongs to whichever OS account created it first,
    so the name has to be scoped to the current user and the directory
    has to be owner-only.
    """

    def test_directory_name_carries_the_uid(self, temp_root: Path) -> None:
        getuid = getattr(os, "getuid", None)
        if getuid is None:
            pytest.skip("os.getuid is unavailable on this platform")
        assert _output_dir_name().endswith(f"-{getuid()}")

    def test_directory_name_falls_back_to_the_login_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Windows exposes no getuid; the login name stands in for it.
        monkeypatch.delattr(os, "getuid", raising=False)
        monkeypatch.setattr(getpass, "getuser", lambda: "Some User\\name")
        name = _output_dir_name()
        assert name.endswith("-Some_User_name")

    @pytest.mark.parametrize("failure", [ImportError, KeyError, OSError])
    def test_directory_name_survives_an_unreadable_login_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
        failure: type[Exception],
    ) -> None:
        """getuser() raises where no account name is discoverable at all.

        It reads four environment variables and then the password database.
        A stripped container or a service context can satisfy neither, and it
        raises there rather than returning an empty string. Persisting output
        must degrade to one shared name, which is what this module used before
        the per-user suffix, rather than fail.
        """
        monkeypatch.delattr(os, "getuid", raising=False)

        def _raise() -> str:
            raise failure("no account name is discoverable")

        monkeypatch.setattr(getpass, "getuser", _raise)

        assert _output_dir_name().endswith("-unknown")

    def test_persisted_path_is_inside_the_per_user_directory(self, temp_root: Path) -> None:
        path, size = persist_large_output("output body", "")
        parent = Path(path).parent
        assert parent == temp_root / _output_dir_name()
        assert parent.parent == temp_root
        assert size == len(b"output body")

    @requires_posix_modes
    def test_directory_is_owner_only(self, temp_root: Path) -> None:
        persist_large_output("output body", "")
        directory = temp_root / _output_dir_name()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    @requires_posix_modes
    def test_pre_existing_directory_is_tightened(self, temp_root: Path) -> None:
        directory = temp_root / _output_dir_name()
        directory.mkdir(parents=True)
        directory.chmod(0o755)
        persist_large_output("output body", "")
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    def test_identical_content_reuses_the_same_path(self, temp_root: Path) -> None:
        first, _ = persist_large_output("same body", "same error")
        second, _ = persist_large_output("same body", "same error")
        assert first == second
        # Content-addressed names are what lets a path survive a restart.
        assert Path(first).read_text(encoding="utf-8").startswith("same body")

    def test_differing_content_yields_distinct_paths(self, temp_root: Path) -> None:
        first, _ = persist_large_output("body one", "")
        second, _ = persist_large_output("body two", "")
        assert first != second

    def test_temp_dir_override_relocates_the_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # The directory is resolved per call, so the temp root is honoured
        # even though it is only known after import time.
        first_root = tmp_path / "first"
        second_root = tmp_path / "second"
        first_root.mkdir()
        second_root.mkdir()

        monkeypatch.setenv("TMPDIR", str(first_root))
        monkeypatch.setattr(tempfile, "tempdir", None)
        first, _ = persist_large_output("relocated body", "")

        monkeypatch.setenv("TMPDIR", str(second_root))
        monkeypatch.setattr(tempfile, "tempdir", None)
        second, _ = persist_large_output("relocated body", "")

        assert Path(first).parent.parent == first_root
        assert Path(second).parent.parent == second_root
        assert Path(first).name == Path(second).name

    def test_recreates_the_directory_after_external_cleanup(self, temp_root: Path) -> None:
        first, _ = persist_large_output("output body", "")
        Path(first).unlink()
        (temp_root / _output_dir_name()).rmdir()
        second, _ = persist_large_output("output body", "")
        assert Path(second).exists()

    def test_chmod_failure_is_logged_and_not_raised(
        self,
        monkeypatch: pytest.MonkeyPatch,
        temp_root: Path,
    ) -> None:
        # A temp root mounted without permission support must not break the tool.
        warnings: list[tuple] = []

        def fail_chmod(self: Path, mode: int, **kwargs: object) -> None:
            raise OSError("chmod is unsupported here")

        class RecordingLogger:
            @staticmethod
            def warning(*args: object) -> None:
                warnings.append(args)

        monkeypatch.setattr(Path, "chmod", fail_chmod)
        monkeypatch.setattr(os, "fchmod", fail_chmod, raising=False)
        monkeypatch.setattr(bash_output, "sys_operation_logger", RecordingLogger)

        path, _ = persist_large_output("output body", "")

        assert Path(path).exists()
        assert len(warnings) == 1

    def test_output_dir_returns_an_existing_directory(self, temp_root: Path) -> None:
        directory = _output_dir()
        assert directory.is_dir()
        assert directory.name == _output_dir_name()

    @pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs a privilege on Windows")
    def test_pre_planted_symlink_is_refused_and_left_alone(self, temp_root: Path) -> None:
        # Another account can create the predictable name first, pointing at a directory of its choosing.
        target = temp_root / "elsewhere"
        target.mkdir()
        target.chmod(0o755)
        (temp_root / _output_dir_name()).symlink_to(target, target_is_directory=True)

        with pytest.raises(PermissionError, match="symlink"):
            _output_dir()

        assert stat.S_IMODE(target.stat().st_mode) == 0o755
        assert list(target.iterdir()) == []

    def test_directory_owned_by_another_account_is_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
        temp_root: Path,
    ) -> None:
        getuid = getattr(os, "getuid", None)
        if getuid is None:
            pytest.skip("os.getuid is unavailable on this platform")
        # Run as a fake uid, so the directory under its name is owned by the real, other account.
        fake_uid = getuid() + 1
        monkeypatch.setattr(os, "getuid", lambda: fake_uid)
        (temp_root / _output_dir_name()).mkdir()

        with pytest.raises(PermissionError, match="owned by this account"):
            _output_dir()

    def test_own_existing_directory_is_reused(self, temp_root: Path) -> None:
        first = _output_dir()
        (first / "kept.txt").write_text("kept", encoding="utf-8")
        assert _output_dir() == first
        assert (first / "kept.txt").exists()


# Both shell tools render results the same way; the command lives in the model's
# tool call, so the result must not echo it back.
@pytest.mark.parametrize("module", [bash_output, powershell_output], ids=["bash", "powershell"])
class TestRenderToolContent:

    @staticmethod
    def _output(module, stdout="", stderr="", exit_code=0, warning=None, max_output_chars=30000):
        return module.CommandOutput(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            warning=warning,
            max_output_chars=max_output_chars,
        )

    def test_sections_without_command_echo(self, module) -> None:
        content, is_error = module.render_tool_content(self._output(module, stdout="a\nb\n"), False)
        assert content == "Stdout: a\nb\n\nStderr: (empty)\nExit Code: 0"
        assert is_error is False

    def test_empty_streams_and_error_flag(self, module) -> None:
        content, is_error = module.render_tool_content(
            self._output(module, stderr="boom\n", exit_code=2), True,
        )
        assert content == "Stdout: (empty)\n\nStderr: boom\nExit Code: 2"
        assert is_error is True

    def test_warning_is_prepended(self, module) -> None:
        content, _ = module.render_tool_content(self._output(module, stdout="ok", warning="Warning: risky"), False)
        assert content == "Warning: risky\nStdout: ok\n\nStderr: (empty)\nExit Code: 0"

    def test_oversized_output_is_persisted_without_echo(self, module) -> None:
        content, _ = module.render_tool_content(self._output(module, stdout="x" * 50, max_output_chars=10), False)
        assert content.startswith("Stdout: <persisted-output>")
        assert content.endswith("Stderr: (empty)\nExit Code: 0")

    def test_partial_output_on_failure(self, module) -> None:
        content = module.render_partial_on_failure(self._output(module, stdout="half", exit_code=-1), "Timed out")
        assert content == "Timed out\nStdout: half\n\nStderr: (empty)\nExit Code: -1"
        assert module.render_partial_on_failure(self._output(module), "Timed out") is None
