"""Reading, provider privacy and release regressions using only local fixtures."""
import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_writable_demo_dir, TranslationSettings
from app.db import WorkbenchDB
from app.services import deepl, updater
from app.services.latex_parser import ParsedBlock
from app.services.settings_store import SettingsStore, ProjectsRegistry
from app.services.translator import IncrementalTranslator


def block(n):
    text = f"A microprocessor & logic {n} with [M1] and [C1]."
    return ParsedBlock(str(n), "main.tex", "paragraph", n, n, text, True,
                       text, hashlib.sha256(text.encode()).hexdigest(),
                       {"[M1]": dict(kind="math", value="x", raw="$x$"),
                        "[C1]": dict(kind="cite", value="ref", raw=r"\cite{ref}")})


def engine(tmp_path):
    return IncrementalTranslator(WorkbenchDB(tmp_path / "test.db"), TranslationSettings(),
                                 SettingsStore(tmp_path / "settings.json"))


async def test_return_refresh_reopen_and_targeted_glossary(tmp_path, monkeypatch):
    t = engine(tmp_path)
    calls = []

    async def provider(prompt, **kw):
        calls.append(prompt)
        return json.dumps({"translation": "译文 [M1] [C1]", "new_terms": [] if len(calls) == 1 else [
            {"source": "microprocessor", "target": "微处理器"}]})

    monkeypatch.setattr(t, "_call_llm", provider)
    blocks = [block(i) for i in range(150)]
    for n in [0, 142, 0]:
        await t.translate_blocks_sequential_context(blocks, [str(n)])
        assert t.build_block_views(blocks)[0].translation_status == "cached"
    assert len(calls) == 2
    other = engine(tmp_path)
    assert other.build_block_views(blocks)[0].translation_status == "cached"
    other.db.upsert_glossary_term("microprocessor", "微处理器", locked=True)
    old = other.build_block_views(blocks)[0]
    assert old.translation_status == "stale" and "译文" in old.translated_text
    assert not other.db.get_translation(old.cache_key)
    assert not other.db.upsert_glossary_term("microprocessor", "自动", False, respect_lock=True)
    await t.translate_block(blocks[0])
    assert "微处理器" in calls[-1]
    assert other.build_block_views(blocks)[0].translation_status == "cached"


async def test_sqlite_queries_independent_of_scroll_distance(tmp_path, monkeypatch):
    t = engine(tmp_path)
    count = []
    original = t.db.connect
    monkeypatch.setattr(t.db, "connect", lambda: count.append(1) or original())

    async def reply(*a, **kw):
        return '{"translation": "中文 [M1] [C1]"}'

    monkeypatch.setattr(t, "_call_llm", reply)
    blocks = [block(i) for i in range(1200)]
    await t.translate_blocks_sequential_context(blocks, ["1199"])
    assert len(count) <= 8
    assert t.build_block_views(blocks)[1199].translated_text == r"中文 $x$ \cite{ref}"


@pytest.mark.parametrize("host,lang,code", [
    ("api-free.deepl.com", "zh", "ZH-HANS"), ("api.deepl.com", "en", "EN-US"),
    ("api.deepl.com", "ja", "JA")])
async def test_deepl_batch_language_protection_and_cache(tmp_path, monkeypatch, host, lang, code):
    t = engine(tmp_path)
    t._store.update({"translation": {"provider": "deepl", "base_url": "https://" + host,
                                     "api_key": "fictional"}, "general": {"translation_target_language": lang}})
    t.db.upsert_glossary_term("microprocessor", "术语")
    sizes = []

    async def post(self, url, *, content, headers):
        assert headers["Authorization"] == "DeepL-Auth-Key fictional"
        assert url == "https://" + host + "/v2/translate"
        payload = json.loads(content)
        assert payload["target_lang"] == code and payload["ignore_tags"] == ["keep"]
        assert len(content) < 131072
        assert b"microprocessor" not in content and b"[M1]" not in content
        sizes.append(len(payload["text"]))
        return httpx.Response(200, json={"translations": [{"text": s} for s in payload["text"]]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(PermissionError):
        t.freeze_batch_config(workspace_trusted=False)
    blocks = [block(i) for i in range(54)]
    for _ in range(2):
        views = await t.translate_blocks_sequential_context(blocks, [])
        assert len(views) == 54 and all(v.translation_status == "cached" for v in views)
        assert views[0].translated_text == r"A 术语 & logic 0 with $x$ and \cite{ref}."
    assert sizes == [50, 4]
    assert not t._store.resolve_custom_provider_api_key()
    t._store.update({"translation": {"provider": "deepseek", "base_url": "https://api.deepseek.com"}})
    assert t.build_block_views(blocks)[0].translation_status == "pending"


def test_deepl_errors_and_key_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPL_AUTH_KEY", "fictional")
    store = SettingsStore(tmp_path / "settings.json")
    store.update({"translation": {"provider": "deepl", "base_url": "https://api-free.deepl.com",
                                  "api_key_env": "DEEPL_AUTH_KEY"}})
    assert store.resolve_translation_api_key() == "fictional"
    with pytest.raises(ValueError):
        store.update({"translation": {"base_url": "https://other.invalid/"}})
    store.update({"translation": {"provider": "custom", "base_url": "https://other.invalid/",
                                  "api_key_env": "DEEPL_AUTH_KEY", "rebind_api_key_env": True}})
    assert not store.resolve_translation_api_key()
    with pytest.raises(ValueError):
        deepl.unpack("<p><keep>1</keep></p>", ["[C1]"])


def test_secret_migration_roundtrip_and_unreadable_config(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"translation": {"api_key": "fictional-user-key"},
                                "providers": {"custom_api_key": "fictional-agent-key"}}))
    store = SettingsStore(path)
    store.save()
    assert "fictional" not in path.read_text(encoding="utf-8")
    if os.name == "nt":
        assert SettingsStore(path).resolve_translation_api_key() == "fictional-user-key"
        assert SettingsStore(path).resolve_custom_provider_api_key() == "fictional-agent-key"
    path.write_text('{"translation": {"api_key_dpapi":"?bad?"}}')
    with pytest.raises(OSError):
        SettingsStore(path).update({"appearance": {"theme": "dark"}})
    assert "?bad?" in path.read_text()


def test_demo_no_overwrite_or_implicit_trust(tmp_path, monkeypatch):
    from app.services.project import ProjectManager
    monkeypatch.setenv("PW_PACKAGED", "1")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    original = get_writable_demo_dir()
    intro = original / "sections/intro.tex"
    intro.write_text("personal draft")
    (original / "main.tex").rename(original / "renamed.tex")
    assert get_writable_demo_dir() != original
    assert intro.read_text() == "personal draft"
    registry = tmp_path / "projects.json"
    pm = ProjectManager.__new__(ProjectManager)
    pm.projects_registry = ProjectsRegistry(registry)
    for trusted in (True, False):
        pm.projects_registry.set_workspace_trusted(original, trusted)
        pm.projects_registry = ProjectsRegistry(registry)
        assert pm.is_workspace_trusted(original) is trusted


@pytest.mark.parametrize("raw", ["中文草稿".encode("gbk"), b"end\xe4\xb8", b"\xef\xbb\xbfhello", b"hello"])
def test_decode_and_forced_save_are_lossless(tmp_path, raw):
    from app.main import app
    path = tmp_path / "main.tex"
    path.write_text("\\documentclass{article}\n\\begin{document}hello\\end{document}")
    extra = tmp_path / "extra.tex"
    extra.write_bytes(raw)
    with TestClient(app) as client:
        project = client.post("/api/project/open", json={"root_dir": str(tmp_path)}).json()
        read = client.get("/api/files/read", params={"file": "extra.tex"})
        ok = raw.endswith(b"hello")
        assert read.status_code == (200 if ok else 422)
        preview = client.get("/api/files/read", params={"file": "extra.tex", "preview_invalid": True})
        assert preview.json()["readonly"] is (not ok)
        if ok:
            assert read.json()["content"] == "hello"
        saved = client.post("/api/files/save", json=dict(file="extra.tex", project_root=project["root_dir"],
            workspace_id=project["workspace_id"], content="hello!", recompile=False, force=True))
        assert saved.status_code == (200 if ok else 422)
        assert extra.read_bytes() == (raw + b"!" if ok else raw)


async def test_download_rejects_changed_release(monkeypatch, tmp_path):
    async def check(**kwargs):
        return dict(ok=True, has_update=True, latest_version="0.0.3", tag_name="v0.0.3",
                    recommended_asset={"name": "PaperWorkbench-Setup-0.0.3.exe", "download_url": "https://github.com/"},
                    checksums_asset={"download_url": "https://github.com/"})

    monkeypatch.setattr(updater, "check_for_updates", check)
    res = await updater.download_and_verify_installer(repo_root=tmp_path, expected={"tag_name": "v0.0.2"})
    assert not res["verified"] and "变更" in res["error"]


async def test_git_sync_failure_preserves_old_version_until_retry(tmp_path, monkeypatch):
    version = tmp_path / "VERSION"
    version.write_text("0.0.1")
    monkeypatch.setattr(updater, "_inspect_git_checkout", lambda *a, **k: dict(
        git_available=True, git_branch="main", git_has_origin=True, git_dirty=False))
    monkeypatch.setattr(updater.shutil, "which", lambda name: name)
    fail = True

    async def run(cmd, **kw):
        if cmd[1] == "rev-parse":
            return 0, version.read_text() if cmd[-1] == "HEAD" else "0.0.2", ""
        if cmd[1] == "show":
            return 0, "0.0.2", ""
        if cmd[1] == "merge":
            version.write_text("0.0.2")
        if fail and cmd[1] == "sync":
            return 1, "", "sync failure"
        return 0, "", ""

    monkeypatch.setattr(updater, "_run_cmd", run)
    first = await updater.apply_github_update(tag_name="v0.0.2", repo_root=tmp_path)
    assert not first["ok"] and updater.get_current_version(tmp_path) == "0.0.1"
    fail = False
    second = await updater.apply_github_update(tag_name="v0.0.2", repo_root=tmp_path)
    assert second["ok"] and updater.get_current_version(tmp_path) == "0.0.2"
