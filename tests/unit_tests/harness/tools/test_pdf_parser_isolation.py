"""Real subprocess tests for the bounded ReadFileTool PDF parser."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from openjiuwen.harness.tools import pdf_parser


def _text_pdf(page_count: int, fragments: int) -> bytes:
    """Build a valid PDF with real text operators (no reportlab dependency)."""
    content = bytearray(b"BT /F1 4 Tf\n")
    for page in range(page_count):
        for index in range(fragments):
            x = (index * 37 + page * 11) % 580 + 3
            y = (index * 53 + page * 17) % 760 + 10
            content.extend(f"1 0 0 1 {x} {y} Tm (VISIT REF {page}-{index}) Tj\n".encode("ascii"))
    content.extend(b"ET\n")
    # Object 1 catalog, 2 pages, 3 font, 4.. pages, last one shared content stream.
    page_ids = list(range(4, 4 + page_count))
    content_id = 4 + page_count
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for _page_id in page_ids:
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
    objects.append(b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + bytes(content) + b"endstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_fast_real_pdf_worker_returns_original_text_shape(tmp_path):
    pdf = tmp_path / "real.pdf"
    Image.new("RGB", (24, 24), (210, 220, 230)).save(pdf, "PDF")
    content = asyncio.run(
        pdf_parser.run_pdf_extraction(
            pdf.read_bytes(),
            None,
            max_tokens=25_000,
            max_pages=20,
            inline_threshold=100,
            native_multimodal=False,
            timeout_s=10.0,
        )
    )
    assert content.startswith("## Page 1")


def test_real_slow_pdf_is_killed_at_budget_and_raises_recoverable_code(monkeypatch):
    payload = _text_pdf(page_count=1, fragments=60_000)
    created = []
    original_spawn = pdf_parser.asyncio.create_subprocess_exec

    async def _recording_spawn(*args, **kwargs):
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(pdf_parser.asyncio, "create_subprocess_exec", _recording_spawn)
    started = time.monotonic()
    with pytest.raises(pdf_parser.PdfParseTimeoutError) as exc_info:
        asyncio.run(
            pdf_parser.run_pdf_extraction(
                payload,
                "1",
                max_tokens=10_000_000,
                max_pages=20,
                inline_threshold=100,
                native_multimodal=False,
                timeout_s=0.5,
            )
        )
    elapsed = time.monotonic() - started
    message = str(exc_info.value)
    assert pdf_parser.PDF_PARSE_TIMEOUT_CODE in message
    assert "smaller pages range" in message
    assert "process was terminated" in message
    assert elapsed < 5.0
    assert len(created) == 1
    assert created[0].returncode is not None, "worker must be killed and reaped at the deadline"


def test_cancelling_read_reaps_worker(monkeypatch):
    payload = _text_pdf(page_count=1, fragments=60_000)
    spawned = asyncio.Event()
    created = []
    original_spawn = pdf_parser.asyncio.create_subprocess_exec

    async def _recording_spawn(*args, **kwargs):
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        spawned.set()
        return proc

    monkeypatch.setattr(pdf_parser.asyncio, "create_subprocess_exec", _recording_spawn)

    async def _scenario():
        task = asyncio.create_task(
            pdf_parser.run_pdf_extraction(
                payload,
                "1",
                max_tokens=10_000_000,
                max_pages=20,
                inline_threshold=100,
                native_multimodal=False,
                timeout_s=30.0,
            )
        )
        await asyncio.wait_for(spawned.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_scenario())
    assert len(created) == 1
    assert created[0].returncode is not None, "outer cancellation must not orphan the parser process"


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), "not-a-number", None])
def test_invalid_timeout_uses_default_not_unbounded(monkeypatch, bad):
    monkeypatch.delenv(pdf_parser.PDF_PARSE_TIMEOUT_ENV, raising=False)
    value = pdf_parser.resolve_pdf_parse_timeout_s(bad)
    assert value == pdf_parser.DEFAULT_PDF_PARSE_TIMEOUT_S


def test_env_timeout_is_configurable_and_finite(monkeypatch):
    monkeypatch.setenv(pdf_parser.PDF_PARSE_TIMEOUT_ENV, "12.5")
    assert pdf_parser.resolve_pdf_parse_timeout_s(None) == 12.5
    assert pdf_parser.resolve_pdf_parse_timeout_s(2.0) == 2.0


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_worker_result_survives_unicode_line_separators(separator):
    content = f"before{separator}after\nsecond line"
    frame = (
        pdf_parser._RESULT_PREFIX
        + json.dumps({"ok": True, "content": content, "elapsed_s": 0.01}, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    assert pdf_parser._parse_worker_output(frame, b"", 0) == content


def test_module_logger_uses_unified_logging_backend():
    from openjiuwen.core.common.logging import logger as unified_logger

    assert pdf_parser.logger is unified_logger


def test_frozen_host_launches_worker_via_module_entry(monkeypatch):
    monkeypatch.setattr(pdf_parser.sys, "frozen", True, raising=False)
    cmd = pdf_parser._worker_command("/frozen/jiuwenswarm", ["--max-tokens", "10"])
    assert cmd == [
        "/frozen/jiuwenswarm",
        "-m",
        "openjiuwen.harness.pdf_extract",
        "--max-tokens",
        "10",
    ]


def test_source_worker_launches_isolated_with_loaded_package_root(monkeypatch):
    monkeypatch.delattr(pdf_parser.sys, "frozen", raising=False)
    cmd = pdf_parser._worker_command("/usr/bin/python", ["--max-tokens", "10"])
    assert cmd[:4] == ["/usr/bin/python", "-I", "-c", pdf_parser._WORKER_BOOTSTRAP]
    expected_root = str(Path(pdf_parser.openjiuwen.__path__[0]).resolve().parent)
    assert cmd[4:] == [expected_root, "--max-tokens", "10"]


def test_real_worker_ignores_workspace_shadow_package(tmp_path, monkeypatch):
    payload = _text_pdf(page_count=1, fragments=20)
    workspace = tmp_path / "workspace"
    fake_package = workspace / "openjiuwen" / "harness"
    fake_package.mkdir(parents=True)
    (workspace / "openjiuwen" / "__init__.py").write_text("", encoding="utf-8")
    (fake_package / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "hijacked.txt"
    (fake_package / "pdf_extract.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('hijacked', encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    content = asyncio.run(
        pdf_parser.run_pdf_extraction(
            payload,
            None,
            max_tokens=25000,
            max_pages=20,
            inline_threshold=100,
            native_multimodal=False,
            timeout_s=10.0,
        )
    )
    assert content.startswith("## Page 1")
    assert not marker.exists()


def test_real_lightweight_module_entry_keeps_stdout_protocol_only():
    payload = _text_pdf(page_count=1, fragments=20)
    cmd = [
        sys.executable,
        "-m",
        "openjiuwen.harness.pdf_extract",
        "--max-tokens",
        "25000",
        "--max-pages",
        "20",
        "--inline-threshold",
        "100",
        "--pages=1",
    ]
    proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=20)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stdout.startswith(pdf_parser._RESULT_PREFIX.encode("ascii"))
    assert proc.stdout.count(b"\n") == 1
    assert b"Registered connector pool" not in proc.stdout
    assert b"RuntimeWarning" not in proc.stderr
    result = json.loads(proc.stdout.decode("utf-8").removeprefix(pdf_parser._RESULT_PREFIX))
    assert result["ok"] is True
    assert result["content"].startswith("## Page 1")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("3", 3), ("0", 1), ("-2", 1), ("not-a-number", 2), ("2.5", 2), (None, 2)],
)
def test_pdf_worker_concurrency_resolution(monkeypatch, raw, expected):
    monkeypatch.delenv(pdf_parser.PDF_WORKER_CONCURRENCY_ENV, raising=False)
    assert pdf_parser.resolve_pdf_worker_concurrency(raw) == expected


def test_env_pdf_worker_concurrency_is_configurable(monkeypatch):
    monkeypatch.setenv(pdf_parser.PDF_WORKER_CONCURRENCY_ENV, "4")
    assert pdf_parser.resolve_pdf_worker_concurrency() == 4


def test_concurrent_pdf_reads_are_capped_by_worker_semaphore(monkeypatch):
    limit = 3
    monkeypatch.setattr(pdf_parser, "PDF_WORKER_CONCURRENCY", limit)
    active = 0
    max_active = 0
    spawned = 0

    async def _scenario():
        nonlocal active, max_active, spawned
        release = asyncio.Event()
        saturated = asyncio.Event()
        frame = (
            pdf_parser._RESULT_PREFIX
            + json.dumps({"ok": True, "content": "extracted", "elapsed_s": 0.01}, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")

        class _FakeProc:
            pid = 4242
            returncode = None

            async def communicate(self, input=None):
                nonlocal active
                try:
                    await release.wait()
                finally:
                    active -= 1
                self.returncode = 0
                return frame, b""

            async def wait(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        async def _fake_spawn(*args, **kwargs):
            nonlocal active, max_active, spawned
            spawned += 1
            active += 1
            max_active = max(max_active, active)
            if active == limit:
                saturated.set()
            return _FakeProc()

        async def _run_one():
            return await pdf_parser.run_pdf_extraction(
                b"%PDF-1.4 fake",
                None,
                max_tokens=1000,
                max_pages=20,
                inline_threshold=100,
                native_multimodal=False,
                timeout_s=30.0,
            )

        monkeypatch.setattr(pdf_parser.asyncio, "create_subprocess_exec", _fake_spawn)
        tasks = [asyncio.create_task(_run_one()) for _ in range(8)]
        try:
            await asyncio.wait_for(saturated.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            assert active == limit
            assert max_active == limit
        finally:
            release.set()
        assert await asyncio.gather(*tasks) == ["extracted"] * 8
        assert spawned == 8
        assert max_active == limit

    asyncio.run(_scenario())
