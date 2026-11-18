"""Local evaluation fixtures; no live model credentials required."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def deck(tmp_path):
    source = tmp_path / "deck"
    (source / "slide_code").mkdir(parents=True)
    (source / "source_pack").mkdir()
    (source / "source_pack/paper_full.md").write_text("# Architecture\nAn agent has three layers.\n", encoding="utf-8")
    (source / "blueprint.json").write_text(
        json.dumps(
            {"slides": [{"slide_id": 1, "role": "method", "primary_proposition": "An agent has three layers."}]}
        ),
        encoding="utf-8",
    )
    (source / "run_manifest.json").write_text(
        json.dumps(
            {
                "case": "test",
                "blueprint": "blueprint.json",
                "source_dir": "source_pack",
            }
        ),
        encoding="utf-8",
    )
    (source / "slide_code/slide_01.html").write_text(
        "<!doctype html><html><head><style>body {margin:40px;background:white;color:black;}"
        "h1 {font:36px Arial;}p {font:24px Arial;}</style></head><body>"
        '<h1 id="title">Architecture</h1><p id="claim">An agent has three layers.</p></body></html>',
        encoding="utf-8",
    )
    return source


@pytest.fixture
def browser_available():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Install Chromium with python -m playwright install chromium")


@pytest.fixture
def passing_content(monkeypatch):
    """Exercise the real source store and probe runner with a fake model transport."""
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import coordinator, model_client, worker

    monkeypatch.setattr(model_client, "get_client", lambda api: object())

    def call_once(client, system_prompt, content):
        client.calls.append({"status": "completed", "input_tokens": 10, "output_tokens": 5})
        return json.dumps({"probe_id": client.probe_id, "issues": []})

    monkeypatch.setattr(worker.LoggedProbeClient, "_call_once", call_once)

    def subprocess_run(command, **kwargs):
        worker.run(json.loads(Path(command[-1]).read_text(encoding="utf-8")))

    monkeypatch.setattr(coordinator.subprocess, "run", subprocess_run)
