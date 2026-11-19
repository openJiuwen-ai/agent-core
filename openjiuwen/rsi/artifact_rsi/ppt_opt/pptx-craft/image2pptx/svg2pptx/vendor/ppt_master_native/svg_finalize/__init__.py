# VENDORED FROM PPT MASTER — do not edit without recording the divergence.
# Upstream: /Users/lingkai/Desktop/project/github_code/ppt-master/skills/ppt-master/scripts/svg_finalize/__init__.py
# Upstream revision at sync: 2b337bec18c2cb1381fee2dfca2e6f6fed463ce6
# Refresh with: python3 scripts/sync_ppt_master_vendor.py --source /path/to/ppt-master

"""svg_finalize — shared self-containment + DrawingML-compat utilities.

Used by two consumers:

  1. finalize_svg.py — writes svg_output/ → svg_final/ on disk
  2. svg_to_pptx (use_expander, tspan_flattener) — reuses these modules
     in memory during native pptx conversion

Deleting any module here is likely to break native pptx output, not just
svg_final/. See docs/technical-design.md "Post-Processing Pipeline" for
the full per-module consumer table.
"""
