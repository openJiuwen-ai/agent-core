"""Render once and share exact pixels, visible text and spatial diagnostics."""

import hashlib
import json
import re
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reading import capture_reading
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import (
    CHECK_SLIDE, VIEWPORT, local_resource, page_url, verify_render,
)

SNAPSHOT_SCHEMA = "1.12"


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def capture_page(source, png_path, *, pages_root=None):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import analysis_stage

    with analysis_stage("evaluation_preparation"):
        return _capture_page(source, png_path, pages_root=pages_root)


def _capture_page(source, png_path, *, pages_root=None):
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.spatial import _layout_validity, _surface_validity

    source, png_path = Path(source).resolve(), Path(png_path).resolve()
    png_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(
                viewport=VIEWPORT if pages_root is not None else {"width": 1280, "height": 720},
                java_script_enabled=False,
            )
            resource_errors = []

            def serve(route):
                response = local_resource(route.request.url, pages_root)
                if response is None:
                    resource_errors.append(route.request.url)
                    route.abort()
                else:
                    route.fulfill(**response)

            if pages_root is None:
                page.route(re.compile(r"^https?://"), lambda route: route.abort())
                url = source.as_uri()
            else:
                page.route("**/*", serve)
                url = page_url(source, pages_root)
            page.goto(url, wait_until="load")
            page.evaluate("document.fonts.ready")
            page.wait_for_function("Array.from(document.images).every(image => image.complete)")
            if pages_root is not None:
                verify_render(source, resource_errors, page.evaluate(CHECK_SLIDE))
            page.wait_for_timeout(120)
            validity = _layout_validity(page)
            validity.update(_surface_validity(page))
            objects = page.evaluate("""() => Array.from(document.body.querySelectorAll('*'))
                .flatMap((element, index) => {
                const style = getComputedStyle(element);
                const bounds = element.getBoundingClientRect();
                if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0 || !bounds.width || !bounds.height) return [];
                if (element.checkVisibility && !element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return [];
                const text = Array.from(element.childNodes).filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent.trim()).filter(Boolean).join(' ');
                const image = element.tagName === 'IMG';
                if (!text && !image) return [];
                return [{object_id: element.id || 'dom-' + index, shape_name: element.tagName,
                    object_type: image ? 'picture' : 'text_box', text_content: text,
                    bbox_emu: [bounds.x, bounds.y, bounds.width, bounds.height].map(value => Math.round(value * 9525)),
                    font_sizes_pt: [parseFloat(style.fontSize) * .75], has_image: image,
                    image_path: image ? element.getAttribute('src') || '' : '', z_order: index}];
            })""")
            title = page.evaluate("document.querySelector('h1')?.textContent || document.title || ''")
            reading_view = capture_reading(page)
            for screenshot_attempt in range(1, 4):
                try:
                    page.screenshot(path=str(png_path))
                    break
                except PlaywrightError as error:
                    if "Unable to capture screenshot" not in str(error) or screenshot_attempt == 3:
                        raise
                    page.wait_for_timeout(120)
        finally:
            browser.close()
    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA,
        "html_sha256": file_hash(source),
        "png_sha256": file_hash(png_path),
        "source": str(source),
        "png": str(png_path),
        "title": title,
        "objects": objects,
        "reading_view": reading_view,
        "validity": validity,
        "screenshot_attempts": screenshot_attempt,
    }
    png_path.with_suffix(".state.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return snapshot


def load_snapshot(source, png_path, fallback_png=None):
    state_path = Path(png_path).with_suffix(".state.json")
    if state_path.exists() and Path(png_path).exists():
        try:
            snapshot = json.loads(state_path.read_text(encoding="utf-8"))
            matching_source = (
                snapshot.get("schema_version") == SNAPSHOT_SCHEMA
                and snapshot.get("html_sha256") == file_hash(source)
            )
            if (
                matching_source
                and snapshot.get("png_sha256") == file_hash(png_path)
                and all(key in snapshot for key in ("objects", "reading_view", "validity", "title"))
            ):
                return {**snapshot, "source": str(Path(source).resolve()), "png": str(Path(png_path).resolve())}
        except (ValueError, OSError, TypeError, AttributeError):
            pass  # A corrupt cache is a miss, never a positive evaluation.
    return capture_page(source, fallback_png or png_path)
