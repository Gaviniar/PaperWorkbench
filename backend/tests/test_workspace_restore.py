"""Launch recovery must not replace a temporarily unavailable manuscript."""
import asyncio
import os
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import main
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore, get_workbench_home


def paper(root):
    root.mkdir()
    (root / "main.tex").write_text(r"\documentclass{article}\begin{document}Body\end{document}")
    return root.resolve()


@pytest.fixture
def launch(tmp_path, monkeypatch):
    registry = ProjectsRegistry(tmp_path / "projects.json")
    settings = SettingsStore(tmp_path / "settings.json")
    manager = ProjectManager(settings, registry)
    demo = paper(tmp_path / "demo")
    monkeypatch.setattr(main, "get_writable_demo_dir", lambda: demo)
    monkeypatch.setattr(main, "project_manager", manager)
    monkeypatch.setattr(main, "projects_registry", registry)
    monkeypatch.setattr(main, "settings_store", settings)
    yield manager, registry, demo
    manager.close()


@pytest.mark.parametrize("failure", ["offline", "no_main", "invalid_config", "disabled"])
def test_failed_or_disabled_launch_is_reversible(launch, tmp_path, failure):
    manager, registry, demo = launch
    # Offline pytest paths are intentionally pruned. Simulate a user's directory
    # outside pytest's auto-generated tree.
    real = paper(Path.home() / ("manuscript-" + failure))
    manager.open_project(real)
    manager.close()
    config = real / ".paper-workbench/config.json"
    data = config.read_bytes()
    if failure == "offline":
        real.rename(tmp_path / "offline")
    elif failure == "no_main":
        (real / "main.tex").rename(real / "chapter.tex")
    elif failure == "invalid_config":
        config.write_text("{")
    else:
        manager.settings_store.settings.general.restore_last_project = False
    before = registry.path.read_bytes()
    assert bool(main._open_initial_workspace()) == (failure != "disabled")
    assert manager.config.root_dir == demo
    assert registry.path.read_bytes() == before
    registry.set_workspace_trusted(demo, True)
    assert ProjectsRegistry(registry.path).last_active == str(real)
    if failure == "offline":
        (tmp_path / "offline").rename(real)
    elif failure == "no_main":
        (real / "chapter.tex").rename(real / "main.tex")
    elif failure == "invalid_config":
        assert config.read_text() == "{"
        config.write_bytes(data)
    manager.settings_store.settings.general.restore_last_project = True
    assert not main._open_initial_workspace()
    assert manager.config.root_dir == real
    assert not registry.is_workspace_trusted(real)


def test_registration_and_trust_do_not_select_a_paper(launch, tmp_path):
    manager, reg, demo = launch
    first, second = paper(tmp_path / "first"), paper(tmp_path / "second")
    reg.touch(first)
    reg.touch(second)
    reg.touch(first)
    reg.touch(demo, opened=False)
    reg.set_shell_escape_trusted(tmp_path / "other", True)
    assert ProjectsRegistry(reg.path).last_active == str(first)
    reg.remove(str(first))
    assert ProjectsRegistry(reg.path).last_active == str(second)
    assert not main._open_initial_workspace()
    assert manager.config.root_dir == second


def test_profile_is_isolated_and_does_not_prune_real_names():
    assert Path.home().name.startswith("pw-pytest-home-")
    assert get_workbench_home() == Path.home().resolve() / ".paper-workbench"
    assert os.environ["PW_TEST_PROFILE"] == "1"
    assert not ProjectsRegistry._is_stale_pytest_temp_path("D:/papers/pytest-of-author/draft")

def test_stale_chat_requests_cannot_cross_workspaces(launch, tmp_path):
    manager, _, _ = launch
    old = manager.open_project(paper(tmp_path / "old")).workspace_id
    current = manager.open_project(paper(tmp_path / "new")).workspace_id
    save = main.ChatSessionSaveRequest(session_id="same", workspace_id=current,
                                       messages=[{"role": "user", "text": "keep"}])
    asyncio.run(main.save_chat_session(save))
    save.workspace_id = old
    save.messages = []
    for fn, args in [(main.get_chat_session, ("same", old)),
                     (main.save_chat_session, (save,)),
                     (main.delete_chat_session, ("same", old))]:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(fn(*args))
        assert exc.value.status_code == 409
    assert asyncio.run(main.get_chat_session("same", current))["messages"][0]["text"] == "keep"
