"""Cache isolation for Symphony's configurable prompt directory."""

import pytest

from openjiuwen.symphony.retrieval.common import prompts


@pytest.fixture(autouse=True)
def reset_prompt_cache(monkeypatch):
    monkeypatch.delenv("SYMPHONY_PROMPT_DIR", raising=False)
    prompts.clear_cache()
    yield
    prompts.clear_cache()


def test_switching_directories_does_not_reuse_the_previous_prompt(tmp_path, monkeypatch):
    filename = prompts.INDEXING_YAML
    builtin = prompts.get_prompt(filename, "group_discovery")
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / filename).write_text(f"group_discovery: {name}", encoding="utf-8")
        monkeypatch.setenv("SYMPHONY_PROMPT_DIR", str(directory))
        assert prompts.get_prompt(filename, "group_discovery") == name

    monkeypatch.delenv("SYMPHONY_PROMPT_DIR")
    assert prompts.get_prompt(filename, "group_discovery") == builtin


def test_relative_prompt_directory_follows_working_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("SYMPHONY_PROMPT_DIR", "prompts")
    for name in ("one", "two"):
        directory = tmp_path / name / "prompts"
        directory.mkdir(parents=True)
        (directory / "custom.yaml").write_text(f"message: {name}", encoding="utf-8")
        monkeypatch.chdir(directory.parent)
        assert prompts.get_prompt("custom.yaml", "message") == name


def test_same_directory_stays_cached_until_cleared(tmp_path, monkeypatch):
    monkeypatch.setenv("SYMPHONY_PROMPT_DIR", str(tmp_path))
    path = tmp_path / "custom.yaml"
    path.write_text("message: original", encoding="utf-8")
    assert prompts.get_prompt(path.name, "message") == "original"
    path.write_text("message: updated", encoding="utf-8")
    assert prompts.get_prompt(path.name, "message") == "original"
    prompts.clear_cache()
    assert prompts.get_prompt(path.name, "message") == "updated"


def test_empty_override_directory_falls_back_to_builtin(tmp_path, monkeypatch):
    expected = prompts.get_prompt(prompts.INDEXING_YAML, "group_discovery")
    monkeypatch.setenv("SYMPHONY_PROMPT_DIR", str(tmp_path))
    assert prompts.get_prompt(prompts.INDEXING_YAML, "group_discovery") == expected
