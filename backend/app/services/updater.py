"""GitHub Release update checker, verified Windows installer downloader, and safe Git updater."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from app.config import WORKBENCH_DIR_NAME, get_bundle_root, is_frozen_runtime

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_GITHUB_REPO = "Gaviniar/PaperWorkbench"
ALLOWED_GITHUB_DOWNLOAD_HOSTS: FrozenSet[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+[\*\s]?(.+?)\s*$")
_SEMVER_RE = re.compile(
    r"^[vV]?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)

_update_apply_lock = asyncio.Lock()


def _pending(root: Path) -> Path:
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    return root / ".paper-workbench" / f"upgrade-{identity}.pending"


def get_updates_download_dir() -> Path:
    return (Path.home() / WORKBENCH_DIR_NAME / "updates").resolve()


def get_current_version(repo_root: Optional[Path] = None) -> str:
    """Read canonical app version from bundled or repository root VERSION file."""
    candidates: List[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / "VERSION")
    else:
        candidates.append(get_bundle_root() / "VERSION")
        candidates.append(REPO_ROOT / "VERSION")
    for ver_file in candidates:
        marker = _pending(ver_file.parent)
        if not is_frozen_runtime() and marker.is_file():
            version = marker.read_text(encoding="utf-8").strip()
            if _SEMVER_RE.fullmatch(version):
                return version
        if ver_file.exists():
            raw = ver_file.read_text(encoding="utf-8", errors="ignore").strip()
            if raw:
                return raw.lstrip("vV")
    return "0.0.1"


def normalize_github_repo(raw_repo: Optional[str]) -> str:
    """Validate and return 'owner/repo' slug (prevents SSRF via malformed setting)."""
    candidate = (raw_repo or DEFAULT_GITHUB_REPO).strip()
    if candidate.startswith("https://github.com/"):
        candidate = candidate[len("https://github.com/") :]
    elif candidate.startswith("git@github.com:"):
        candidate = candidate[len("git@github.com:") :]
    if candidate.endswith(".git"):
        candidate = candidate[:-4]
    candidate = candidate.strip("/")
    if not _REPO_SLUG_RE.match(candidate):
        return DEFAULT_GITHUB_REPO
    return candidate


def is_allowed_github_download_url(
    raw_url: str,
    *,
    allowed_hosts: FrozenSet[str] = ALLOWED_GITHUB_DOWNLOAD_HOSTS,
    require_https: bool = True,
) -> bool:
    """Verify URL strictly uses HTTPS (unless explicitly overridden in unit tests) and an allowed GitHub host."""
    try:
        parsed = urlparse((raw_url or "").strip())
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if require_https and scheme != "https":
        return False
    if not require_https and scheme not in ("https", "http"):
        return False
    return host in allowed_hosts


def parse_sha256sums(text: str) -> Dict[str, str]:
    """Parse standard sha256sum output lines into {lowercase_basename: lowercase_hex}."""
    mapping: Dict[str, str] = {}
    for line in (text or "").splitlines():
        m = _SHA256_LINE_RE.match(line)
        if not m:
            continue
        digest = m.group(1).lower()
        raw_name = m.group(2).strip().lstrip("./\\")
        base = Path(raw_name).name.lower()
        if base:
            mapping[base] = digest
    return mapping


def parse_semver(version: str) -> Optional[Tuple[Tuple[int, int, int], Optional[Tuple[Tuple[int, Any], ...]]]]:
    """Parse SemVer string into sortable tuple ((major, minor, patch), prerelease_key_or_None)."""
    s = (version or "").strip()
    m = _SEMVER_RE.match(s)
    if not m:
        return None
    major = int(m.group("major"))
    minor = int(m.group("minor") or 0)
    patch = int(m.group("patch") or 0)
    pre_raw = m.group("pre")
    if not pre_raw:
        return ((major, minor, patch), None)
    parts: List[Tuple[int, Any]] = []
    for token in pre_raw.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token.lower()))
    return ((major, minor, patch), tuple(parts))


def compare_semver(left: str, right: str) -> int:
    """Return +1 if left > right, -1 if left < right, 0 if equal (per SemVer 2.0.0)."""
    pl = parse_semver(left)
    pr = parse_semver(right)
    if pl is None or pr is None:
        sl = (left or "").strip().lstrip("vV")
        sr = (right or "").strip().lstrip("vV")
        if sl == sr:
            return 0
        return 1 if sl > sr else -1
    if pl[0] != pr[0]:
        return 1 if pl[0] > pr[0] else -1
    if pl[1] is None and pr[1] is None:
        return 0
    if pl[1] is None:
        return 1
    if pr[1] is None:
        return -1
    if pl[1] == pr[1]:
        return 0
    return 1 if pl[1] > pr[1] else -1


def _run_cmd_sync(
    args: List[str],
    *,
    cwd: Path,
    timeout: float = 120.0,
) -> Tuple[int, str, str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


async def _run_cmd(
    args: List[str],
    *,
    cwd: Path,
    timeout: float = 120.0,
) -> Tuple[int, str, str]:
    return await asyncio.to_thread(_run_cmd_sync, args, cwd=cwd, timeout=timeout)


def _inspect_git_checkout(repo_root: Path = REPO_ROOT, *, packaged: Optional[bool] = None) -> Dict[str, Any]:
    is_pkg = is_frozen_runtime() if packaged is None else packaged
    if is_pkg:
        return {
            "git_available": False,
            "git_dirty": False,
            "git_dirty_files": [],
            "git_branch": "",
            "git_has_origin": False,
        }
    git_bin = shutil.which("git")
    has_git_dir = (repo_root / ".git").exists()
    if not git_bin or not has_git_dir:
        return {
            "git_available": False,
            "git_dirty": False,
            "git_dirty_files": [],
            "git_branch": "",
            "git_has_origin": False,
        }
    try:
        rc_s, out_s, _ = _run_cmd_sync([git_bin, "status", "--porcelain"], cwd=repo_root, timeout=10.0)
        if rc_s != 0:
            raise RuntimeError("git status failed")
        dirty_files = [line[3:].strip() for line in out_s.splitlines() if line.strip()][:12] if rc_s == 0 else []
        rc_b, out_b, _ = _run_cmd_sync(
            [git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout=10.0
        )
        if rc_b != 0 or not out_b:
            raise RuntimeError("git branch unavailable")
        branch = out_b
        rc_r, out_r, _ = _run_cmd_sync([git_bin, "remote"], cwd=repo_root, timeout=10.0)
        if rc_r != 0:
            raise RuntimeError("git remote unavailable")
        remotes = {line.strip() for line in out_r.splitlines() if line.strip()} if rc_r == 0 else set()
        return {
            "git_available": True,
            "git_dirty": len(dirty_files) > 0,
            "git_dirty_files": dirty_files,
            "git_branch": branch,
            "git_has_origin": "origin" in remotes,
        }
    except Exception:
        return {
            "git_available": False,
            "git_dirty": False,
            "git_dirty_files": [],
            "git_branch": "",
            "git_has_origin": False,
        }


def _match_platform_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return matching platform installer/archive asset from a GitHub Release if any."""
    if sys.platform == "win32":
        exts = (".exe", ".msi", ".zip")
    elif sys.platform == "darwin":
        exts = (".dmg", ".pkg", ".zip")
    else:
        exts = (".appimage", ".deb", ".rpm", ".tar.gz")
    for ext in exts:
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if name.endswith(ext):
                return asset
    return None


def _match_checksums_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        if name in ("sha256sums.txt", "sha256sums"):
            return asset
    return None


async def _fetch_verified_stream(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Dict[str, str],
    allowed_hosts: FrozenSet[str],
    require_https: bool,
    dest_file: Optional[Path] = None,
    max_redirects: int = 5,
) -> Tuple[Optional[bytes], str]:
    """Download URL validating EVERY redirect hop against the strict GitHub host allowlist."""
    current_url = url
    for _ in range(max_redirects + 1):
        if not is_allowed_github_download_url(
            current_url,
            allowed_hosts=allowed_hosts,
            require_https=require_https,
        ):
            raise ValueError(f"下载链接不在允许的 GitHub 官方域名范围内：{current_url}")

        async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise ValueError(f"重定向响应缺少 Location 头（HTTP {resp.status_code}）")
                current_url = urljoin(current_url, loc)
                continue
            if resp.status_code >= 400:
                raise ValueError(f"下载失败，远程返回 HTTP {resp.status_code}")

            hasher = hashlib.sha256()
            if dest_file is not None:
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                with open(dest_file, "wb") as fh:
                    async for chunk in resp.aiter_bytes(65536):
                        if chunk:
                            hasher.update(chunk)
                            fh.write(chunk)
                return None, hasher.hexdigest()

            chunks: List[bytes] = []
            async for chunk in resp.aiter_bytes(65536):
                if chunk:
                    hasher.update(chunk)
                    chunks.append(chunk)
            return b"".join(chunks), hasher.hexdigest()

    raise ValueError("重定向次数超过安全上限")


async def check_for_updates(
    *,
    github_repo: Optional[str] = None,
    repo_root: Optional[Path] = None,
    timeout: float = 10.0,
    api_base_url: str = "https://api.github.com",
    packaged: Optional[bool] = None,
    allowed_download_hosts: FrozenSet[str] = ALLOWED_GITHUB_DOWNLOAD_HOSTS,
    require_https_downloads: bool = True,
) -> Dict[str, Any]:
    """Query GitHub Releases API for the latest release and compare with current local version."""
    is_pkg = is_frozen_runtime() if packaged is None else packaged
    effective_root = repo_root if repo_root is not None else REPO_ROOT
    current_version = get_current_version(repo_root)
    repo_slug = normalize_github_repo(github_repo)
    git_info = await asyncio.to_thread(_inspect_git_checkout, effective_root, packaged=is_pkg)
    release_api_url = f"{api_base_url.rstrip('/')}/repos/{repo_slug}/releases/latest"
    releases_page_url = f"https://github.com/{repo_slug}/releases"

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"PaperWorkbench/{current_version}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    base_empty: Dict[str, Any] = {
        "current_version": current_version,
        "latest_version": current_version,
        "tag_name": f"v{current_version}",
        "release_name": "",
        "release_notes": "",
        "published_at": "",
        "html_url": releases_page_url,
        "has_update": False,
        "github_repo": repo_slug,
        "packaged": is_pkg,
        "update_mode": "git" if git_info["git_available"] else "manual",
        "can_auto_apply": False,
        "can_download_installer": False,
        "assets": [],
        "recommended_asset": None,
        "checksums_asset": None,
        **git_info,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=True, follow_redirects=True) as client:
            resp = await client.get(release_api_url, headers=headers)
    except Exception as exc:
        return {**base_empty, "ok": False, "error": f"无法连接 GitHub Releases：{exc}"}

    if resp.status_code == 404:
        return {
            **base_empty,
            "ok": True,
            "error": "",
            "message": "GitHub 仓库当前暂无正式 Release。",
        }

    if resp.status_code >= 400:
        return {**base_empty, "ok": False, "error": f"GitHub API 返回 HTTP {resp.status_code}"}

    data = resp.json()
    tag_name = str(data.get("tag_name") or "").strip()
    latest_version = tag_name.lstrip("vV") or current_version
    raw_assets = data.get("assets") or []
    assets: List[Dict[str, Any]] = []
    for a in raw_assets:
        if isinstance(a, dict) and a.get("browser_download_url"):
            assets.append(
                {
                    "name": str(a.get("name") or ""),
                    "size": int(a.get("size") or 0),
                    "digest": str(a.get("digest") or "").lower(),
                    "download_url": str(a.get("browser_download_url") or ""),
                }
            )
    recommended_asset = _match_platform_asset(assets)
    checksums_asset = _match_checksums_asset(assets)
    has_update = compare_semver(latest_version, current_version) > 0

    if git_info["git_available"]:
        update_mode = "git"
    elif recommended_asset is not None:
        update_mode = "installer"
    else:
        update_mode = "manual"

    can_auto_apply = bool(has_update and update_mode == "git" and not git_info["git_dirty"])
    can_download_installer = bool(
        has_update
        and recommended_asset is not None
        and checksums_asset is not None
        and is_allowed_github_download_url(
            recommended_asset["download_url"],
            allowed_hosts=allowed_download_hosts,
            require_https=require_https_downloads,
        )
        and is_allowed_github_download_url(
            checksums_asset["download_url"],
            allowed_hosts=allowed_download_hosts,
            require_https=require_https_downloads,
        )
    )

    return {
        "ok": True,
        "current_version": current_version,
        "latest_version": latest_version,
        "tag_name": tag_name or f"v{latest_version}",
        "release_name": str(data.get("name") or tag_name or f"v{latest_version}"),
        "release_notes": str(data.get("body") or ""),
        "published_at": str(data.get("published_at") or ""),
        "html_url": str(data.get("html_url") or releases_page_url),
        "has_update": has_update,
        "github_repo": repo_slug,
        "packaged": is_pkg,
        "update_mode": update_mode,
        "can_auto_apply": can_auto_apply,
        "can_download_installer": can_download_installer,
        "assets": assets,
        "recommended_asset": recommended_asset,
        "checksums_asset": checksums_asset,
        **git_info,
        "error": "",
    }


async def download_and_verify_installer(
    *,
    github_repo: Optional[str] = None,
    repo_root: Optional[Path] = None,
    download_dir: Optional[Path] = None,
    api_base_url: str = "https://api.github.com",
    allowed_download_hosts: FrozenSet[str] = ALLOWED_GITHUB_DOWNLOAD_HOSTS,
    require_https_downloads: bool = True,
    timeout: float = 300.0,
    expected: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Download latest Windows/platform installer from official GitHub domains and strictly verify SHA-256."""
    async with _update_apply_lock:
        current_version = get_current_version(repo_root)
        check = await check_for_updates(
            github_repo=github_repo,
            repo_root=repo_root,
            api_base_url=api_base_url,
            packaged=True,
            allowed_download_hosts=allowed_download_hosts,
            require_https_downloads=require_https_downloads,
        )
        if not check.get("ok"):
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": current_version,
                "error": check.get("error") or "获取 Release 信息失败。",
            }
        if not check.get("has_update"):
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": check.get("latest_version", current_version),
                "error": "当前已是最新版本，无需下载安装包。",
            }

        installer_asset = check.get("recommended_asset")
        checksums_asset = check.get("checksums_asset")
        if not installer_asset or not installer_asset.get("download_url"):
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": check["latest_version"],
                "error": "该 Release 未附带当前操作系统的安装程序。",
            }
        if not checksums_asset or not checksums_asset.get("download_url"):
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": check["latest_version"],
                "error": "该 Release 缺少 SHA256SUMS.txt 校验文件，已拒绝未经校验的安装包自动下载。",
            }

        if expected is not None and (
            any(expected.get(k) != check.get(k) for k in ("github_repo", "tag_name", "recommended_asset", "checksums_asset"))
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", installer_asset.get("digest", ""))
            or installer_asset["name"] != f"PaperWorkbench-Setup-{check['latest_version']}.exe"
        ):
            return {"ok": False, "verified": False, "current_version": current_version,
                    "latest_version": check["latest_version"], "error": "发布目标已变更或缺少摘要，请重新检查更新。"}
        raw_name = Path(str(installer_asset["name"])).name
        if not _SAFE_FILENAME_RE.match(raw_name):
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": check["latest_version"],
                "error": f"非法的安装包文件名：{raw_name}",
            }

        target_dir = (download_dir or get_updates_download_dir()).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        part_path = target_dir / f"{raw_name}.part"
        final_path = target_dir / raw_name
        headers = {"User-Agent": f"PaperWorkbench/{current_version}"}

        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=True) as client:
                sums_bytes, sums_sha = await _fetch_verified_stream(
                    client,
                    str(checksums_asset["download_url"]),
                    headers=headers,
                    allowed_hosts=allowed_download_hosts,
                    require_https=require_https_downloads,
                )
                if checksums_asset.get("digest") and checksums_asset["digest"] != "sha256:" + sums_sha:
                    raise ValueError("GitHub 校验文件摘要不一致。")
                sums_map = parse_sha256sums((sums_bytes or b"").decode("utf-8"))
                expected_sha = sums_map.get(raw_name.lower())
                if not expected_sha:
                    return {
                        "ok": False,
                        "verified": False,
                        "current_version": current_version,
                        "latest_version": check["latest_version"],
                        "error": f"SHA256SUMS.txt 中未包含 {raw_name} 的校验记录。",
                    }

                _, actual_sha = await _fetch_verified_stream(
                    client,
                    str(installer_asset["download_url"]),
                    headers=headers,
                    allowed_hosts=allowed_download_hosts,
                    require_https=require_https_downloads,
                    dest_file=part_path,
                )

                if installer_asset.get("digest") and installer_asset["digest"] != "sha256:" + actual_sha.lower():
                    raise ValueError("GitHub 安装包摘要不一致。")
                if actual_sha.lower() != expected_sha.lower():
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {
                        "ok": False,
                        "verified": False,
                        "current_version": current_version,
                        "latest_version": check["latest_version"],
                        "error": (
                            f"安装包 SHA-256 校验不匹配，已自动删除下载文件。\n"
                            f"期望：{expected_sha}\n实际：{actual_sha}"
                        ),
                    }

                os.replace(part_path, final_path)
                return {
                    "ok": True,
                    "verified": True,
                    "github_repo": check["github_repo"],
                    "current_version": current_version,
                    "latest_version": check["latest_version"],
                    "tag_name": check["tag_name"],
                    "file_name": raw_name,
                    "installer_path": str(final_path),
                    "sha256": actual_sha.lower(),
                    "size": int(final_path.stat().st_size),
                    "error": "",
                }
        except Exception as exc:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": False,
                "verified": False,
                "current_version": current_version,
                "latest_version": check["latest_version"],
                "error": f"下载或校验安装包失败：{exc}",
            }


async def apply_github_update(
    *,
    tag_name: Optional[str] = None,
    github_repo: Optional[str] = None,
    repo_root: Path = REPO_ROOT,
    api_base_url: str = "https://api.github.com",
    skip_install_steps: bool = False,
) -> Dict[str, Any]:
    """Safely fast-forward a clean local Git installation to the requested GitHub Release tag."""
    async with _update_apply_lock:
        previous_version = get_current_version(repo_root)
        repo_slug = normalize_github_repo(github_repo)
        git_bin = shutil.which("git")
        git_info = await asyncio.to_thread(_inspect_git_checkout, repo_root, packaged=False)

        if not git_bin or not git_info["git_available"]:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": [],
                "error": "当前运行目录不是 Git 仓库，请下载新版安装包完成更新。",
            }

        if git_info["git_dirty"]:
            return {
                "ok": False,
                "dirty_working_tree": True,
                "dirty_files": git_info["git_dirty_files"],
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": [],
                "error": "检测到本地仓库存在未提交改动，为避免覆盖本地代码已停止自动更新；请先提交或暂存本地改动，或手动前往 GitHub Release 页面更新。",
            }

        target_tag = (tag_name or "").strip()
        if not target_tag:
            check = await check_for_updates(
                github_repo=repo_slug,
                repo_root=repo_root,
                api_base_url=api_base_url,
                packaged=False,
            )
            if not check.get("ok"):
                return {
                    "ok": False,
                    "previous_version": previous_version,
                    "updated_to": previous_version,
                    "needs_restart": False,
                    "steps": [],
                    "error": check.get("error") or "无法获取最新版本信息。",
                }
            if not check.get("has_update"):
                return {
                    "ok": True,
                    "already_up_to_date": True,
                    "previous_version": previous_version,
                    "updated_to": previous_version,
                    "tag_name": check.get("tag_name") or f"v{previous_version}",
                    "needs_restart": False,
                    "steps": ["当前已是最新版本，无需更新。"],
                    "error": "",
                }
            target_tag = str(check.get("tag_name") or "").strip()

        if not _SAFE_TAG_RE.match(target_tag) or ".." in target_tag:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": [],
                "error": f"非法的 Release 标签名：{target_tag}",
            }

        steps: List[str] = []
        remote_target = "origin" if git_info["git_has_origin"] else f"https://github.com/{repo_slug}.git"

        rc_head, prev_head, err_head = await _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=repo_root, timeout=15.0)
        if rc_head != 0 or not prev_head:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": steps,
                "error": f"无法读取当前 Git HEAD：{err_head}",
            }

        rc_fetch, _, err_fetch = await _run_cmd(
            [git_bin, "fetch", "--tags", remote_target],
            cwd=repo_root,
            timeout=120.0,
        )
        if rc_fetch != 0:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": steps,
                "error": f"拉取 GitHub 标签失败：{err_fetch}",
            }
        steps.append(f"已从 {remote_target} 拉取最新 Release 标签")

        rc_rev, target_commit, err_rev = await _run_cmd(
            [git_bin, "rev-parse", "--verify", f"refs/tags/{target_tag}^{{commit}}"],
            cwd=repo_root,
            timeout=15.0,
        )
        if rc_rev != 0 or not target_commit:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": steps,
                "error": f"未找到 Release 标签 {target_tag} 对应的提交：{err_rev}",
            }

        marker = _pending(repo_root)
        if target_commit == prev_head and not marker.exists():
            return {
                "ok": True,
                "already_up_to_date": True,
                "previous_version": previous_version,
                "updated_to": get_current_version(repo_root),
                "tag_name": target_tag,
                "needs_restart": False,
                "steps": steps + [f"本地代码已处于 {target_tag}"],
                "error": "",
            }

        rc_anc, _, _ = await _run_cmd(
            [git_bin, "merge-base", "--is-ancestor", prev_head, target_commit],
            cwd=repo_root,
            timeout=15.0,
        )
        if rc_anc != 0:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": steps,
                "error": f"本地分支与 {target_tag} 存在分叉（无法安全快进合并），已中止以保护本地提交。",
            }

        def failed(message):
            return dict(ok=False, previous_version=previous_version, updated_to=previous_version,
                        tag_name=target_tag, needs_restart=False, steps=steps, error=message)

        jobs = []
        if not skip_install_steps:
            npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
            uv = shutil.which("uv")
            if not npm or not uv:
                return failed("更新需要 uv 和 npm，请先安装。")
            rc, version, _ = await _run_cmd([git_bin, "show", f"{target_commit}:VERSION"], cwd=repo_root, timeout=15)
            if rc or version.strip().lstrip("vV") != target_tag.lstrip("vV"):
                return failed("目标提交的版本号与标签不一致。")
            jobs = [
                ("backend", [uv, "sync", "--frozen", "--inexact"]),
                ("frontend", [npm, "ci"]),
                ("frontend", [npm, "run", "build"]),
                ("desktop", [npm, "install", "--no-save", "--no-audit"]),
            ]
            marker.parent.mkdir(exist_ok=True)
            marker.write_text(previous_version, encoding="utf-8")

        if git_info["git_branch"] and git_info["git_branch"] != "HEAD":
            rc_upd, _, err_upd = await _run_cmd(
                [git_bin, "merge", "--ff-only", target_commit],
                cwd=repo_root,
                timeout=60.0,
            )
        else:
            rc_upd, _, err_upd = await _run_cmd(
                [git_bin, "checkout", "--detach", target_tag],
                cwd=repo_root,
                timeout=60.0,
            )
        if rc_upd != 0:
            return {
                "ok": False,
                "previous_version": previous_version,
                "updated_to": previous_version,
                "needs_restart": False,
                "steps": steps,
                "error": f"切换至 {target_tag} 失败：{err_upd}",
            }
        steps.append(f"已快进更新源码至 {target_tag}")

        for folder, cmd in jobs:
            try:
                rc, _, err = await _run_cmd(cmd, cwd=repo_root / folder, timeout=300.0)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return failed(f"{folder} 更新失败，请重试。{exc}")
            if rc:
                return failed(f"{folder} 更新失败，修复后可重试同一版本。{err[:200]}")
            steps.append(f"{folder} · {cmd[1]} 完成")
        marker.unlink(missing_ok=True)

        new_version = get_current_version(repo_root)
        return {
            "ok": True,
            "already_up_to_date": False,
            "previous_version": previous_version,
            "updated_to": new_version,
            "tag_name": target_tag,
            "needs_restart": True,
            "steps": steps,
            "error": "",
        }
