"""Visual sources retain useful text even when the organizing agent repeats images."""

from openjiuwen.harness.personal_context import context_pipeline as pipeline


def test_visual_cleanup_leaves_untouched_pages_and_code_examples_unchanged(tmp_path):
    untouched = tmp_path / "old.md"
    original = "# Old\n\n![existing](https://example.test/old.png)\n"
    untouched.write_text(original, encoding="utf-8")
    updated = tmp_path / "new.md"
    code = "# Syntax\n\n`![sample](image.png)`\n\n```html\n<img src='image.png'>\n```\n"
    updated.write_text(code, encoding="utf-8")
    pipeline._remove_generated_image_embeds(tmp_path, {"new.md"})
    assert untouched.read_text(encoding="utf-8") == original
    assert updated.read_text(encoding="utf-8") == code
    for image_embed in (
        "![chart](https://example.test/chart.png)",
        "![chart][chart]\n\n[chart]: https://example.test/chart.png",
        '<img src="https://example.test/chart.png" alt="chart">',
        '<picture><source srcset="https://example.test/chart.png"><img src="chart.png"></picture>',
        '<svg><text>42</text></svg>',
        "![chart](data:image/png;base64,aGVsbG8=)",
    ):
        updated.write_text(code + "\n" + image_embed + "\n", encoding="utf-8")
        assert pipeline._remove_generated_image_embeds(tmp_path, {"new.md"}) == {"new.md"}
        assert updated.read_text(encoding="utf-8") == code
        assert untouched.read_text(encoding="utf-8") == original
