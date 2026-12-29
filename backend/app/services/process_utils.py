"""Cross-platform subprocess helpers with Windows .cmd/.ps1 and CP936/UTF-8 compatibility."""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

_NPM_JS_RE = re.compile(r'"%dp0%\\([^"]+\.(?:js|cjs|mjs))"', re.IGNORECASE)


def decode_process_output(data: bytes) -> str:
    """Decode subprocess bytes preferring UTF-8 with graceful fallback to Windows CP936/GBK."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


def _prefer_windows_binary(resolved: str) -> str:
    """If PATH resolution hits a .ps1 shim, prefer a sibling .exe or .cmd shim."""
    p = Path(resolved)
    if p.suffix.lower() == ".ps1":
        for ext in (".exe", ".cmd", ".bat"):
            sibling = p.with_suffix(ext)
            if sibling.exists():
                return str(sibling)
    return resolved


def _unpack_npm_cmd_shim(cmd_path: Path) -> Optional[List[str]]:
    """Unpack standard npm .cmd shim to invoke node.exe directly for clean stdio and termination."""
    try:
        text = cmd_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    m = _NPM_JS_RE.search(text)
    if not m:
        return None
    rel_js = m.group(1).replace("\\", os.sep)
    js_path = (cmd_path.parent / rel_js).resolve()
    if not js_path.exists():
        return None
    local_node = cmd_path.parent / "node.exe"
    node_bin = str(local_node) if local_node.exists() else shutil.which("node")
    if not node_bin:
        return None
    return [node_bin, str(js_path)]


def resolve_command(binary: str, args: Sequence[str] = ()) -> List[str]:
    """Resolve an executable and build an argv list safe for create_subprocess_exec on Windows."""
    if os.path.isabs(binary) and Path(binary).exists():
        resolved = binary
    else:
        found = shutil.which(binary)
        if not found:
            raise FileNotFoundError(f"Executable not found on PATH: {binary}")
        resolved = found

    if sys.platform == "win32":
        resolved = _prefer_windows_binary(resolved)
        ext = Path(resolved).suffix.lower()
        if ext in (".cmd", ".bat"):
            unpacked = _unpack_npm_cmd_shim(Path(resolved))
            if unpacked:
                return [*unpacked, *args]
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            return [comspec, "/d", "/s", "/c", resolved, *args]
        if ext == ".ps1":
            shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
            return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", resolved, *args]

    return [resolved, *args]


def build_clean_env(
    extra: Optional[Dict[str, str]] = None,
    strip_keys: Sequence[str] = (),
) -> Dict[str, str]:
    """Clone current environment with UTF-8 defaults, optional overrides, and stripped keys."""
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    strip_lower = {k.lower() for k in strip_keys}
    for k in list(env.keys()):
        if k.lower() in strip_lower:
            env.pop(k, None)
    if extra:
        env.update(extra)
    return env
