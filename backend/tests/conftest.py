"""Global pytest isolation fixtures ensuring tests NEVER pollute ~/.paper-workbench."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

import pytest

# Redirect PAPER_WORKBENCH_HOME BEFORE any test imports `app.main` (which creates module-level stores)
_PYTEST_HOME = os.environ.get("PAPER_WORKBENCH_HOME", "").strip()
if not _PYTEST_HOME:
    _PYTEST_HOME = tempfile.mkdtemp(prefix="pw-pytest-home-")
    os.environ["PAPER_WORKBENCH_HOME"] = _PYTEST_HOME

    def _cleanup_pytest_home() -> None:
        shutil.rmtree(_PYTEST_HOME, ignore_errors=True)

    atexit.register(_cleanup_pytest_home)


@pytest.fixture(autouse=True)
def _ensure_isolated_workbench_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee PAPER_WORKBENCH_HOME points to the isolated test directory for every test."""
    if not os.environ.get("PAPER_WORKBENCH_HOME", "").strip():
        monkeypatch.setenv("PAPER_WORKBENCH_HOME", _PYTEST_HOME)
    Path(os.environ["PAPER_WORKBENCH_HOME"]).mkdir(parents=True, exist_ok=True)
