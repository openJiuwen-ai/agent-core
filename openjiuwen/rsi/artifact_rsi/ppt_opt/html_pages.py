"""Versioned HTML pages shared by the PPTX exporter and visual review."""

import mimetypes
import re
from collections.abc import Collection
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

VIEWPORT = {"width": 1920, "height": 1080}
_ORIGIN = "http://ppt-pages.invalid"
_PAGE = re.compile(r"page-([1-9]\d*)\.pptx\.html")


def pages_directory(pptx: Path) -> Path:
    return pptx.with_suffix("") / "pages"


def page_files(directory: Path) -> dict[int, Path]:
    """Index only numbered slide files; local assets may share the directory."""
    return {
        int(match[1]): path
        for path in directory.glob("page-*.pptx.html")
        if (match := _PAGE.fullmatch(path.name))
        and path.is_file() and not path.is_symlink() and path.stat().st_size
    }


def page_url(source: Path, root: Path) -> str:
    return f"{_ORIGIN}/{quote(source.resolve().relative_to(root.resolve()).as_posix())}"


def local_resource(url: str, root: Path) -> dict | None:
    """Serve only local resources from the current artifact's HTML directory."""
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != _ORIGIN:
        return None
    path = (root / unquote(parts.path).lstrip("/")).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return None
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if content_type in {"text/html", "text/css", "image/svg+xml"}:
        content_type += "; charset=utf-8"
    return {"path": path, "content_type": content_type}


CHECK_SLIDE = """() => {
    const slides = document.querySelectorAll('.slide');
    if (slides.length !== 1) return 'expected one .slide';
    const style = getComputedStyle(slides[0]);
    const rect = slides[0].getBoundingClientRect();
    if (style.visibility !== 'visible' || Number(style.opacity) === 0 ||
        rect.x !== 0 || rect.y !== 0 || rect.width !== 1920 || rect.height !== 1080)
        return 'expected a visible 1920×1080 .slide at (0, 0)';
    if (Array.from(document.images).some(img => !img.complete || !img.naturalWidth))
        return 'image failed to load';
    if (Array.from(document.fonts).some(font => font.status === 'error')) return 'font failed to load';
    return '';
}"""


def verify_render(source: Path, errors: list[str], slide_error: str) -> None:
    if errors:
        raise ValueError(f"{source.name}: resource unavailable: {errors[0]}")
    if slide_error:
        raise ValueError(f"{source.name}: {slide_error}")


@asynccontextmanager
async def _load_slide(browser, source: Path, directory: Path):
    page = await browser.new_page(viewport=VIEWPORT, java_script_enabled=False)
    errors: list[str] = []

    async def serve(route):
        response = local_resource(route.request.url, directory)
        if response is None:
            errors.append(route.request.url)
            await route.abort()
        else:
            await route.fulfill(**response)

    try:
        await page.route("**/*", serve)
        await page.goto(page_url(source, directory), wait_until="load")
        await page.evaluate("document.fonts.ready")
        verify_render(source, errors, await page.evaluate(CHECK_SLIDE))
        yield page
        verify_render(source, errors, "")
    finally:
        await page.close()


async def _slide_pixels(page) -> bytes:
    from PIL import Image

    screenshot = await page.screenshot(clip={"x": 0, "y": 0, **VIEWPORT}, animations="disabled", scale="css")
    with Image.open(BytesIO(screenshot)) as image:
        return image.convert("RGB").tobytes()


async def export_deck(
    directory: Path,
    output: Path,
    *,
    baseline: Path | None = None,
    compare_pages: Collection[int] = (),
) -> int:
    """Measure each static HTML page, then export one editable slide per page."""
    from html_to_pptx.converter import extract_from_page, render_pptx
    from playwright.async_api import async_playwright

    files = page_files(directory)
    numbers = sorted(files)
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise ValueError("HTML 页必须从 page-1.pptx.html 开始连续编号且非空")
    if len(list(directory.glob("page-*.pptx.html"))) != len(files):
        raise ValueError("存在无效、空白或非规范命名的 HTML 页")
    previous = page_files(baseline) if baseline is not None else {}
    if not set(compare_pages) <= (files.keys() & previous.keys()):
        raise ValueError("视觉差异检查缺少目标页对应的 HTML")
    measurements = []
    unchanged = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            for number in numbers:
                source = files[number]
                async with _load_slide(browser, source, directory) as page:
                    if baseline is not None and number in compare_pages:
                        async with _load_slide(browser, previous[number], baseline) as original:
                            before = await _slide_pixels(original)
                        if before == await _slide_pixels(page):
                            unchanged.append(str(number))
                            continue
                    extracted = await extract_from_page(page)
                    if len(extracted) != 1:
                        raise ValueError(f"{source.name}: expected one exported slide")
                    measurements.extend(extracted)
        finally:
            await browser.close()
    if unchanged:
        raise ValueError(f"目标页 HTML 渲染画面仍与修改前相同：第 {'、'.join(unchanged)} 页")
    render_pptx(measurements).save(str(output))
    return len(numbers)
