"""Bounded run-owned image inputs for PersonalContext providers."""

from __future__ import annotations

import base64
import hashlib
import html
import io
from itertools import islice
import posixpath
import re
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import aiohttp

from openjiuwen.harness.personal_context.path_safety import (
    assert_existing_chain_is_plain, service_storage_segment, service_storage_segment_is_safe,
)
from openjiuwen.harness.personal_context.visual_io import (
    check_visual_io, run_visual_io, visual_io_cancelled, visual_run_is_open,
)

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_RUN_IMAGE_BYTES = 64 * 1024 * 1024
MAX_ITEM_IMAGES = 8
MAX_RUN_IMAGES = 128


def visual_run_root(home: Path, service_id: str, run_id: str) -> Path:
    """Return a run directory without creating it."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        raise ValueError("invalid visual run id")
    root = home.absolute() / "state" / "vision-inputs" / service_storage_segment(service_id) / run_id
    assert_existing_chain_is_plain(root, stop=home)
    return root


def image_mime(data: bytes) -> str:
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 20_000_000 or image.format not in {"PNG", "JPEG"}:
                raise ValueError("unsupported or oversized image")
            return "image/png" if image.format == "PNG" else "image/jpeg"
    except Image.DecompressionBombError as exc:
        raise ValueError("image dimensions exceed limit") from exc


def _bounded_read(path: Path) -> bytes:
    check_visual_io()
    if not path.is_file():
        raise ValueError("image is not a regular file")
    with path.open("rb") as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds size limit")
    image_mime(data)
    return data


def read_visual_asset(image: dict[str, object], *, home: Path, service_id: str, run_id: str) -> bytes:
    root = visual_run_root(home, service_id, run_id)
    path = Path(str(image.get("path", ""))).absolute()
    if not path.is_relative_to(root):
        raise ValueError("image is outside this run")
    assert_existing_chain_is_plain(path, stop=home)
    path = path.resolve(strict=True)
    if not path.is_relative_to(root.resolve(strict=True)):
        raise ValueError("image is outside this run")
    data = _bounded_read(path)
    if image_mime(data) != image.get("mime_type"):
        raise ValueError("image encoding does not match its description")
    return data


def store_visual_asset(data: bytes, *, home: Path, service_id: str, run_id: str,
                       image_id: str, caption: str = "", page: int | None = None) -> dict[str, object]:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds size limit")
    check_visual_io()
    mime = image_mime(data)
    root = visual_run_root(home, service_id, run_id)
    check_visual_io()
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    path = root / (digest + (".png" if mime == "image/png" else ".jpg"))
    assert_existing_chain_is_plain(path, stop=home)
    if not path.exists():
        entries = list(islice(root.iterdir(), MAX_RUN_IMAGES + 1))
        if len(entries) >= MAX_RUN_IMAGES:
            raise ValueError("run has too many images")
        for entry in entries:
            assert_existing_chain_is_plain(entry, stop=home)
        total = sum(entry.stat().st_size for entry in entries if entry.is_file())
        if total + len(data) > MAX_RUN_IMAGE_BYTES:
            raise ValueError("run images exceed size limit")
        check_visual_io()
        with path.open("xb") as stream:
            check_visual_io()
            stream.write(data)
    result: dict[str, object] = {"id": image_id, "path": str(path), "mime_type": mime}
    if caption:
        result["caption"] = caption[:512]
    if page is not None:
        result["page"] = page
    return result


def cleanup_visual_inputs(home: Path, service_id: str, run_id: str) -> None:
    root = visual_run_root(home, service_id, run_id)
    deadline = time.monotonic() + 0.5
    if root.exists():
        for path in islice(root.iterdir(), MAX_RUN_IMAGES):
            if time.monotonic() >= deadline:
                return
            assert_existing_chain_is_plain(path, stop=home)
            if not path.is_file():
                raise ValueError("unexpected directory in image inputs")
            path.unlink()
        root.rmdir()


def cleanup_stale_visual_inputs(home: Path) -> None:
    """Best-effort startup cleanup before any provider runs, bounded by work count.

    The cooperative deadline limits additional operations, not an individual OS
    filesystem call. Failures must never prevent ordinary runtime startup.
    """
    root = home.absolute() / "state" / "vision-inputs"
    deadline = time.monotonic() + 0.5
    remaining = MAX_RUN_IMAGES
    try:
        assert_existing_chain_is_plain(root, stop=home)
        if not root.is_dir():
            return
        for service in islice(root.iterdir(), MAX_RUN_IMAGES):
            if time.monotonic() >= deadline or remaining <= 0:
                return
            assert_existing_chain_is_plain(service, stop=home)
            if not service.is_dir() or not service_storage_segment_is_safe(service.name):
                continue
            for run in islice(service.iterdir(), MAX_RUN_IMAGES):
                if time.monotonic() >= deadline or remaining <= 0:
                    return
                assert_existing_chain_is_plain(run, stop=home)
                if not run.is_dir() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run.name):
                    continue
                if visual_run_is_open(home, service.name, run.name, storage_segment=True):
                    continue
                for image in islice(run.iterdir(), remaining):
                    if time.monotonic() >= deadline:
                        return
                    remaining -= 1
                    assert_existing_chain_is_plain(image, stop=home)
                    if image.is_file():
                        image.unlink()
                try:
                    run.rmdir()
                except OSError:
                    pass
    except (OSError, ValueError):
        return


def _image_parts(markdown: str):
    """Find actual images using CommonMark, retaining the untouched source bytes.

    Full-document parsing supplies reference definitions and block-code ranges.
    Inline parsing retains exact source positions, including inline-code escapes.
    """
    if "![" not in markdown and "<img" not in markdown.lower():
        return [], []
    from markdown_it import MarkdownIt
    from markdown_it.rules_inline import html_inline, image

    parser = MarkdownIt("commonmark", {"html": True, "store_labels": True})
    environment = {}
    blocks = parser.parse(markdown, environment)
    line_starts = [0]
    line_starts.extend(match.end() for match in re.finditer("\n", markdown))
    line_starts.append(len(markdown))
    protected = [(line_starts[token.map[0]], line_starts[token.map[1]])
                 for token in blocks if token.type in {"fence", "code_block"} and token.map]
    found = []

    def capture(rule, state, silent):
        start = state.pos
        matched = rule(state, silent)
        if not matched or silent or state.src is not markdown:
            return matched
        token = state.tokens[-1]
        if token.type == "image":
            found.append((start, state.pos, token.content, token.attrGet("src") or "", token.meta.get("label")))
        elif token.type == "html_inline" and "<img" in token.content.lower():
            from bs4 import BeautifulSoup
            tag = BeautifulSoup(token.content, "html.parser").find("img")
            if tag is not None and tag.get("src"):
                found.append((start, state.pos, str(tag.get("alt") or ""), str(tag["src"]), None))
        return matched

    parser.inline.ruler.at("image", lambda state, silent: capture(image, state, silent))
    parser.inline.ruler.at("html_inline", lambda state, silent: capture(html_inline, state, silent))
    tokens = []
    parser.inline.parse(markdown, parser, environment, tokens)
    actual = []
    protected_index = 0
    for found_image in sorted(found):
        while protected_index < len(protected) and protected[protected_index][1] <= found_image[0]:
            protected_index += 1
        if protected_index >= len(protected) or found_image[0] < protected[protected_index][0]:
            actual.append(found_image)
    spans = [(item[0], item[1]) for item in actual]
    labels = {item[4] for item in actual if item[4]}
    ordinary_links = set()
    for token in blocks:
        for child in token.children or ():
            if child.type == "link_open":
                ordinary_links.add(child.attrGet("href"))
    for label in labels:
        reference = environment.get("references", {}).get(label, {})
        mapping = reference.get("map")
        if mapping and reference.get("href") not in ordinary_links:
            spans.append((line_starts[mapping[0]], line_starts[mapping[1]]))
    return actual, sorted(spans)


def image_references(markdown: str) -> list[tuple[str, str]]:
    # One extra reference is enough to report truncation without retaining an
    # unbounded list of provider-controlled links.
    images, _ = _image_parts(markdown)
    return [(image[2], html.unescape(image[3])) for image in images[:MAX_ITEM_IMAGES + 1]]


def text_without_images(markdown: str) -> str:
    parts = []
    start = 0
    _, spans = _image_parts(markdown)
    for lower, upper in spans:
        if upper <= start:
            continue
        parts.append(markdown[start:lower])
        start = upper
    parts.append(markdown[start:])
    text = "".join(parts).strip()
    if spans:
        from bs4 import BeautifulSoup
        from markdown_it import MarkdownIt
        # Empty links, reference definitions and picture/source shells are not
        # readable source text. Preserve the original Markdown when it has text.
        rendered = MarkdownIt("commonmark", {"html": True}).render(text)
        if not BeautifulSoup(rendered, "html.parser").get_text(strip=True):
            return ""
    return text


def failed_visual_asset(index: int, caption: str = "") -> dict[str, object]:
    return {"id": f"image-{index}", "path": "", "mime_type": "image/png",
            "caption": caption[:512], "error": "image_unavailable"}


def local_markdown_assets(markdown: str, *, source: Path, source_root: Path, home: Path,
                          service_id: str, run_id: str) -> tuple[dict[str, object], ...]:
    images = []
    references = image_references(markdown)
    for index, (caption, reference) in enumerate(references[:MAX_ITEM_IMAGES]):
        try:
            parsed = urlsplit(reference)
            if parsed.scheme not in {"", "file"} or parsed.netloc:
                raise ValueError("local documents only resolve local image references")
            path = Path(url2pathname(parsed.path)) if parsed.scheme == "file" else source.parent / unquote(parsed.path)
            assert_existing_chain_is_plain(path.absolute(), stop=source_root)
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(source_root.resolve(strict=True)):
                raise ValueError("image escaped source root")
            images.append(store_visual_asset(_bounded_read(resolved), home=home, service_id=service_id,
                                              run_id=run_id, image_id=f"image-{index}", caption=caption))
        except (OSError, ValueError):
            images.append(failed_visual_asset(index, caption))
    if len(references) > MAX_ITEM_IMAGES:
        images[-1] = {**failed_visual_asset(MAX_ITEM_IMAGES - 1), "error": "image_limit"}
    return tuple(images)


async def toutiao_assets(markdown: str, *, home: Path, service_id: str,
                         run_id: str) -> tuple[dict[str, object], ...]:
    images = []
    timeout = aiohttp.ClientTimeout(total=5, connect=2)
    references = image_references(markdown)
    async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
        for index, (caption, url) in enumerate(references[:MAX_ITEM_IMAGES]):
            try:
                parsed = urlsplit(url)
                host = (parsed.hostname or "").lower()
                allowed = ("byteimg.com", "toutiaoimg.com", "pstatp.com")
                if parsed.scheme != "https" or parsed.username or parsed.password:
                    raise ValueError("image host is not a supported Toutiao CDN")
                if (parsed.port not in (None, 443)
                        or not any(host == suffix or host.endswith("." + suffix) for suffix in allowed)):
                    raise ValueError("image host is not a supported Toutiao CDN")
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError("image download failed")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        data.extend(chunk)
                        if len(data) > MAX_IMAGE_BYTES:
                            raise ValueError("image exceeds size limit")
                images.append(await run_visual_io(store_visual_asset, bytes(data), home=home,
                              service_id=service_id, run_id=run_id, image_id=f"image-{index}", caption=caption))
            except (aiohttp.ClientError, OSError, ValueError):
                images.append(failed_visual_asset(index, caption))
    if len(references) > MAX_ITEM_IMAGES:
        images[-1] = {**failed_visual_asset(MAX_ITEM_IMAGES - 1), "error": "image_limit"}
    return tuple(images)


def office_assets(source: Path, *, home: Path, service_id: str,
                  run_id: str, expected_revision: str) -> tuple[dict[str, object], ...]:
    """Extract direct OOXML images in document/slide order without layout rendering."""
    from lxml import etree
    images: list[dict[str, object]] = []
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    with source.open("rb") as stream:
        raw = stream.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != expected_revision:
        raise ValueError("Office file changed during visual extraction")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 4000:
            raise ValueError("Office archive has too many entries")
        names = {info.filename for info in entries}
        if source.suffix.lower() == ".docx":
            documents = ["word/document.xml"]
        else:
            documents = sorted((name for name in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                               key=lambda name: int(re.search(r"slide(\d+)", name).group(1)))
        xml_bytes = 0
        for page, name in enumerate(documents, 1):
            parent, basename = posixpath.split(name)
            rel_name = f"{parent}/_rels/{basename}.rels"
            if rel_name not in names:
                continue
            for xml_name in (name, rel_name):
                xml_bytes += archive.getinfo(xml_name).file_size
            if xml_bytes > 8 * 1024 * 1024:
                raise ValueError("Office image XML exceeds limit")
            relationships = etree.fromstring(archive.read(rel_name), parser)
            targets = {node.get("Id"): node.get("Target", "") for node in relationships
                       if node.get("TargetMode") != "External"}
            document = etree.fromstring(archive.read(name), parser)
            for node in document.iter():
                if not isinstance(node.tag, str) or not node.tag.endswith("}blip"):
                    continue
                image_id = next((value for key, value in node.attrib.items() if key.endswith("}embed")), None)
                if image_id is None:
                    continue
                index = len(images)
                if index >= MAX_ITEM_IMAGES:
                    images[-1] = {**failed_visual_asset(index - 1), "error": "image_limit"}
                    return tuple(images)
                try:
                    target = posixpath.normpath(posixpath.join(parent, targets.get(image_id, "")))
                    prefix = "word/media/" if source.suffix.lower() == ".docx" else "ppt/media/"
                    if not target.startswith(prefix):
                        raise ValueError("image relationship leaves media directory")
                    member = archive.getinfo(target)
                    if member.file_size > MAX_IMAGE_BYTES:
                        raise ValueError("embedded image exceeds limit")
                    data = archive.read(member)
                    caption = f"Slide {page}" if source.suffix.lower() == ".pptx" else f"Document image {index + 1}"
                    image = store_visual_asset(data, home=home, service_id=service_id, run_id=run_id,
                                               image_id=f"image-{index}", caption=caption,
                                               page=page if source.suffix.lower() == ".pptx" else None)
                    images.append(image)
                except (KeyError, OSError, ValueError):
                    images.append(failed_visual_asset(index))
    return tuple(images)


def _pdf_assets(source: Path, *, expected_revision: str, home: Path, service_id: str,
                run_id: str) -> tuple[dict[str, object], ...]:
    from openjiuwen.harness.personal_context.fetch.local_markdown import convert_document

    try:
        result = convert_document(source, ".pdf-images", max_chars=0, cancelled=visual_io_cancelled)
        if result.get("source_hash") != expected_revision:
            raise ValueError("PDF changed during visual extraction")
        images = []
        for index, entry in enumerate(result.get("images", [])):
            encoded = entry["data"]
            if index >= MAX_ITEM_IMAGES or len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
                raise ValueError("PDF image payload exceeds limit")
            data = base64.b64decode(encoded, validate=True)
            images.append(store_visual_asset(data, home=home, service_id=service_id, run_id=run_id,
                                              image_id=f"image-{index}", page=entry["page"],
                                              caption=f"PDF page {entry['page']}"))
        if result.get("conversion_metadata", {}).get("visual_truncated"):
            if len(images) == MAX_ITEM_IMAGES:
                images.pop()
            images.append({**failed_visual_asset(len(images)), "error": "image_limit"})
        return tuple(images)
    except (OSError, ValueError, KeyError):
        return (failed_visual_asset(0),)


async def pdf_assets(source: Path, *, expected_revision: str, home: Path, service_id: str,
                     run_id: str) -> tuple[dict[str, object], ...]:
    try:
        return await run_visual_io(_pdf_assets, source, expected_revision=expected_revision,
                                  home=home, service_id=service_id, run_id=run_id)
    except ValueError:
        return (failed_visual_asset(0),)
