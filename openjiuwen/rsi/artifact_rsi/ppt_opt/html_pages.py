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


class SlideRenderError(ValueError):
    """The authored HTML failed browser validation before PPTX export."""


# Drop rules from html-to-pptx 0.4.1 measurement: a box with no area is skipped
# together with its descendants, and so is hidden, clipped, or over-nested content.
SLIDE_AUTHORING_RULES = (
    "导出规格：按每个元素测量后的盒子转成 PPT。宽或高为 0 的元素，连同里面的内容，都不会出现。\n"
    "\n"
    '- `body` 的 margin、padding 为 0。有且只有一个 `class="slide"` 的元素，它必须可见，贴在 `(0, 0)`，宽 `1920px`、高 `1080px`。不要靠 '
    "`.active` 才显示，不要再套一层居中画布，不要用 `1280×720`。\n"
    "- 要留在这一页上的元素，宽和高都大于 0，并且至少有一部分落在这张 1920×1080 里。完全画在画布外的元素不会导出。\n"
    "- 使用 `position:absolute` 时，从该元素到 `.slide` 的每一层容器都要有明确的非 0 宽高。包住内容的容器写成 "
    "`position:absolute;left:0;top:0;width:1920px;height:1080px`。禁止外层是高度为 0 的流式块、里面全是 absolute。用 "
    "left/top、flex 或 grid 定位，不要用 `transform` 的 scale 或 translate 摆位置，不要用 `position:fixed`。\n"
    "- 静止状态下就必须可见。`display:none`、`visibility:hidden`、`opacity:0`，以及 absolute 上的 `clip:rect(0,0,0,0)`，"
    "其中的内容不会导出。不要靠动画把正文从透明变成可见，不要用 `display:contents`。\n"
    "- `overflow` 不是 `visible` 时，盒子的宽和高都要大于 1px，否则里面的文字和子元素会被丢掉。\n"
    "- 从 `.slide` 数到最深的内容，嵌套不超过 15 层。\n"
    "- 只写静态 HTML/CSS。不要 `<script>`，不要外链 CDN。图片用产物目录里能打开的本地 `<img>` 或内联 `<svg>`。字体用本机已有字体，或同一目录下的本地字体文件。"
    "`aside.notes` 只会变成演讲者备注，正文不要写在里面。"
)


def pages_directory(pptx: Path) -> Path:
    return pptx.with_suffix("") / "pages"


def page_files(directory: Path) -> dict[int, Path]:
    """Index only numbered slide files; local assets may share the directory."""
    pages = {}
    for path in directory.glob("page-*.pptx.html"):
        match = _PAGE.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            if path.stat().st_size:
                pages[int(match[1])] = path
    return pages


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
    const slide = slides[0];
    const style = getComputedStyle(slide);
    const rect = slide.getBoundingClientRect();
    if (style.visibility !== 'visible' || Number(style.opacity) === 0 ||
        rect.x !== 0 || rect.y !== 0 || rect.width !== 1920 || rect.height !== 1080)
        return 'expected a visible 1920×1080 .slide at (0, 0)';
    if (Array.from(document.images).some(img => !img.complete || !img.naturalWidth))
        return 'image failed to load';
    if (Array.from(document.fonts).some(font => font.status === 'error')) return 'font failed to load';
    const skip = new Set(['script', 'style', 'link', 'meta', 'template', 'noscript', 'br', 'col', 'colgroup', 'wbr']);
    const raster = new Set(['svg', 'canvas', 'video', 'iframe']);
    const check = (el, depth) => {
        for (const child of el.children) {
            const tag = child.tagName.toLowerCase();
            if (skip.has(tag) || (tag === 'aside' && child.classList.contains('notes'))) continue;
            if (depth + 1 > 15) return 'nesting deeper than 15 drops the inner content';
            const cs = getComputedStyle(child);
            if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) continue;
            const box = child.getBoundingClientRect();
            const lost = box.width <= 0 || box.height <= 0;
            const text = (child.textContent || '').trim();
            const painted = tag === 'img' || tag === 'svg' || tag === 'canvas';
            if (lost && (child.children.length || text || painted)) {
                const classes = Array.from(child.classList).map(name => '.' + CSS.escape(name)).join('');
                const element = (tag + (child.id ? '#' + CSS.escape(child.id) : '') + classes).slice(0, 160);
                return `zero-size box drops its content: ${element} (${box.width}×${box.height}px). ` +
                    'Give the wrapper a non-zero width and height, especially with absolutely positioned children.';
            }
            const clips = (cs.overflowX !== 'visible' && box.width <= 1)
                || (cs.overflowY !== 'visible' && box.height <= 1);
            if (clips && text) return 'clipped box drops its text';
            if (raster.has(tag)) continue;
            const nested = check(child, depth + 1);
            if (nested) return nested;
        }
        return '';
    };
    return check(slide, 0);
}"""


def verify_render(source: Path, errors: list[str], slide_error: str) -> None:
    if errors:
        raise SlideRenderError(f"{source.name}: resource unavailable: {errors[0]}")
    if slide_error:
        raise SlideRenderError(f"{source.name}: {slide_error}")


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
