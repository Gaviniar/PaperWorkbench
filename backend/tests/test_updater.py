"""Unit and integration tests for GitHub Release update checking and safe in-place auto-updater."""
from __future__ import annotations

import hashlib
import json
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from app.services.updater import (
    apply_github_update,
    check_for_updates,
    compare_semver,
    download_and_verify_installer,
    get_current_version,
    is_allowed_github_download_url,
    normalize_github_repo,
    parse_sha256sums,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


class _FakeGitHubHandler(BaseHTTPRequestHandler):
    release_payload: dict | None = None
    status_code: int = 200

    def do_GET(self):  # noqa: N802
        self.send_response(self.status_code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        body = json.dumps(self.release_payload or {}).encode("utf-8")
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        pass


def _start_fake_github(payload: dict, status_code: int = 200):
    class _Handler(_FakeGitHubHandler):
        pass

    _Handler.release_payload = payload
    _Handler.status_code = status_code
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thread = Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def test_semver_comparison_and_repo_normalization():
    assert compare_semver("0.0.2", "0.0.1") == 1
    assert compare_semver("v0.0.2", "0.0.1") == 1
    assert compare_semver("0.0.1", "0.0.1") == 0
    assert compare_semver("0.0.1", "0.0.2") == -1
    assert compare_semver("0.1.0", "0.0.9") == 1
    assert compare_semver("1.0.0", "1.0.0-rc.1") == 1
    assert compare_semver("1.0.0-beta.2", "1.0.0-beta.1") == 1

    assert normalize_github_repo("Gaviniar/PaperWorkbench") == "Gaviniar/PaperWorkbench"
    assert normalize_github_repo("https://github.com/Gaviniar/PaperWorkbench.git") == "Gaviniar/PaperWorkbench"
    assert normalize_github_repo("git@github.com:Gaviniar/PaperWorkbench.git") == "Gaviniar/PaperWorkbench"
    # Malformed / SSRF-like strings fall back safely to default repo slug
    assert normalize_github_repo("http://127.0.0.1:9999/evil") == "Gaviniar/PaperWorkbench"
    assert normalize_github_repo("../etc/passwd") == "Gaviniar/PaperWorkbench"


@pytest.mark.asyncio
async def test_check_for_updates_detects_newer_release_and_404(tmp_path: Path):
    (tmp_path / "VERSION").write_text("0.0.1\n", encoding="utf-8")
    assert get_current_version(tmp_path) == "0.0.1"

    srv, base_url = _start_fake_github(
        {
            "tag_name": "v0.0.2",
            "name": "Paper Workbench v0.0.2",
            "body": "## Changes\n- Added auto updater",
            "published_at": "2026-12-30T00:00:00Z",
            "html_url": "https://github.com/Gaviniar/PaperWorkbench/releases/tag/v0.0.2",
            "assets": [
                {
                    "name": "PaperWorkbench-0.0.2-win.zip",
                    "size": 12345,
                    "browser_download_url": "https://example.com/pw.zip",
                }
            ],
        }
    )
    try:
        res = await check_for_updates(
            github_repo="Gaviniar/PaperWorkbench",
            repo_root=tmp_path,
            api_base_url=base_url,
        )
        assert res["ok"] is True
        assert res["current_version"] == "0.0.1"
        assert res["latest_version"] == "0.0.2"
        assert res["tag_name"] == "v0.0.2"
        assert res["has_update"] is True
        assert "Added auto updater" in res["release_notes"]
        assert res["update_mode"] == "installer"
    finally:
        srv.shutdown()

    # 404 when no releases published yet -> ok=True, has_update=False
    srv404, base_url404 = _start_fake_github({"message": "Not Found"}, status_code=404)
    try:
        res404 = await check_for_updates(repo_root=tmp_path, api_base_url=base_url404)
        assert res404["ok"] is True
        assert res404["has_update"] is False
    finally:
        srv404.shutdown()


@pytest.mark.asyncio
async def test_apply_github_update_git_fast_forward_and_dirty_guard(tmp_path: Path):
    remote_bare = tmp_path / "remote.git"
    upstream = tmp_path / "upstream"
    local_app = tmp_path / "local_app"

    _git(tmp_path, "init", "--bare", str(remote_bare))
    _git(tmp_path, "clone", str(remote_bare), str(upstream))
    _git(upstream, "config", "user.email", "test@example.com")
    _git(upstream, "config", "user.name", "Test")
    _git(upstream, "checkout", "-b", "main")

    # Release v0.0.1 in upstream
    (upstream / "VERSION").write_text("0.0.1\n", encoding="utf-8")
    (upstream / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-m", "release 0.0.1")
    _git(upstream, "tag", "v0.0.1")
    _git(upstream, "push", "-u", "origin", "main", "--tags")

    # Clone local_app at v0.0.1
    _git(tmp_path, "clone", "-b", "main", str(remote_bare), str(local_app))
    _git(local_app, "config", "user.email", "test@example.com")
    _git(local_app, "config", "user.name", "Test")

    # Publish v0.0.2 in upstream
    (upstream / "VERSION").write_text("0.0.2\n", encoding="utf-8")
    (upstream / "app.txt").write_text("v2 updated\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-m", "release 0.0.2")
    _git(upstream, "tag", "v0.0.2")
    _git(upstream, "push", "origin", "main", "--tags")

    # 1. Dirty working tree MUST block update without losing local edits!
    (local_app / "app.txt").write_text("local uncommitted work\n", encoding="utf-8")
    dirty_res = await apply_github_update(
        tag_name="v0.0.2",
        repo_root=local_app,
        skip_install_steps=True,
    )
    assert dirty_res["ok"] is False
    assert dirty_res.get("dirty_working_tree") is True
    assert (local_app / "app.txt").read_text(encoding="utf-8") == "local uncommitted work\n"

    # 2. Clean tree -> fast-forwards cleanly to v0.0.2!
    _git(local_app, "checkout", "--", "app.txt")
    ok_res = await apply_github_update(
        tag_name="v0.0.2",
        repo_root=local_app,
        skip_install_steps=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["previous_version"] == "0.0.1"
    assert ok_res["updated_to"] == "0.0.2"
    assert ok_res["needs_restart"] is True
    assert get_current_version(local_app) == "0.0.2"
    assert (local_app / "app.txt").read_text(encoding="utf-8") == "v2 updated\n"

    # 3. Invalid tag name injection MUST be rejected
    bad_tag = await apply_github_update(
        tag_name="--delete-all",
        repo_root=local_app,
        skip_install_steps=True,
    )
    assert bad_tag["ok"] is False


def test_updates_rest_endpoints_check_and_skip(monkeypatch):
    from app.main import app

    async def _fake_check(*, github_repo=None, **kwargs):
        return {
            "ok": True,
            "current_version": "0.0.1",
            "latest_version": "0.0.2",
            "tag_name": "v0.0.2",
            "release_name": "v0.0.2",
            "release_notes": "Bug fixes",
            "published_at": "2026-12-30T00:00:00Z",
            "html_url": "https://github.com/Gaviniar/PaperWorkbench/releases/tag/v0.0.2",
            "has_update": True,
            "github_repo": github_repo or "Gaviniar/PaperWorkbench",
            "update_mode": "git",
            "can_auto_apply": True,
            "assets": [],
            "recommended_asset": None,
            "error": "",
        }

    monkeypatch.setattr("app.main.check_for_updates", _fake_check)

    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["version"] == (Path(__file__).resolve().parents[2] / "VERSION").read_text().strip()

        r_check = client.get("/api/updates/check")
        assert r_check.status_code == 200
        body = r_check.json()
        assert body["ok"] is True
        assert body["has_update"] is True
        assert body["latest_version"] == "0.0.2"

        r_skip = client.post("/api/updates/skip", json={"version": "v0.0.2"})
        assert r_skip.status_code == 200
        assert r_skip.json()["skipped_version"] == "0.0.2"

        r_check2 = client.get("/api/updates/check")
        assert r_check2.status_code == 200
        assert r_check2.json()["skipped_version"] == "0.0.2"


@pytest.mark.asyncio
async def test_installer_download_domain_allowlist_and_sha256_verification(tmp_path: Path):
    # Strict domain & HTTPS allowlist verification
    assert is_allowed_github_download_url("https://github.com/Gaviniar/PaperWorkbench/releases/download/v0.0.2/a.exe") is True
    assert is_allowed_github_download_url("https://objects.githubusercontent.com/some/path") is True
    assert is_allowed_github_download_url("https://release-assets.githubusercontent.com/some/path") is True
    assert is_allowed_github_download_url("http://github.com/Gaviniar/PaperWorkbench/a.exe") is False
    assert is_allowed_github_download_url("https://evil.example.com/a.exe") is False
    assert is_allowed_github_download_url("https://github.com.evil.com/a.exe") is False

    installer_bytes = b"MZ_FAKE_WINDOWS_INSTALLER_PAYLOAD_V002"
    good_sha = hashlib.sha256(installer_bytes).hexdigest()
    bad_sha = "0" * 64
    assert parse_sha256sums(f"{good_sha}  PaperWorkbench-Setup-0.0.2.exe\n") == {
        "paperworkbench-setup-0.0.2.exe": good_sha
    }

    (tmp_path / "VERSION").write_text("0.0.1\n", encoding="utf-8")
    dl_dir = tmp_path / "downloads"

    class _AssetServer(BaseHTTPRequestHandler):
        checksum_text = ""

        def do_GET(self):  # noqa: N802
            if self.path == "/repos/Gaviniar/PaperWorkbench/releases/latest":
                base = f"http://127.0.0.1:{self.server.server_port}"
                body = json.dumps(
                    {
                        "tag_name": "v0.0.2",
                        "name": "v0.0.2",
                        "body": "Installer test",
                        "published_at": "2026-12-30T00:00:00Z",
                        "html_url": "https://github.com/Gaviniar/PaperWorkbench/releases/tag/v0.0.2",
                        "assets": [
                            {
                                "name": "PaperWorkbench-Setup-0.0.2.exe",
                                "size": len(installer_bytes),
                                "browser_download_url": f"{base}/files/PaperWorkbench-Setup-0.0.2.exe",
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "size": len(self.checksum_text),
                                "browser_download_url": f"{base}/files/SHA256SUMS.txt",
                            },
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/files/SHA256SUMS.txt":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.checksum_text.encode("utf-8"))
            elif self.path == "/files/PaperWorkbench-Setup-0.0.2.exe":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(installer_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            pass

    _AssetServer.checksum_text = f"{good_sha}  PaperWorkbench-Setup-0.0.2.exe\n"
    srv = HTTPServer(("127.0.0.1", 0), _AssetServer)
    port = srv.server_address[1]
    Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Default strict production allowlist MUST reject non-GitHub URL!
        blocked = await download_and_verify_installer(
            repo_root=tmp_path,
            download_dir=dl_dir,
            api_base_url=base,
        )
        assert blocked["ok"] is False and blocked["verified"] is False

        # 2. With localhost test host allowed & matching SHA-256 -> succeeds and writes verified file
        ok_dl = await download_and_verify_installer(
            repo_root=tmp_path,
            download_dir=dl_dir,
            api_base_url=base,
            allowed_download_hosts=frozenset({"127.0.0.1"}),
            require_https_downloads=False,
        )
        assert ok_dl["ok"] is True
        assert ok_dl["verified"] is True
        assert ok_dl["sha256"] == good_sha
        saved = Path(ok_dl["installer_path"])
        assert saved.exists() and saved.read_bytes() == installer_bytes

        # 3. Corrupted checksum -> fails AND deletes partial file!
        saved.unlink()
        _AssetServer.checksum_text = f"{bad_sha}  PaperWorkbench-Setup-0.0.2.exe\n"
        bad_dl = await download_and_verify_installer(
            repo_root=tmp_path,
            download_dir=dl_dir,
            api_base_url=base,
            allowed_download_hosts=frozenset({"127.0.0.1"}),
            require_https_downloads=False,
        )
        assert bad_dl["ok"] is False and bad_dl["verified"] is False
        assert not saved.exists()
        assert not (dl_dir / "PaperWorkbench-Setup-0.0.2.exe.part").exists()
    finally:
        srv.shutdown()
