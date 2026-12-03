"""Freeze local page dependencies and source evidence for an evaluation."""

import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import source_context, source_hashes
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid, write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash

_REFERENCES = re.compile(
    r"""(?P<attribute>\b(?:src|href)\s*=\s*["'])(?P<path>[^"']+)(?P<end>["'])|"""
    r"""(?P<css>url\(\s*["']?)(?P<url>[^)'"\s]+)(?P<close>["']?\s*\))""",
    re.I,
)


class FrozenInputs:
    """Copy the local resource graph and detect changes to original or frozen files."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.copied = {}
        self.hashes = {}
        self.context = None

    def copy_page(self, source, name=None):
        source = Path(source).resolve()
        if source in self.copied:
            return self.copied[source]
        digest = file_hash(source)
        target = self.directory / (name or f"resources/{digest}_{source.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        self.copied[source] = target
        self.hashes[source] = digest
        if source.suffix.lower() in {".html", ".css", ".svg"}:
            text = source.read_text(encoding="utf-8")

            def replace(match):
                value = match.group("path") or match.group("url")
                parsed = urlparse(value)
                if parsed.scheme not in {"", "file"} or not parsed.path or value.startswith("#"):
                    return match.group(0)
                # href anchors and external hyperlinks are not local render dependencies.
                if parsed.scheme == "file":
                    path = Path(url2pathname(parsed.path))
                else:
                    path = source.parent / unquote(parsed.path)
                if not path.is_file():
                    if match.group("attribute") and match.group("attribute").lower().startswith("href"):
                        return match.group(0)
                    raise invalid(f"Local render dependency is unavailable: {path}")
                copied = self.copy_page(path)
                uri = copied.resolve().as_uri() + ("#" + parsed.fragment if parsed.fragment else "")
                return (
                    (match.group("attribute") or match.group("css"))
                    + uri
                    + (match.group("end") or match.group("close"))
                )

            target.write_text(_REFERENCES.sub(replace, text), encoding="utf-8")
        else:
            shutil.copyfile(source, target)
        self.hashes[target] = file_hash(target)
        return target

    def freeze_source(self, run_path):
        context = source_context(run_path, Path(__file__).parent)
        self.context = (Path(run_path), context)
        destination = self.directory / "source_run"
        destination.mkdir(parents=True)
        source = Path(context["source_dir"])
        shutil.copytree(source, destination / "source_pack")
        write_json(destination / "blueprint.json", context["blueprint"])
        write_json(
            destination / "run_manifest.json",
            {
                "case": context["case_id"],
                "blueprint": "blueprint.json",
                "source_dir": "source_pack",
            },
        )
        write_json(
            destination / "judge_context.json",
            {
                "source_dir": "source_pack",
                "blueprint": context["blueprint"],
                "source_hashes": source_hashes(destination / "source_pack"),
            },
        )
        for path in destination.rglob("*"):
            if path.is_file():
                self.hashes[path] = file_hash(path)
        return destination

    def track_snapshot(self, snapshot):
        """Verify captured artifact files without re-rendering them."""
        for name, key in (("source", "html_sha256"), ("png", "png_sha256")):
            path = Path(snapshot[name])
            expected = snapshot[key]
            if file_hash(path) != expected:
                raise invalid(f"Evaluation input changed: {path}")
            self.hashes[path] = expected

    def verify(self):
        for path, expected in self.hashes.items():
            if file_hash(path) != expected:
                raise invalid(f"Evaluation input changed: {path}")
        if self.context:
            run_path, expected = self.context
            if source_context(run_path, Path(__file__).parent) != expected:
                raise invalid("Source context changed during evaluation")
