# VENDORED FROM PPT MASTER — do not edit without recording the divergence.
# Upstream: /Users/lingkai/Desktop/project/github_code/ppt-master/skills/ppt-master/scripts/svg_to_pptx/__init__.py
# Upstream revision at sync: 2b337bec18c2cb1381fee2dfca2e6f6fed463ce6
# Refresh with: python3 scripts/sync_ppt_master_vendor.py --source /path/to/ppt-master

"""svg_to_pptx — SVG to PPTX conversion package.

Public API:
    - main(): CLI entry point
    - convert_svg_to_slide_shapes(): SVG -> DrawingML slide XML
    - create_pptx_with_native_svg(): Build PPTX from SVG files
"""

from .pptx_cli import main
from .drawingml_converter import convert_svg_to_slide_shapes
from .pptx_builder import create_pptx_with_native_svg

__all__ = [
    'main',
    'convert_svg_to_slide_shapes',
    'create_pptx_with_native_svg',
]
