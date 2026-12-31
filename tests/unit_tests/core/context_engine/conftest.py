import pytest


@pytest.fixture(autouse=True)
def _isolate_offload_cwd(tmp_path, monkeypatch):
    """Run every test in this package from a temp dir.

    Offload paths are relative ("memory/offloads/<session>/...", see
    ``processor/base.py``), so a processor with no workspace configured writes
    them under the current directory -- which for a test run is the repo root.
    ``monkeypatch.chdir`` restores the original directory at teardown.
    """
    monkeypatch.chdir(tmp_path)
