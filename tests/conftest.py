import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def _isolate_test_env(tmp_path, monkeypatch):
    """Keep tests isolated from a local developer .env or shell INTENT_* vars."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("INTENT_") or key == "FAMILIAR_TWIN_CLI":
            monkeypatch.delenv(key, raising=False)

