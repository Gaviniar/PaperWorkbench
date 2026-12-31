"""Reproducible Windows standalone desktop installer builder for Paper Workbench.

Steps:
1. Build production frontend bundle (`frontend/dist`) with local Monaco, PDF.js, and KaTeX assets.
2. Freeze FastAPI backend (`backend/run_server.py`) via PyInstaller `--onedir` including clean
   `samples/demo-paper`, `VERSION`, and `frontend/dist`.
3. Package Electron NSIS installer (`PaperWorkbench-Setup-<version>.exe`) via `electron-builder`.
4. Run a real standalone smoke test against `desktop/dist/win-unpacked/Paper Workbench.exe`
   in an isolated temporary user profile, verifying `/api/health`, renderer bridge, writable
   demo-paper provisioning, and clean backend process shutdown.
5. Copy final installer into `release/` and generate `release/SHA256SUMS.txt`.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
FRONTEND_DIR = ROOT / "frontend"
DESKTOP_DIR = ROOT / "desktop"
RELEASE_DIR = ROOT / "release"
ICON_PATH = DESKTOP_DIR / "build" / "icon.ico"

WINDOWS = os.name == "nt"
PYTHON = BACKEND_DIR / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
if not PYTHON.exists():
    PYTHON = Path(sys.executable)


def read_version() -> str:
    vf = ROOT / "VERSION"
    if vf.exists():
        raw = vf.read_text(encoding="utf-8").strip().lstrip("vV")
        if raw:
            return raw
    return "0.0.1"


def _png_encode(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type None
        raw.extend(rgba[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def _render_icon_png(size: int) -> bytes:
    """Render a crisp minimalist Zinc-950 rounded-tile icon with dual-column paper emblem."""
    rgba = bytearray(size * size * 4)
    # 2x2 supersampling for smooth anti-aliased edges
    ss = 2
    sub = size * ss

    def sample(nx: float, ny: float) -> tuple[int, int, int, int]:
        # Outer rounded square mask (radius 0.22)
        pad = 0.04
        rad = 0.22
        cx = max(pad + rad, min(1.0 - pad - rad, nx))
        cy = max(pad + rad, min(1.0 - pad - rad, ny))
        dx, dy = nx - cx, ny - cy
        dist = (dx * dx + dy * dy) ** 0.5
        if dist > rad:
            return (0, 0, 0, 0)

        # Subtle crisp Zinc border
        if dist > rad - 0.025:
            return (54, 54, 64, 255)

        # Deep Zinc-950 gradient background
        bg_r = int(16 + ny * 12)
        bg_g = int(16 + ny * 12)
        bg_b = int(20 + ny * 16)
        r, g, b, a = bg_r, bg_g, bg_b, 255

        # Centered crisp dual-column manuscript card (x: 0.21..0.79, y: 0.17..0.83)
        px0, px1 = 0.21, 0.79
        py0, py1 = 0.17, 0.83
        fold = 0.14
        in_page = px0 <= nx <= px1 and py0 <= ny <= py1
        in_cut_corner = (nx > px1 - fold) and (ny < py0 + fold) and ((nx - (px1 - fold)) + (py0 + fold - ny) > fold)
        if in_page and not in_cut_corner:
            # Folded corner triangle highlight
            in_fold_tri = (nx >= px1 - fold) and (ny <= py0 + fold)
            if in_fold_tri:
                return (212, 212, 220, 255)
            # Crisp paper white
            r, g, b = 248, 248, 250

            # Center vertical divider (bilingual PDF | Translation split)
            if abs(nx - 0.50) < 0.012 and 0.30 <= ny <= 0.76:
                return (208, 210, 218, 255)

            # Left column lines (PDF layout bars)
            if 0.27 <= nx <= 0.45:
                for ly in (0.34, 0.43, 0.52, 0.61, 0.70):
                    if abs(ny - ly) < 0.019:
                        return (39, 39, 46, 255)

            # Right column accent lines (emerald/teal bilingual & SyncTeX highlights)
            if 0.55 <= nx <= 0.73:
                for idx, ly in enumerate((0.34, 0.43, 0.52, 0.61, 0.70)):
                    if abs(ny - ly) < 0.019:
                        if idx in (0, 2):
                            return (16, 185, 129, 255)  # emerald accent
                        return (113, 113, 122, 255)

            # Header accent bar across top-left of paper
            if 0.27 <= nx <= 0.56 and abs(ny - 0.24) < 0.024:
                return (24, 24, 29, 255)

        return (r, g, b, a)

    for y in range(size):
        for x in range(size):
            sr = sg = sb = sa = 0
            for sy in range(ss):
                for sx in range(ss):
                    nx = (x * ss + sx + 0.5) / sub
                    ny = (y * ss + sy + 0.5) / sub
                    pr, pg, pb, pa = sample(nx, ny)
                    sr += pr * pa
                    sg += pg * pa
                    sb += pb * pa
                    sa += pa
            off = (y * size + x) * 4
            if sa > 0:
                rgba[off] = min(255, sr // sa)
                rgba[off + 1] = min(255, sg // sa)
                rgba[off + 2] = min(255, sb // sa)
                rgba[off + 3] = min(255, sa // (ss * ss))
    return _png_encode(size, size, bytes(rgba))


def ensure_app_icon(icon_path: Path = ICON_PATH) -> None:
    """Generate multi-resolution PNG-compressed Windows .ico if missing."""
    if icon_path.exists() and icon_path.stat().st_size > 1000:
        return
    icon_path.parent.mkdir(parents=True, exist_ok=True)
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = [(s, _render_icon_png(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    entries = bytearray()
    offset = 6 + 16 * len(images)
    for s, data in images:
        dim = 0 if s >= 256 else s
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        offset += len(data)
    blob = header + bytes(entries) + b"".join(data for _, data in images)
    icon_path.write_bytes(blob)
    print(f"[icon] Generated {icon_path} ({len(blob)} bytes)")


def run_step(title: str, cmd: List[str], *, cwd: Path, env: dict | None = None) -> None:
    print(f"\n=== {title} ===", flush=True)
    print("CMD:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(cwd), env=env, check=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_frontend() -> None:
    npm_cmd = shutil.which("npm.cmd" if WINDOWS else "npm") or "npm"
    run_step("1/5 Build Frontend Production Bundle", [npm_cmd, "run", "build"], cwd=FRONTEND_DIR)
    dist_index = FRONTEND_DIR / "dist" / "index.html"
    if not dist_index.exists():
        raise RuntimeError(f"Frontend build output missing: {dist_index}")


def freeze_backend() -> Path:
    sep = ";" if WINDOWS else ":"
    with tempfile.TemporaryDirectory(prefix="pw-pyinstaller-assets-") as td:
        clean_demo = Path(td) / "demo-paper"
        for rel in ("main.tex", "refs.bib", "sections/intro.tex", "sections/method.tex"):
            source = ROOT / "samples" / "demo-paper" / rel
            if source.resolve() != source.absolute():
                raise RuntimeError(f"Unexpected linked demo asset: {rel}")
            dest = clean_demo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        cmd = [
            str(PYTHON),
            "-m",
            "PyInstaller",
            "--onedir",
            "--exclude-module", "pytest",
            "--exclude-module", "_pytest",
            "--noconfirm",
            "--clean",
            "--specpath",
            td,
            "--name",
            "paper-workbench-backend",
            "--add-data",
            f"{ROOT / 'VERSION'}{sep}.",
            "--add-data",
            f"{FRONTEND_DIR / 'dist'}{sep}frontend/dist",
            "--add-data",
            f"{clean_demo}{sep}samples/demo-paper",
            "--collect-submodules",
            "app",
            "--collect-submodules",
            "uvicorn",
            "--collect-submodules",
            "fastapi",
            "--collect-submodules",
            "starlette",
            "--collect-submodules",
            "anyio",
            "--collect-submodules",
            "watchfiles",
            "--collect-submodules",
            "rapidfuzz",
            "--collect-submodules",
            "httpx",
            "--collect-submodules",
            "httpcore",
            "--collect-submodules",
            "h11",
            "--collect-submodules",
            "websockets",
            "--collect-submodules",
            "pydantic",
            "--collect-submodules",
            "pydantic_core",
            "--collect-data",
            "certifi",
            str(BACKEND_DIR / "run_server.py"),
        ]
        run_step("2/5 Freeze Backend via PyInstaller (--onedir)", cmd, cwd=BACKEND_DIR)

    exe_path = BACKEND_DIR / "dist" / "paper-workbench-backend" / "paper-workbench-backend.exe"
    if not exe_path.exists():
        raise RuntimeError(f"Frozen backend executable missing: {exe_path}")
    return exe_path


def build_electron_installer() -> Path:
    ensure_app_icon()
    npm_cmd = shutil.which("npm.cmd" if WINDOWS else "npm") or "npm"
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    # Disable auto code-signing attempts when no certificate is configured locally
    env.setdefault("CSC_IDENTITY_AUTO_DISCOVERY", "false")
    run_step("3/5 Build Windows NSIS Installer (electron-builder)", [npm_cmd, "run", "pack:win"], cwd=DESKTOP_DIR, env=env)
    version = read_version()
    setup_exe = DESKTOP_DIR / "dist" / f"PaperWorkbench-Setup-{version}.exe"
    if not setup_exe.exists():
        raise RuntimeError(f"Expected NSIS installer not found: {setup_exe}")
    return setup_exe


def smoke_test_packaged_app(unpacked_exe: Path | None = None, *, preview: bool = False) -> None:
    unpacked_exe = unpacked_exe or DESKTOP_DIR / "dist" / "win-unpacked" / "Paper Workbench.exe"
    if not unpacked_exe.exists():
        raise RuntimeError(f"Unpacked Electron app not found: {unpacked_exe}")

    print("\n=== 4/5 Smoke Test Packaged Standalone Desktop App ===", flush=True)
    subprocess.run(["node", "build/check-icon.cjs", str(unpacked_exe.resolve())], cwd=DESKTOP_DIR, check=True)
    with tempfile.TemporaryDirectory(prefix="pw-packaged-smoke-") as td:
        tmp_home = Path(td) / "home"
        roaming = tmp_home / "AppData" / "Roaming"
        local_app = tmp_home / "AppData" / "Local"
        roaming.mkdir(parents=True, exist_ok=True)
        local_app.mkdir(parents=True, exist_ok=True)
        report_file = Path(td) / "smoke-report.json"

        env = {k: v for k, v in os.environ.items() if k.upper() != "ELECTRON_RUN_AS_NODE"}
        env.update(
            {
                "USERPROFILE": str(tmp_home),
                "HOME": str(tmp_home),
                "PAPER_WORKBENCH_HOME": str(tmp_home / ".paper-workbench"),
                "APPDATA": str(roaming),
                "LOCALAPPDATA": str(local_app),
                "PW_SMOKE_TEST": "1",
                "PW_SMOKE_OUT": str(report_file),
                "PW_PORT": "18765",
            }
        )
        proc = subprocess.run(
            [str(unpacked_exe)],
            cwd=str(unpacked_exe.parent),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        if proc.returncode != 0 or not report_file.exists():
            raise RuntimeError(
                f"Packaged app smoke test failed (rc={proc.returncode}).\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        report = json.loads(report_file.read_text(encoding="utf-8"))
        print("SMOKE REPORT:", json.dumps(report, indent=2, ensure_ascii=False), flush=True)
        if not report.get("ok") or not report.get("packaged"):
            raise RuntimeError(f"Unexpected smoke report payload: {report}")
        installed_id = json.loads((DESKTOP_DIR / "package.json").read_text(encoding="utf-8"))["build"]["appId"]
        expected_id = installed_id + (".preview" if preview else "")
        if report.get("appId") != expected_id:
            raise RuntimeError(f"Unexpected Windows AppUserModelID, expected {expected_id}")
        if not report.get("renderer", {}).get("hasDesktop"):
            raise RuntimeError(f"window.paperDesktop bridge missing in packaged renderer: {report}")

        if not report["renderer"].get("draftOk") or report["renderer"]["appVersion"] != read_version():
            raise RuntimeError("Packaged draft storage or desktop version failed")
        if report["renderer"]["health"].get("version") != read_version():
            raise RuntimeError("Packaged backend version mismatch")

        # Verify writable demo paper was provisioned inside user home (never writing into Program Files)
        user_demo_main = tmp_home / ".paper-workbench" / "demo-paper" / "main.tex"
        if not user_demo_main.exists():
            raise RuntimeError(f"Writable demo paper was not provisioned at {user_demo_main}")

        # Verify backend process exited cleanly (no lingering frozen backend on port 18765)
        time.sleep(0.5)
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", int(report["port"]))) == 0:
                raise RuntimeError(f"Orphan backend still listening on port {report['port']} after app exit!")
    print("Packaged standalone smoke test PASSED!", flush=True)


def export_release_artifacts(setup_exe: Path) -> None:
    print("\n=== 5/5 Export Release Artifacts & SHA256SUMS.txt ===", flush=True)
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    dest_exe = RELEASE_DIR / setup_exe.name
    shutil.copy2(setup_exe, dest_exe)
    digest = sha256_file(dest_exe)
    sums_path = RELEASE_DIR / "SHA256SUMS.txt"
    sums_path.write_text(f"{digest}  {dest_exe.name}\n", encoding="utf-8")
    size_mb = dest_exe.stat().st_size / (1024 * 1024)
    print(f"Installer: {dest_exe} ({size_mb:.2f} MiB)")
    print(f"SHA-256  : {digest}")
    print(f"Checksums: {sums_path}")


def main() -> None:
    from check_versions import check
    check()
    args = set(sys.argv[1:])
    ensure_app_icon()
    if "--skip-frontend" not in args:
        build_frontend()
    if "--skip-backend" not in args:
        freeze_backend()
    setup_exe = build_electron_installer()
    smoke_test_packaged_app()
    export_release_artifacts(setup_exe)
    print("\nALL WINDOWS INSTALLER BUILD & VERIFICATION STEPS SUCCEEDED!", flush=True)


if __name__ == "__main__":
    main()
