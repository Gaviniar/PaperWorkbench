"""Runtime configuration, portable binary overrides, and workspace paths for Paper Workbench."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

WORKBENCH_DIR_NAME = ".paper-workbench"


def is_frozen_runtime() -> bool:
    """Return True when running inside a PyInstaller-frozen or packaged desktop distribution."""
    return bool(getattr(sys, "frozen", False)) or os.environ.get("PW_PACKAGED") == "1"


def get_bundle_root() -> Path:
    """Locate root directory containing bundled VERSION, frontend/dist, and samples/demo-paper."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


DEFAULT_DEMO_DIR = (get_bundle_root() / "samples" / "demo-paper").resolve()
USER_WRITABLE_DEMO_DIR = (Path.home() / WORKBENCH_DIR_NAME / "demo-paper").resolve()
DEFAULT_AGY_APP_DATA_DIR = (Path.home() / WORKBENCH_DIR_NAME / "agy-data").resolve()


def get_writable_demo_dir() -> Path:
    """Return a writable demo paper directory (copies bundled demo into ~/.paper-workbench/demo-paper when packaged)."""
    bundled = (get_bundle_root() / "samples" / "demo-paper").resolve()
    if not is_frozen_runtime() and os.environ.get("PW_TEST_PROFILE") != "1":
        return bundled
    base = Path.home() / WORKBENCH_DIR_NAME
    base.mkdir(parents=True, exist_ok=True)
    # Never merge templates into a user's existing directory, even after a rename.
    for index in range(1, 1001):
        dest = base / ("demo-paper" if index == 1 else f"demo-paper-{index}")
        if (dest / "main.tex").is_file():
            return dest.resolve()
        if dest.exists() or dest.is_symlink():
            continue
        try:
            shutil.copytree(bundled, dest, ignore=shutil.ignore_patterns(WORKBENCH_DIR_NAME, "*.pdf", "*.aux", "*.log", "*.synctex*"))
            return dest.resolve()
        except FileExistsError:
            continue
    raise FileExistsError("无法创建空白演示目录，请检查本地演示工程。")


@dataclass
class BinarySettings:
    """Configurable binary names/paths (defaults rely on PATH auto-detection, cross-platform)."""

    latexmk: str = "latexmk"
    synctex: str = "synctex"
    codex: str = "codex"
    agy: str = "agy"
    agy_app_data_dir: str = ""


@dataclass
class TranslationSettings:
    provider: str = "deepseek"
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-chat"
    api_key_env: str = "DEEPSEEK_API_KEY"
    concurrency: int = 3
    timeout_seconds: float = 45.0

    def resolve_api_key(self) -> Optional[str]:
        if self.provider == "ollama":
            return "ollama"
        return os.environ.get(self.api_key_env)


@dataclass
class ProjectConfig:
    root_dir: Path
    main_tex: str = "main.tex"
    compiler: str = "auto"  # auto | pdflatex | xelatex | lualatex
    shell_escape: bool = False
    page_limit: Optional[int] = None
    translation: TranslationSettings = field(default_factory=TranslationSettings)
    binaries: BinarySettings = field(default_factory=BinarySettings)

    @property
    def workbench_dir(self) -> Path:
        return self.root_dir / WORKBENCH_DIR_NAME

    @property
    def build_dir(self) -> Path:
        return self.workbench_dir / "build"

    @property
    def staging_root(self) -> Path:
        return self.workbench_dir / "staging"

    @property
    def db_path(self) -> Path:
        return self.workbench_dir / "cache.db"

    @property
    def config_path(self) -> Path:
        return self.workbench_dir / "config.json"

    @property
    def summary_path(self) -> Path:
        return self.workbench_dir / "PAPER_SUMMARY.md"

    @property
    def pdf_path(self) -> Path:
        stem = Path(self.main_tex).stem
        return self.build_dir / f"{stem}.pdf"

    @property
    def synctex_path(self) -> Path:
        stem = Path(self.main_tex).stem
        gz = self.build_dir / f"{stem}.synctex.gz"
        if gz.exists():
            return gz
        plain = self.build_dir / f"{stem}.synctex"
        return plain if plain.exists() else gz

    def ensure_dirs(self) -> None:
        self.workbench_dir.mkdir(parents=True, exist_ok=True)
        self.build_dir.mkdir(parents=True, exist_ok=True)
        self.staging_root.mkdir(parents=True, exist_ok=True)
        if self.binaries.agy_app_data_dir and self.binaries.agy_app_data_dir.strip():
            Path(self.binaries.agy_app_data_dir).mkdir(parents=True, exist_ok=True)

    def save(self) -> None:
        """Persist non-privileged project metadata only.

        Security boundary: NEVER persist executable binary overrides into project-local
        .paper-workbench/config.json, and never rely on config.json to auto-trust shell_escape.
        """
        self.ensure_dirs()
        payload = {
            "main_tex": self.main_tex,
            "compiler": self.compiler,
            "page_limit": self.page_limit,
            "translation": {
                "provider": self.translation.provider,
                "base_url": self.translation.base_url,
                "model": self.translation.model,
                "api_key_env": self.translation.api_key_env,
                "concurrency": self.translation.concurrency,
                "timeout_seconds": self.translation.timeout_seconds,
            },
        }
        self.config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, root_dir: Path, main_tex_hint: Optional[str] = None, *, restoring: bool = False) -> "ProjectConfig":
        root_dir = root_dir.resolve()
        cfg = cls(root_dir=root_dir)
        configured_main = False
        if cfg.config_path.exists():
            try:
                raw = json.loads(cfg.config_path.read_text(encoding="utf-8"))
                configured_main = bool(raw.get("main_tex"))
                cfg.main_tex = raw.get("main_tex", cfg.main_tex)
                cfg.compiler = raw.get("compiler", cfg.compiler)
                # Security: NEVER trust shell_escape=True or binaries from untrusted project config.json!
                # Effective shell_escape is granted exclusively by local ~/.paper-workbench/projects.json.
                cfg.shell_escape = False
                pl = raw.get("page_limit")
                cfg.page_limit = int(pl) if pl is not None and str(pl).strip() != "" else None
                t = raw.get("translation", {})
                cfg.translation = TranslationSettings(
                    provider=t.get("provider", cfg.translation.provider),
                    base_url=t.get("base_url", cfg.translation.base_url),
                    model=t.get("model", cfg.translation.model),
                    api_key_env=t.get("api_key_env", cfg.translation.api_key_env),
                    concurrency=int(t.get("concurrency", cfg.translation.concurrency)),
                    timeout_seconds=float(t.get("timeout_seconds", cfg.translation.timeout_seconds)),
                )
            except Exception:
                if restoring:
                    raise
        # Optional local machine environment overrides for portable binary discovery
        env_map: Dict[str, str] = {
            "PAPER_WORKBENCH_LATEXMK": "latexmk",
            "PAPER_WORKBENCH_SYNCTEX": "synctex",
            "PAPER_WORKBENCH_CODEX": "codex",
            "PAPER_WORKBENCH_AGY": "agy",
            "PAPER_WORKBENCH_AGY_DATA_DIR": "agy_app_data_dir",
        }
        for env_key, attr in env_map.items():
            val = os.environ.get(env_key)
            if val:
                setattr(cfg.binaries, attr, val)

        if main_tex_hint:
            cfg.main_tex = main_tex_hint
        if not (root_dir / cfg.main_tex).exists() and not (restoring and configured_main):
            cfg.main_tex = detect_main_tex(root_dir)
        if restoring and not (root_dir / cfg.main_tex).is_file():
            raise FileNotFoundError("Missing LaTeX entry point")
        cfg.ensure_dirs()
        return cfg


def detect_main_tex(root_dir: Path) -> str:
    """Find the primary .tex file containing \\documentclass."""
    if (root_dir / "main.tex").exists():
        return "main.tex"
    candidates = sorted(root_dir.glob("*.tex"))
    for p in candidates:
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:4000]
            if "\\documentclass" in head:
                return p.name
        except OSError:
            continue
    if candidates:
        return candidates[0].name
    for p in sorted(root_dir.rglob("*.tex")):
        if WORKBENCH_DIR_NAME in p.parts:
            continue
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:4000]
            if "\\documentclass" in head:
                return p.relative_to(root_dir).as_posix()
        except OSError:
            continue
    return "main.tex"
