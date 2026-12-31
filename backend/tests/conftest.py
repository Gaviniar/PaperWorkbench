"""Global pytest isolation fixtures ensuring tests NEVER pollute ~/.paper-workbench."""
from __future__ import annotations

import atexit
import os
import tempfile
from pathlib import Path

import pytest

# Never inherit a developer's live registry, even when it is explicitly set.
_profile = tempfile.TemporaryDirectory(prefix="pw-pytest-home-")
atexit.register(_profile.cleanup)
_PYTEST_HOME = str(Path(_profile.name) / ".paper-workbench")
os.environ.update(HOME=_profile.name, USERPROFILE=_profile.name,
                  PAPER_WORKBENCH_HOME=_PYTEST_HOME, PW_TEST_PROFILE="1")


@pytest.fixture(autouse=True)
def _ensure_isolated_workbench_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_WORKBENCH_HOME", _PYTEST_HOME)
    Path(os.environ["PAPER_WORKBENCH_HOME"]).mkdir(parents=True, exist_ok=True)
