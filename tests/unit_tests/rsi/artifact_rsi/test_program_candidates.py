# Copyright (C) 2026-2026 Huawei Technologies Co., Ltd
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from pathlib import Path

import pytest

from openjiuwen.rsi.artifact_rsi.program_opt.candidates import CandidateStore, _MANIFEST
from openjiuwen.rsi.artifact_rsi.program_opt.program import DEFAULT_ENTRYPOINT


CODE = "def solve(x):\n    return x + 1\n"


def test_put_repairs_partial_write_leftover_directory(tmp_path: Path) -> None:
    """A crash between mkdir/materialize and the manifest write must not poison the hash forever."""
    store = CandidateStore(root=tmp_path)
    digest = store.put("search-1", CODE)

    # Simulate the leftover of a crash before the manifest write: the directory
    # exists, the manifest does not, and a materialized file was lost mid-write.
    path = store.path_for("search-1", digest)
    assert path.exists()
    (path / _MANIFEST).unlink()
    (path / DEFAULT_ENTRYPOINT).write_text("def broken", encoding="utf-8")

    store.put("search-1", CODE)

    assert store.get("search-1", digest) == CODE
    # The file tree is rebuilt, not just the manifest re-added.
    assert (path / DEFAULT_ENTRYPOINT).read_text(encoding="utf-8") == CODE


@pytest.mark.parametrize("corrupt", ["", "def trunca"])
def test_put_repairs_a_truncated_manifest(tmp_path: Path, corrupt: str) -> None:
    """A manifest that exists but was cut off by a crash must not be served."""
    store = CandidateStore(root=tmp_path)
    digest = store.put("search-1", CODE)

    path = store.path_for("search-1", digest)
    (path / _MANIFEST).write_text(corrupt, encoding="utf-8")

    # A corrupt candidate is not served as a different genome...
    assert store.get("search-1", digest) is None
    # ...and the next put() of the same hash rebuilds it.
    store.put("search-1", CODE)
    assert store.get("search-1", digest) == CODE


def test_put_repairs_a_manifest_cut_inside_a_multibyte_character(tmp_path: Path) -> None:
    """A cut that lands mid-UTF-8-sequence makes the manifest undecodable, not just short."""
    code = "def solve(x):\n    return '值' * 3\n"
    store = CandidateStore(root=tmp_path)
    digest = store.put("search-1", code)

    path = store.path_for("search-1", digest)
    # Drop the tail so the cut lands between the bytes of the last 值, then
    # append a stray continuation byte so strict UTF-8 decoding fails outright.
    (path / _MANIFEST).write_bytes(code.encode("utf-8")[:-2] + b"\x80")

    # Undecodable is unreadable-and-unrepairable if get() let the error escape.
    assert store.get("search-1", digest) is None
    store.put("search-1", code)
    assert store.get("search-1", digest) == code
