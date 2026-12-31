"""Cross-platform subprocess helpers with Windows .cmd/.ps1, CP936/UTF-8, and unlimited NDJSON streaming."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional, Sequence
from urllib.parse import unquote

_NPM_JS_RE = re.compile(r'"%dp0%\\([^"]+\.(?:js|cjs|mjs))"', re.IGNORECASE)
_LEADING_SLASH_WIN_DRIVE_RE = re.compile(r"^/+([A-Za-z]:(?:[\\/]|$))")
_FILE_URI_PREFIX_RE = re.compile(r"^file://", re.IGNORECASE)

_DEFAULT_NDJSON_CHUNK_SIZE = 65536
DEFAULT_MAX_NDJSON_LINE_BYTES = 64 * 1024 * 1024  # 64 MiB

_SKILL_ALLOWED_ROOT_NAMES = (".gemini", ".agents", ".codex")
_SKILL_SECRET_NAME_TOKENS = (
    "auth",
    "token",
    "secret",
    "credential",
    "cookie",
    "oauth",
    "password",
    "passwd",
    "private",
)
_SKILL_SECRET_SUFFIXES = (
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".env",
    ".ldb",
    ".log",
)
_SKILL_ALLOWED_TEXT_SUFFIXES = (".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".tex")


async def iter_stream_lines(
    stream: asyncio.StreamReader,
    chunk_size: int = _DEFAULT_NDJSON_CHUNK_SIZE,
    max_line_bytes: int = DEFAULT_MAX_NDJSON_LINE_BYTES,
) -> AsyncIterator[bytes]:
    """Read newline-delimited byte frames of arbitrary length without hitting asyncio StreamReader's 64 KiB readline limit.

    Uses chunked ``stream.read(chunk_size)`` into a reusable ``bytearray`` buffer and enforces
    ``max_line_bytes`` so malformed unbounded streams fail fast instead of exhausting memory.
    """
    buf = bytearray()
    chunk_sz = max(1024, int(chunk_size))
    limit = max(1024, int(max_line_bytes))

    while True:
        chunk = await stream.read(chunk_sz)
        if not chunk:
            if buf:
                if len(buf) > limit:
                    raise ValueError(f"NDJSON line exceeds maximum allowed size ({limit} bytes)")
                yield bytes(buf)
                buf.clear()
            return

        buf.extend(chunk)
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl == -1:
                break
            line_len = nl - start + 1
            if line_len > limit:
                raise ValueError(f"NDJSON line exceeds maximum allowed size ({limit} bytes)")
            yield bytes(buf[start : nl + 1])
            start = nl + 1

        if start > 0:
            del buf[:start]
        if len(buf) > limit:
            raise ValueError(f"NDJSON line exceeds maximum allowed size ({limit} bytes)")


def normalize_agent_path(raw_path: str) -> str:
    """Normalize agent-emitted paths across URI schemes and Windows leading-slash drive paths.

    Handles ``file:///F:/path``, ``file://localhost/F:/path``, ``file://F:/path``, percent-encoded
    URI characters, and bare leading slashes such as ``/C:/Users/...`` or ``/F:/paper/main.tex``
    while keeping real POSIX absolute paths like ``/etc/passwd`` intact.
    """
    cleaned = (raw_path or "").strip().strip("\"'`")
    if not cleaned:
        return ""

    if _FILE_URI_PREFIX_RE.match(cleaned):
        rest = _FILE_URI_PREFIX_RE.sub("", cleaned, count=1)
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost") :]
        cleaned = unquote(rest)

    cleaned = _LEADING_SLASH_WIN_DRIVE_RE.sub(r"\1", cleaned)
    return cleaned


def is_allowed_skill_read_path(raw_path: str, home_dir: Optional[Path] = None) -> bool:
    """Return True strictly for read-only skill docs (SKILL.md / references/) under ~/.gemini, ~/.agents, or ~/.codex.

    Always rejects credential/auth/database files (e.g. auth.json, oauth_creds.json, *.db, .env).
    """
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False

    home = (home_dir or Path.home()).resolve()
    if cleaned.startswith("~"):
        tail = cleaned[1:].lstrip("\\/")
        candidate = (home / tail) if tail else home
    else:
        p = Path(cleaned)
        if not p.is_absolute():
            return False
        candidate = p

    try:
        resolved = candidate.resolve()
    except OSError:
        return False

    matched_root: Optional[Path] = None
    for name in _SKILL_ALLOWED_ROOT_NAMES:
        root = (home / name).resolve()
        if resolved != root and root in resolved.parents:
            matched_root = root
            break
    if matched_root is None:
        return False

    rel = resolved.relative_to(matched_root)
    rel_parts_lower = [part.lower() for part in rel.parts]
    fname_lower = resolved.name.lower()
    suffix_lower = resolved.suffix.lower()

    # Hard deny any credential, token, auth, secret, or database artifact
    if (
        fname_lower.startswith(".env")
        or suffix_lower in _SKILL_SECRET_SUFFIXES
        or any(tok in fname_lower for tok in _SKILL_SECRET_NAME_TOKENS)
    ):
        return False

    if fname_lower == "skill.md":
        return True
    parent_parts = rel_parts_lower[:-1]
    if "references" in parent_parts:
        return True
    if "skills" in parent_parts and suffix_lower in _SKILL_ALLOWED_TEXT_SUFFIXES:
        return True
    try:
        if resolved.is_dir() and ("skills" in rel_parts_lower or "references" in rel_parts_lower):
            return True
    except OSError:
        pass
    return False


REFERENCE_PAPERS_DIR_NAME = "reference_papers"


def is_workbench_reference_path(raw_path: str, orig_root_dir: Optional[Path]) -> bool:
    """Return True when raw_path points inside `<orig_root_dir>/.paper-workbench/reference_papers`."""
    if orig_root_dir is None:
        return False
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False
    try:
        p = Path(cleaned)
        if not p.is_absolute():
            return False
        resolved = p.resolve()
        ref_dir = (orig_root_dir / ".paper-workbench" / REFERENCE_PAPERS_DIR_NAME).resolve()
    except OSError:
        return False
    return resolved == ref_dir or ref_dir in resolved.parents


def is_allowed_workbench_read_path(raw_path: str, orig_root_dir: Optional[Path]) -> bool:
    """Return True strictly for read-only visual attachments, thumbnails, and reference papers inside .paper-workbench."""
    if orig_root_dir is None:
        return False
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False
    try:
        p = Path(cleaned)
        if not p.is_absolute():
            return False
        resolved = p.resolve()
        wb = (orig_root_dir / ".paper-workbench").resolve()
    except OSError:
        return False
    for sub in ("attachments", "mark_thumbs", REFERENCE_PAPERS_DIR_NAME):
        allowed_dir = (wb / sub).resolve()
        if resolved == allowed_dir or allowed_dir in resolved.parents:
            return True
    return False


STALE_STAGING_PATH_REASON = (
    "该路径属于其他轮次的副本。请在本轮工作目录使用相对路径，例如 main.tex。"
)


def is_stale_staging_path(
    raw_path: str,
    cwd: Path,
    orig_root_dir: Optional[Path],
) -> bool:
    """Return True when raw_path points inside `<orig_root_dir>/.paper-workbench/staging/<other_turn>/...`
    rather than the active turn's `cwd`.
    """
    if orig_root_dir is None:
        return False
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False
    try:
        cwd_res = cwd.resolve()
        orig_res = orig_root_dir.resolve()
        staging_root = (orig_res / ".paper-workbench" / "staging").resolve()
        p = Path(cleaned)
        resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
    except OSError:
        return False

    if staging_root not in resolved.parents and resolved != staging_root:
        return False
    return not (staging_root in cwd_res.parents and (resolved == cwd_res or cwd_res in resolved.parents))


def is_path_touching_unisolated_orig_root(
    raw_path: str,
    cwd: Path,
    orig_root_dir: Optional[Path],
) -> bool:
    """Hard redline check: True when raw_path points inside orig_root_dir OUTSIDE isolated staging cwd
    (excluding historical staging directories handled separately by ``is_stale_staging_path``).

    Because staging directories live at ``orig_root_dir/.paper-workbench/staging/turn_xxx``,
    paths inside ``cwd`` (the active staging copy) are verified FIRST and return False.
    """
    if orig_root_dir is None:
        return False
    if is_stale_staging_path(raw_path, cwd, orig_root_dir):
        return False
    if is_workbench_reference_path(raw_path, orig_root_dir):
        return False
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False
    try:
        cwd_res = cwd.resolve()
        orig_res = orig_root_dir.resolve()
        if cwd_res == orig_res:
            return False
        p = Path(cleaned)
        resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
    except OSError:
        return False

    if resolved == cwd_res or cwd_res in resolved.parents:
        return False
    return resolved == orig_res or orig_res in resolved.parents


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
