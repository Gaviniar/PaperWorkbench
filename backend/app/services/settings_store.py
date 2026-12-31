"""Global user settings (~/.paper-workbench/settings.json) and workspace projects registry (projects.json)."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, Field
from app.services.secrets_store import protect, reveal

_SECRET_FIELDS = (("translation", "api_key"), ("providers", "custom_api_key"))


def get_workbench_home() -> Path:
    """Resolve global Paper Workbench home directory (overridable via PAPER_WORKBENCH_HOME)."""
    override = os.environ.get("PAPER_WORKBENCH_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".paper-workbench").resolve()


def get_global_settings_path() -> Path:
    return get_workbench_home() / "settings.json"


def get_projects_registry_path() -> Path:
    return get_workbench_home() / "projects.json"


def get_runtime_info_path() -> Path:
    return get_workbench_home() / "runtime.json"


def write_runtime_info(
    backend_url: str,
    *,
    pid: Optional[int] = None,
    packaged: Optional[bool] = None,
    backend_exe: str = "",
) -> Path:
    """Atomically publish active backend URL & PID to runtime.json for zero-config MCP discovery."""
    path = get_runtime_info_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "backend_url": (backend_url or "").strip().rstrip("/"),
        "pid": int(pid if pid is not None else os.getpid()),
        "packaged": bool(packaged) if packaged is not None else (os.environ.get("PW_PACKAGED") == "1"),
        "backend_exe": (backend_exe or os.environ.get("PW_BACKEND_EXE") or "").strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        tmp_name = f.name
    try:
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return path


def read_runtime_info() -> Dict[str, Any]:
    """Read active backend runtime metadata from runtime.json (empty dict if missing/invalid)."""
    path = get_runtime_info_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


GLOBAL_DIR = get_workbench_home()
GLOBAL_SETTINGS_PATH = GLOBAL_DIR / "settings.json"
PROJECTS_REGISTRY_PATH = GLOBAL_DIR / "projects.json"
DEFAULT_AGY_APP_DATA_DIR = (GLOBAL_DIR / "agy-data").resolve()

MASK_SENTINEL = "__PW_KEY_MASKED__"


def normalize_origin(raw_url: str) -> Optional[Tuple[str, str, int]]:
    """Return normalized (scheme, hostname, effective_port) tuple for strict API key isolation."""
    s = (raw_url or "").strip()
    if not s:
        return None
    parsed = urlparse(s)
    scheme = (parsed.scheme or "").strip().lower()
    host = (parsed.hostname or "").strip().lower()
    if not scheme or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
        else:
            port = 0
    return (scheme, host, int(port))


def format_origin(raw_url: str) -> str:
    """Serialize normalized (scheme, host, port) origin string, or '' if invalid/empty."""
    origin = normalize_origin(raw_url)
    if origin is None:
        return ""
    return f"{origin[0]}://{origin[1]}:{origin[2]}"


class QuickMarkTag(BaseModel):
    id: str
    label: str
    text: str


class SlashCommandTemplate(BaseModel):
    id: str
    command: str
    label: str
    description: str = ""
    prompt: str
    mode: Literal["edit", "ask"] = "edit"


def default_quick_mark_tags() -> List[QuickMarkTag]:
    return [
        QuickMarkTag(id="shorten", label="精简", text="精简表述，压短篇幅并保留核心技术含义"),
        QuickMarkTag(id="polish", label="润色", text="润色英文学术表达，使句式更地道自然"),
        QuickMarkTag(id="check-math", label="核查公式", text="核查数学公式推导、符号定义及上下文一致性"),
        QuickMarkTag(id="objective", label="客观陈述", text="改为平实客观的学术陈述，避免主观或夸大措辞"),
    ]


def default_slash_commands() -> List[SlashCommandTemplate]:
    """Converged 3 core objective commands (users can freely add custom commands in Settings)."""
    return [
        SlashCommandTemplate(
            id="check",
            command="/check",
            label="论文全面核查",
            description="零 Token 静态扫描 + Agent 只读一致性核查，输出结构化问题卡片可一键转为 Mark",
            prompt="/check ",
            mode="ask",
        ),
        SlashCommandTemplate(
            id="fix",
            command="/fix",
            label="修复编译与排版",
            description="专修当前编译报错、未定义引用/断链或 Overfull \\hbox 排版出界",
            prompt="请根据最新编译诊断与静态检查结果，专修当前 LaTeX 编译报错、未定义 \\cite/\\ref 断链或 Overfull \\hbox 排版出界问题，不改变原技术口径与公式含义。",
            mode="edit",
        ),
        SlashCommandTemplate(
            id="concise",
            command="/concise",
            label="精简压行",
            description="不改变技术口径、实验数据与术语的前提下消除冗余词句压行",
            prompt="请在严格保留全部技术口径、数学公式、实验数值、\\label 与专业术语的前提下，消除冗余表达与重复修饰以压缩篇幅、控制页数。",
            mode="edit",
        ),
    ]


def default_shortcuts() -> Dict[str, str]:
    return {
        "open_settings": "Ctrl+,",
        "command_palette": "Ctrl+K",
        "toggle_sidebar": "Ctrl+Shift+E",
        "compile": "Ctrl+B",
        "add_mark": "Ctrl+M",
        "send_agent": "Ctrl+Enter",
        "accept_diff": "Ctrl+Shift+Enter",
        "reject_diff": "Ctrl+Shift+Backspace",
        "toggle_mcp": "Ctrl+\\",
    }


class GeneralSettings(BaseModel):
    ui_language: Literal["zh", "en"] = "zh"
    agent_reply_language: Literal["zh", "en", "auto"] = "zh"
    translation_target_language: Literal["zh", "en", "ja"] = "zh"
    restore_last_project: bool = True
    auto_translate_on_accept: bool = True


class AppearanceSettings(BaseModel):
    theme: Literal["light", "dark", "system"] = "system"
    translation_font: Literal["sans", "serif"] = "sans"
    translation_font_size: int = 17
    translation_line_height: float = 1.85
    diff_font_size: int = 13
    pdf_dark_filter: bool = True
    pdf_color_mode: Literal["auto", "sepia", "original"] = "auto"
    ui_zoom: int = 100


class ProviderSettings(BaseModel):
    codex_bin: str = "codex"
    agy_bin: str = "agy"
    # Empty by default => use standard `agy` CLI config dir so login/models/usage/acp share identical credentials
    agy_app_data_dir: str = ""
    custom_api_base_url: str = "https://api.deepseek.com"
    custom_api_key: str = ""
    custom_api_model: str = "deepseek-chat"


class GlobalTranslationSettings(BaseModel):
    provider: Literal["deepseek", "deepl", "ollama", "custom"] = "deepseek"
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    api_key_env: str = "DEEPSEEK_API_KEY"
    api_key_env_bound_origin: str = "https://api.deepseek.com:443"
    model: str = "deepseek-chat"
    concurrency: int = 3
    timeout_seconds: float = 45.0
    auto_cloud_translation: bool = True
    auto_viewport_lazy_translate: bool = False


class LatexToolchainSettings(BaseModel):
    latexmk_bin: str = "latexmk"
    synctex_bin: str = "synctex"
    sync_pdf_to_root: bool = True


class CommandsSettings(BaseModel):
    global_rules: str = ""
    quick_mark_tags: List[QuickMarkTag] = Field(default_factory=default_quick_mark_tags)
    slash_commands: List[SlashCommandTemplate] = Field(default_factory=default_slash_commands)


class NotificationsSettings(BaseModel):
    trigger_mode: Literal["unfocused", "always", "off"] = "unfocused"
    notify_permission: bool = True
    notify_agent_done: bool = True
    notify_mcp_diff: bool = True
    notify_errors: bool = True
    sound_enabled: bool = True
    sound_volume: float = 0.45
    sound_tone: Literal["chime", "soft", "bell"] = "chime"


class UpdateSettings(BaseModel):
    auto_check_on_startup: bool = True
    skipped_version: str = ""
    github_repo: str = "Gaviniar/PaperWorkbench"


class GlobalSettings(BaseModel):
    schema_version: int = 3
    general: GeneralSettings = Field(default_factory=GeneralSettings)
    appearance: AppearanceSettings = Field(default_factory=AppearanceSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    translation: GlobalTranslationSettings = Field(default_factory=GlobalTranslationSettings)
    latex: LatexToolchainSettings = Field(default_factory=LatexToolchainSettings)
    commands: CommandsSettings = Field(default_factory=CommandsSettings)
    notifications: NotificationsSettings = Field(default_factory=NotificationsSettings)
    updates: UpdateSettings = Field(default_factory=UpdateSettings)
    shortcuts: Dict[str, str] = Field(default_factory=default_shortcuts)


def mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:3]}***{s[-4:]}"


class SettingsStore:
    """Manages ~/.paper-workbench/settings.json with secret masking and atomic persistence."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path if path is not None else get_global_settings_path()
        self._unreadable = False
        self._needs_persist = False
        self._settings = self._load()
        if self._needs_persist:
            try:
                self.save()
            except Exception:
                pass
            self._needs_persist = False

    def _load(self) -> GlobalSettings:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                for section, key in _SECRET_FIELDS:
                    obj = raw.get(section, {})
                    if blob := obj.pop(key + "_dpapi", ""):
                        obj[key] = reveal(blob)
                    elif obj.get(key) and os.name == "nt":
                        self._needs_persist = True
                loaded = GlobalSettings.model_validate(raw)
                # Ensure all default shortcut keys exist
                merged_sc = default_shortcuts()
                merged_sc.update(loaded.shortcuts or {})
                loaded.shortcuts = merged_sc
                # Auto-migrate untouched legacy 5-command defaults to converged 3 objective commands
                legacy_ids = {"polish", "shorten", "check-math", "caption", "fix-build"}
                cur_ids = {c.id for c in loaded.commands.slash_commands}
                if cur_ids == legacy_ids:
                    loaded.commands.slash_commands = default_slash_commands()
                    self._needs_persist = True
                # One-time schema migration (< v2): desktop 17px reading size & synced Zotero dark PDF
                prev_ver = int(raw.get("schema_version", 1)) if isinstance(raw, dict) else 1
                if prev_ver < 2:
                    raw_app = raw.get("appearance") if isinstance(raw, dict) else {}
                    if isinstance(raw_app, dict) and "pdf_color_mode" not in raw_app:
                        loaded.appearance.pdf_dark_filter = True
                        loaded.appearance.pdf_color_mode = "auto"
                    if loaded.appearance.translation_font_size <= 16:
                        loaded.appearance.translation_font_size = 17
                    self._needs_persist = True
                # One-time schema migration (< v3): reset legacy isolated agy-data path to standard `agy` CLI config dir
                if prev_ver < 3:
                    cur_agy_dir = (loaded.providers.agy_app_data_dir or "").strip()
                    if cur_agy_dir and Path(cur_agy_dir).resolve() == DEFAULT_AGY_APP_DATA_DIR:
                        loaded.providers.agy_app_data_dir = ""
                    loaded.schema_version = 3
                    self._needs_persist = True
                # Migrate missing bindings only. Explicit detachments must survive reload.
                tr = loaded.translation
                if "api_key_env_bound_origin" not in tr.model_fields_set:
                    tr.api_key_env_bound_origin = format_origin(tr.base_url) if tr.api_key_env.strip() else ""
                    self._needs_persist = True
                return loaded
            except Exception:
                self._unreadable = True
                self._needs_persist = False
        return GlobalSettings()

    @property
    def settings(self) -> GlobalSettings:
        return self._settings

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._unreadable:
            raise OSError("原设置或凭据无法读取，已阻止覆盖。请先备份 settings.json 并检查用户账户。")
        data = self._settings.model_dump()
        for section, key in _SECRET_FIELDS:
            value = data[section].pop(key, "")
            if value and os.name == "nt":
                blob = protect(value)
                if reveal(blob) != value:
                    raise OSError("凭据加密验证失败。")
                data[section][key + "_dpapi"] = blob
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        try:
            os.replace(f.name, self.path)
        finally:
            Path(f.name).unlink(missing_ok=True)

    def to_public_dict(self) -> Dict[str, Any]:
        """Serialize settings for frontend with API keys masked and accurate origin-bound env-fallback metadata."""
        d = self._settings.model_dump()
        trans_key = self._settings.translation.api_key
        resolved_trans_env = (not trans_key.strip()) and bool(self.resolve_translation_api_key())
        d["translation"]["api_key_masked"] = mask_secret(trans_key)
        d["translation"]["has_stored_api_key"] = bool(trans_key.strip())
        d["translation"]["has_env_api_key"] = resolved_trans_env
        d["translation"]["api_key"] = MASK_SENTINEL if trans_key.strip() else ""

        prov_key = self._settings.providers.custom_api_key
        same_origin_key = self._can_share_translation_key_with_custom()
        d["providers"]["custom_api_key_masked"] = mask_secret(prov_key)
        d["providers"]["has_stored_api_key"] = bool(prov_key.strip())
        d["providers"]["has_env_api_key"] = bool(same_origin_key and resolved_trans_env)
        d["providers"]["custom_api_key"] = MASK_SENTINEL if prov_key.strip() else ""
        return d

    def update(self, patch: Dict[str, Any]) -> GlobalSettings:
        """Apply partial/full update while preserving stored secrets when masked sentinel is sent."""
        cur = self._settings.model_dump()

        # Preserve secrets ONLY if sentinel received AND endpoint origin did not change
        if "translation" in patch and isinstance(patch["translation"], dict):
            tp = dict(patch["translation"])
            old_trans_url = str(cur["translation"].get("base_url") or "")
            new_trans_url = str(tp.get("base_url", old_trans_url) or "")
            tp.pop("api_key_env_bound_origin", None)
            old_origin_str = format_origin(old_trans_url)
            new_origin_str = format_origin(new_trans_url)
            trans_origin_changed = (
                "base_url" in tp
                and normalize_origin(new_trans_url) != normalize_origin(old_trans_url)
            )
            explicit_new_key = (
                "api_key" in tp
                and tp.get("api_key") != MASK_SENTINEL
                and bool(str(tp.get("api_key") or "").strip())
            )
            if tp.pop("clear_api_key", False):
                tp["api_key"] = ""
            elif tp.get("api_key") == MASK_SENTINEL:
                tp["api_key"] = "" if trans_origin_changed else cur["translation"]["api_key"]
            elif trans_origin_changed and not explicit_new_key:
                # Auto-clear stale key when base_url origin changes without explicit new api_key
                tp["api_key"] = ""

            old_env = str(cur["translation"].get("api_key_env") or "").strip()
            new_env_in_patch = "api_key_env" in tp
            submitted_env = str(tp.get("api_key_env", old_env) or "").strip()
            rebind_requested = bool(tp.pop("rebind_api_key_env", False))

            if trans_origin_changed:
                # Full-form submissions repeat the unchanged old `api_key_env` string!
                # Only bind the env var to the new origin if the user explicitly changed it to a NEW env var name
                # or explicitly requested rebinding.
                user_explicitly_changed_env = (
                    new_env_in_patch
                    and bool(submitted_env)
                    and (submitted_env != old_env or rebind_requested)
                )
                if user_explicitly_changed_env:
                    tp["api_key_env_bound_origin"] = new_origin_str
                else:
                    # Detach custom env var on origin change so old service's env secret can NEVER leak to new origin
                    if old_env and old_env != "DEEPSEEK_API_KEY":
                        tp["api_key_env"] = ""
                        tp["api_key_env_bound_origin"] = ""
                    else:
                        # Keep bound_origin pinned to old origin (DEEPSEEK_API_KEY also checked by official origin rule)
                        tp["api_key_env_bound_origin"] = cur["translation"].get("api_key_env_bound_origin") or old_origin_str
            elif new_env_in_patch and submitted_env != old_env:
                tp["api_key_env_bound_origin"] = new_origin_str if submitted_env else ""
            elif rebind_requested and submitted_env:
                tp["api_key_env_bound_origin"] = new_origin_str

            for extra in ("api_key_masked", "has_stored_api_key", "has_env_api_key"):
                tp.pop(extra, None)
            cur["translation"].update(tp)
            if cur["translation"]["provider"] == "deepl":
                from app.services.deepl import endpoint
                endpoint(cur["translation"]["base_url"])
                cur["translation"]["model"] = "DeepL"
                if submitted_env.upper() == "DEEPL_AUTH_KEY":
                    cur["translation"]["api_key_env"] = "DEEPL_AUTH_KEY"
                    cur["translation"]["api_key_env_bound_origin"] = new_origin_str

        if "providers" in patch and isinstance(patch["providers"], dict):
            pp = dict(patch["providers"])
            old_custom_url = str(cur["providers"].get("custom_api_base_url") or "")
            new_custom_url = str(pp.get("custom_api_base_url", old_custom_url) or "")
            custom_origin_changed = (
                "custom_api_base_url" in pp
                and normalize_origin(new_custom_url) != normalize_origin(old_custom_url)
            )
            explicit_new_custom_key = (
                "custom_api_key" in pp
                and pp.get("custom_api_key") != MASK_SENTINEL
                and bool(str(pp.get("custom_api_key") or "").strip())
            )
            if pp.pop("clear_custom_api_key", False):
                pp["custom_api_key"] = ""
            elif pp.get("custom_api_key") == MASK_SENTINEL:
                pp["custom_api_key"] = "" if custom_origin_changed else cur["providers"]["custom_api_key"]
            elif custom_origin_changed and not explicit_new_custom_key:
                # Auto-clear stale key when custom_api_base_url origin changes without explicit new key
                pp["custom_api_key"] = ""
            for extra in ("custom_api_key_masked", "has_stored_api_key", "has_env_api_key"):
                pp.pop(extra, None)
            cur["providers"].update(pp)

        for section in ("general", "appearance", "latex", "commands", "notifications", "updates"):
            if section in patch and isinstance(patch[section], dict):
                cur[section].update(patch[section])

        if "shortcuts" in patch and isinstance(patch["shortcuts"], dict):
            merged = default_shortcuts()
            merged.update(cur.get("shortcuts", {}))
            merged.update(patch["shortcuts"])
            cur["shortcuts"] = merged

        previous = self._settings
        self._settings = GlobalSettings.model_validate(cur)
        try:
            self.save()
        except Exception:
            self._settings = previous
            raise
        return self._settings

    def resolve_translation_api_key(self) -> Optional[str]:
        t = self._settings.translation
        if t.provider == "ollama":
            return "ollama"
        if t.api_key.strip():
            return t.api_key.strip()
        env_name = (t.api_key_env or "").strip()
        if not env_name:
            return None
        base = (t.base_url or "").strip()
        cur_origin = normalize_origin(base) if base else ("https", "api.deepseek.com", 443)
        cur_origin_str = f"{cur_origin[0]}://{cur_origin[1]}:{cur_origin[2]}" if cur_origin else ""
        # Strict Origin binding for default DEEPSEEK_API_KEY env fallback:
        # NEVER leak DEEPSEEK_API_KEY to a non-DeepSeek provider or third-party base_url!
        if env_name.upper() == "DEEPL_AUTH_KEY":
            if t.provider != "deepl" or cur_origin not in (
                ("https", "api-free.deepl.com", 443), ("https", "api.deepl.com", 443)
            ):
                return None
        elif env_name.upper() == "DEEPSEEK_API_KEY":
            if t.provider != "deepseek" or cur_origin != ("https", "api.deepseek.com", 443):
                return None
        else:
            # For custom api_key_env, enforce bound origin so full-form base_url edits never leak old env secrets
            bound = (t.api_key_env_bound_origin or "").strip()
            if not bound or bound != cur_origin_str:
                return None
        return os.environ.get(env_name)

    def _can_share_translation_key_with_custom(self) -> bool:
        """Allow reusing the translation API key ONLY when custom URL is empty or matches exact (scheme, host, port)."""
        if self._settings.translation.provider == "deepl":
            return False
        custom_url = (self._settings.providers.custom_api_base_url or "").strip()
        if not custom_url:
            return True
        trans_url = (self._settings.translation.base_url or "").strip()
        if not trans_url:
            if self._settings.translation.provider == "deepseek":
                trans_url = "https://api.deepseek.com"
            elif self._settings.translation.provider == "ollama":
                trans_url = "http://localhost:11434/v1"
        custom_origin = normalize_origin(custom_url)
        trans_origin = normalize_origin(trans_url)
        return bool(custom_origin is not None and trans_origin is not None and custom_origin == trans_origin)

    def resolve_custom_provider_api_key(self) -> Optional[str]:
        p = self._settings.providers
        if p.custom_api_key.strip():
            return p.custom_api_key.strip()
        if self._can_share_translation_key_with_custom():
            return self.resolve_translation_api_key()
        return None


# --- Persistent Workspace Projects Registry (~/.paper-workbench/projects.json) ---

class ProjectEntry(BaseModel):
    path: str
    alias: str = ""
    pinned: bool = False
    last_opened: str = ""
    trusted_shell_escape: bool = False
    trusted_workspace: bool = False


class ProjectsRegistry:
    """Persists known LaTeX paper workspaces with alias, pinning, last_opened, and live mark counts."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path if path is not None else get_projects_registry_path()
        self.last_active: str = ""
        self.entries: List[ProjectEntry] = []
        self._load()
        self.prune_stale_temp_entries()

    @staticmethod
    def _is_stale_pytest_temp_path(raw_path: str) -> bool:
        low = (raw_path or "").replace("\\", "/").lower()
        if not re.search(r"/(?:temp|tmp)/(?:pytest-of-[^/]+/pytest-\d+|pw-browser-[^/]+)(?:/|$)", low):
            return False
        p = Path(raw_path)
        return not (p.exists() and p.is_dir())

    def _most_recent(self) -> str:
        opened = [e for e in self.entries if e.last_opened]
        return max(opened, key=lambda e: e.last_opened).path if opened else ""

    def prune_stale_temp_entries(self) -> int:
        """Remove dead temporary pytest/smoke paths that no longer exist on disk without touching real workspaces."""
        before = len(self.entries)
        kept = [e for e in self.entries if not self._is_stale_pytest_temp_path(e.path)]
        removed = before - len(kept)
        if removed > 0:
            self.entries = kept
            if self.last_active and self._is_stale_pytest_temp_path(self.last_active):
                self.last_active = self._most_recent()
            try:
                self._save()
            except Exception:
                pass
        return removed

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            self.entries = [ProjectEntry.model_validate(e) for e in raw.get("projects", [])]
            self.last_active = str(raw.get("last_active") or self._most_recent())
        except Exception:
            self.entries = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {
            "last_active": self.last_active,
            "projects": [e.model_dump() for e in self.entries],
        }
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _norm(p: str) -> str:
        s = str(Path(p).resolve())
        return s.lower() if os.name == "nt" else s

    @staticmethod
    def _count_open_marks(project_dir: Path) -> int:
        db_file = project_dir / ".paper-workbench" / "cache.db"
        if not db_file.exists():
            return 0
        try:
            conn = sqlite3.connect(str(db_file), timeout=1.5)
            try:
                row = conn.execute("SELECT COUNT(*) FROM marks WHERE status = 'open'").fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception:
            return 0

    def touch(self, dir_path: Path, alias: str = "", *, opened: bool = True) -> ProjectEntry:
        resolved = str(dir_path.resolve())
        norm_key = self._norm(resolved)
        now = datetime.now(timezone.utc).isoformat()
        found: Optional[ProjectEntry] = None
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                entry.path = resolved
                if opened:
                    entry.last_opened = now
                if alias:
                    entry.alias = alias
                found = entry
                break
        if found is None:
            found = ProjectEntry(
                path=resolved,
                alias=alias or dir_path.resolve().name,
                pinned=False,
                last_opened=now if opened else "",
            )
            self.entries.insert(0, found)
        if opened:
            self.last_active = resolved
        self._save()
        return found

    def update_entry(
        self,
        dir_path: str,
        *,
        alias: Optional[str] = None,
        pinned: Optional[bool] = None,
        trusted_shell_escape: Optional[bool] = None,
    ) -> Optional[ProjectEntry]:
        norm_key = self._norm(dir_path)
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                if alias is not None:
                    entry.alias = alias.strip() or Path(entry.path).name
                if pinned is not None:
                    entry.pinned = pinned
                if trusted_shell_escape is not None:
                    entry.trusted_shell_escape = bool(trusted_shell_escape)
                self._save()
                return entry
        return None

    def is_shell_escape_trusted(self, dir_path: Path) -> bool:
        """Return True ONLY if this local machine's projects.json explicitly trusts -shell-escape for dir_path."""
        norm_key = self._norm(str(dir_path))
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                return bool(entry.trusted_shell_escape)
        return False

    def set_shell_escape_trusted(self, dir_path: Path, trusted: bool) -> None:
        resolved = str(dir_path.resolve())
        norm_key = self._norm(resolved)
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                entry.trusted_shell_escape = bool(trusted)
                self._save()
                return
        entry = self.touch(dir_path, opened=False)
        entry.trusted_shell_escape = bool(trusted)
        self._save()

    def is_workspace_trusted(self, dir_path: Path) -> bool:
        """Return True ONLY if user explicitly trusted this workspace for automatic LaTeX compilation."""
        norm_key = self._norm(str(dir_path))
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                return bool(entry.trusted_workspace)
        return False

    def set_workspace_trusted(self, dir_path: Path, trusted: bool) -> None:
        resolved = str(dir_path.resolve())
        norm_key = self._norm(resolved)
        for entry in self.entries:
            if self._norm(entry.path) == norm_key:
                entry.trusted_workspace = bool(trusted)
                self._save()
                return
        entry = self.touch(dir_path, opened=False)
        entry.trusted_workspace = bool(trusted)
        self._save()

    def remove(self, dir_path: str) -> bool:
        norm_key = self._norm(dir_path)
        before = len(self.entries)
        self.entries = [e for e in self.entries if self._norm(e.path) != norm_key]
        if self._norm(self.last_active) == norm_key if self.last_active else False:
            self.last_active = self._most_recent()
        changed = len(self.entries) != before
        if changed:
            self._save()
        return changed

    def list_enriched(self) -> List[Dict[str, Any]]:
        sorted_entries = sorted(
            self.entries,
            key=lambda e: (not e.pinned, e.last_opened or ""),
            reverse=False,
        )
        # Keep pinned first, then newest last_opened descending inside each group
        pinned = sorted([e for e in self.entries if e.pinned], key=lambda e: e.last_opened or "", reverse=True)
        unpinned = sorted([e for e in self.entries if not e.pinned], key=lambda e: e.last_opened or "", reverse=True)
        ordered = pinned + unpinned

        out: List[Dict[str, Any]] = []
        for e in ordered:
            p = Path(e.path)
            exists = p.exists() and p.is_dir()
            out.append(
                {
                    "path": e.path,
                    "name": p.name or e.path,
                    "alias": e.alias or p.name or e.path,
                    "pinned": e.pinned,
                    "last_opened": e.last_opened,
                    "exists": exists,
                    "open_marks_count": self._count_open_marks(p) if exists else 0,
                    "trusted_workspace": bool(e.trusted_workspace),
                    "is_active": bool(self.last_active) and self._norm(self.last_active) == self._norm(e.path),
                }
            )
        return out
