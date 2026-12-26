# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""e2e captured row snapshots (importable pure data; the sole snapshot source for codec UTs).

Sourced from a real cloud run captured on 2026-12-25 and converted offline to
the standard layout (openjiuwen/v1); legacy raw/projected readers were removed
before release.

The data itself lives in ``fixtures/e2e_captured_rows.json`` (G.FMT.02: the
compact 14k-character literal was moved to an external JSON file) and is read
once here at import time; all cases within a single process share the same
module-level dict, so tests incur no extra I/O. Consistency between the
snapshots and the JSON file is locked down by ``test_snapshots_roundtrip``.
"""

import json
from pathlib import Path

_FIXTURE_JSON = Path(__file__).resolve().parent / "fixtures" / "e2e_captured_rows.json"

_loaded = json.loads(_FIXTURE_JSON.read_text(encoding="utf-8"))

CAPTURED_SESSIONS: dict = _loaded["sessions"]
SOURCE_NOTE: str = _loaded["_source"]
