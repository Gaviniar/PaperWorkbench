"""Run the release matrix from an isolated copy, using this checkout's installed tools."""
from __future__ import annotations

import argparse
import concurrent.futures
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
WINDOWS = os.name == "nt"
PYTHON = ROOT / "backend/.venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
BIN = FRONTEND / "node_modules/.bin"


def environment(home):
    return dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="1",
                PAPER_WORKBENCH_HOME=str(home / ".paper-workbench"),
                DEEPL_AUTH_KEY="", DEEPSEEK_API_KEY="", OPENAI_API_KEY="")


def copy_backend(dest):
    ignore = shutil.ignore_patterns("__pycache__", ".paper-workbench", ".pytest_cache")
    for part in ("backend/app", "backend/tests", "samples"):
        shutil.copytree(ROOT / part, dest / part, ignore=ignore)
    shutil.copy2(ROOT / "backend/pyproject.toml", dest / "backend")
    if (ROOT / "backend/run_server.py").exists():
        shutil.copy2(ROOT / "backend/run_server.py", dest / "backend")
    if (ROOT / "VERSION").exists():
        shutil.copy2(ROOT / "VERSION", dest / "VERSION")


def backend(file):
    with tempfile.TemporaryDirectory(prefix="pw-suite-") as td:
        work = Path(td)
        copy_backend(work)
        proc = subprocess.run(
            [str(PYTHON), "-m", "pytest", "-q", "--tb=short", "tests/" + file.name],
            cwd=work / "backend", env=environment(work), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=900,
        )
        print(file.name, proc.stdout.strip().splitlines()[-1:] if not proc.returncode else proc.stdout, flush=True)
        return proc.returncode == 0


def frontend(release_build=False):
    temp = tempfile.TemporaryDirectory(prefix="pw-browser-")
    try:
        work = Path(temp.name)
        copy_backend(work)
        env = dict(os.environ, PW_TEST_ROOT=str(work), PW_TEST_PYTHON=str(PYTHON),
                   OPENAI_API_KEY="", DEEPL_AUTH_KEY="", DEEPSEEK_API_KEY="")
        output = FRONTEND / "dist" if release_build else work / "frontend/dist"
        for name, *args in [
            ("vitest", "run"), ("tsc", "-b" if release_build else "--noEmit"),
            ("vite", "build", "--logLevel", "warn", "--outDir", str(output)),
            ("playwright", "test", "--output", str(work / "results")),
        ]:
            cmd = BIN / (name + (".cmd" if WINDOWS else ""))
            print("Running", name, flush=True)
            subprocess.run([str(cmd), *args], cwd=FRONTEND, env=env, check=True, timeout=600)
            if name == "vite" and release_build:
                shutil.copytree(output, work / "frontend/dist")
        return True
    finally:
        # Windows can keep a short-lived handle after closing the browser/TeX processes.
        for attempt in range(10):
            try:
                temp.cleanup()
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--permissions", action="store_true", help="Only the isolated permission policy tests")
    mode.add_argument("--release-build", action="store_true", help="Keep the tested frontend for packaging")
    args = parser.parse_args()
    if args.permissions:
        raise SystemExit(0 if backend(ROOT / "backend/tests/test_access.py") else 1)
    suites = sorted((ROOT / "backend/tests").glob("test_*.py"))
    if not suites:
        raise SystemExit("No backend suites found")
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {pool.submit(frontend, args.release_build): "frontend"}
        jobs.update({pool.submit(backend, f): f.name for f in suites})
        for job in concurrent.futures.as_completed(jobs):
            try:
                if not job.result():
                    failed.append(jobs[job])
            except Exception as exc:
                print(jobs[job], exc, flush=True)
                failed.append(jobs[job])
    if failed:
        raise SystemExit("Failed: " + ", ".join(failed))
    print("Release matrix passed")
