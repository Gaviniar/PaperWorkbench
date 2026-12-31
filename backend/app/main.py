"""FastAPI application entrypoint, REST APIs, MCP bridge endpoints, and WebSocket hub."""
from __future__ import annotations

import asyncio
import time
import base64
import hashlib
import json
import os
import shutil
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from watchfiles import Change, awatch

from app.config import DEFAULT_DEMO_DIR, WORKBENCH_DIR_NAME, get_bundle_root, get_writable_demo_dir
from app.db import DatabaseClosedError
from app.services.permissions import access_file, has_full_access
from app.models.schemas import (
    ActiveSelectionState,
    AgentTurnRequest,
    AttachmentInfo,
    AttachmentUploadRequest,
    BinariesConfigUpdate,
    ChatSessionResetRequest,
    ChatSessionSaveRequest,
    CompileRequest,
    CompileResult,
    DocumentBlockView,
    FileSaveRequest,
    GlossaryTermUpsert,
    GlossaryUpdateResponse,
    MarkCreateRequest,
    MarkItem,
    MarkSelectAllRequest,
    MarkUpdateRequest,
    McpProposeEditRequest,
    McpProposeEditResponse,
    McpReadContextRequest,
    PermissionReplyRequest,
    ProjectInfoResponse,
    ProjectOpenRequest,
    ProjectSettingsUpdate,
    ProjectTrustRequest,
    ProviderInfo,
    ProviderQuota,
    SyncForwardRequest,
    SyncForwardResponse,
    SyncRegionRequest,
    SyncReverseRequest,
    SyncReverseResponse,
    TranslateViewportRequest,
    TurnAcceptRequest,
    TurnAcceptResponse,
    TurnCancelRequest,
    TurnDiffResponse,
    TurnSteerRequest,
    TurnVerifyCompileRequest,
    UndoLastTurnRequest,
)
from app.services.agents.acp_adapter import create_agy_adapter
from app.services.agents.base import ProviderRegistry
from app.services.agents.codex_adapter import CodexAppServerAdapter
from app.services.agents.openai_compat_adapter import OpenAICompatibleAdapter
from app.services.attachments import resolve_attachment_path, save_attachment
from app.services.bibtex_parser import parse_project_bib_entries
from app.services.marks import compose_batch_marks_checklist, enrich_marks_for_mcp, reanchor_open_marks
from app.services.orchestrator import AgentOrchestrator, TurnStateError
from app.services.paper_checker import run_static_paper_checks
from app.services.process_utils import build_clean_env, decode_process_output, resolve_command
from app.services.project import (
    ProjectManager,
    WorkspaceSession,
    WorkspaceSwitchedError,
    atomic_write_text,
    sha256_file,
)
from app.services.settings_store import (
    ProjectsRegistry,
    SettingsStore,
    get_runtime_info_path,
    read_runtime_info,
    write_runtime_info,
)
from app.services.staging import safe_discard_staging, validate_staging_dir
from app.services.synctex import forward_sync, reverse_sync, reverse_sync_region
from app.services.updater import (
    apply_github_update,
    check_for_updates,
    download_and_verify_installer,
    get_current_version,
    normalize_github_repo,
)


class ConnectionHub:
    """Broadcasts translation updates, external MCP diff popups, and agent events to browser tabs."""

    def __init__(self) -> None:
        self.connections: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.connections.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.connections.discard(ws)

    async def send(self, ws: WebSocket, event_type: str, payload: Dict[str, Any]) -> None:
        try:
            await ws.send_json({"type": event_type, "payload": payload})
        except Exception:
            self.disconnect(ws)

    async def broadcast(self, event_type: str, payload: Dict[str, Any]) -> None:
        session = project_manager.session
        if session and event_type not in {"settings_updated", "quota_updated", "usage_updated"}:
            payload = {"project_root": str(session.config.root_dir), "workspace_id": session.workspace_id, **payload}
        for ws in list(self.connections):
            await self.send(ws, event_type, payload)


settings_store = SettingsStore()
projects_registry = ProjectsRegistry()
project_manager = ProjectManager(settings_store=settings_store, projects_registry=projects_registry)
provider_registry = ProviderRegistry()
provider_registry.register(
    CodexAppServerAdapter(binary_getter=lambda: settings_store.settings.providers.codex_bin or "codex")
)
provider_registry.register(
    create_agy_adapter(
        binary_getter=lambda: settings_store.settings.providers.agy_bin or "agy",
        app_data_dir_getter=lambda: settings_store.settings.providers.agy_app_data_dir.strip(),
    )
)
provider_registry.register(OpenAICompatibleAdapter(settings_store=settings_store))
orchestrator = AgentOrchestrator(project_manager, provider_registry)
ws_hub = ConnectionHub()

_WATCHED_EXTS = {".tex", ".bib"}
_watcher_task: Optional[asyncio.Task[Any]] = None
_watcher_stop_event: Optional[asyncio.Event] = None
_active_project_tasks: Set[asyncio.Task[Any]] = set()
# Receipt IDs contain no message content. Keep recent admissions across socket reconnects.
_turn_receipts: Dict[tuple[str, str, str], str] = {}


async def _cancel_active_project_tasks() -> None:
    tasks = [t for t in list(_active_project_tasks) if not t.done()]
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _active_project_tasks.clear()


def _build_allowed_origins() -> Set[str]:
    origins = {
        "http://127.0.0.1:8765",
        "http://localhost:8765",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    }
    custom_port = os.environ.get("PW_PORT", "").strip()
    if custom_port.isdigit():
        origins.add(f"http://127.0.0.1:{custom_port}")
        origins.add(f"http://localhost:{custom_port}")
    return origins


ALLOWED_ORIGINS = _build_allowed_origins()


def _is_allowed_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True
    return origin.strip().rstrip("/").lower() in ALLOWED_ORIGINS


def _watch_filter(_change: Change, path_str: str) -> bool:
    p = Path(path_str)
    if WORKBENCH_DIR_NAME in p.parts or ".git" in p.parts:
        return False
    return p.suffix.lower() in _WATCHED_EXTS


async def _stop_file_watcher() -> None:
    global _watcher_task, _watcher_stop_event
    if _watcher_stop_event is not None:
        _watcher_stop_event.set()
    if _watcher_task is not None and not _watcher_task.done():
        _watcher_task.cancel()
        try:
            await _watcher_task
        except (asyncio.CancelledError, Exception):
            pass
    _watcher_task = None
    _watcher_stop_event = None


async def _run_file_watcher(session: WorkspaceSession, stop_event: asyncio.Event) -> None:
    root_dir = session.config.root_dir.resolve()
    try:
        async for changes in awatch(
            root_dir,
            debounce=400,
            stop_event=stop_event,
            watch_filter=_watch_filter,
        ):
            if stop_event.is_set() or not project_manager.is_session_current(session):
                break
            if project_manager.is_recent_internal_write(1.0):
                continue

            changed_rels: List[str] = []
            for _chg, raw_path in changes:
                try:
                    rel = Path(raw_path).resolve().relative_to(root_dir).as_posix()
                except ValueError:
                    continue
                if rel not in changed_rels:
                    changed_rels.append(rel)

            if not changed_rels:
                continue
            if not project_manager.is_session_current(session):
                break

            rev = project_manager.bump_revision()
            try:
                await project_manager.refresh_structure_async(session=session)
            except (WorkspaceSwitchedError, DatabaseClosedError):
                break
            if not project_manager.is_session_current(session):
                break
            try:
                await reanchor_open_marks(project_manager, session=session)
            except (WorkspaceSwitchedError, DatabaseClosedError):
                break
            except Exception:
                pass
            if not project_manager.is_session_current(session):
                break
            await ws_hub.broadcast(
                "project_files_changed",
                {
                    "files": changed_rels,
                    "doc_revision": rev,
                    "workspace_id": session.workspace_id,
                    "project_root": str(session.config.root_dir),
                },
            )
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


async def _restart_file_watcher(root_dir: Path, session: Optional[WorkspaceSession] = None) -> None:
    global _watcher_task, _watcher_stop_event
    await _stop_file_watcher()
    if not root_dir.exists() or not root_dir.is_dir():
        return
    bound_session = session or project_manager.session
    if bound_session is None:
        return
    _watcher_stop_event = asyncio.Event()
    _watcher_task = asyncio.create_task(_run_file_watcher(bound_session, _watcher_stop_event))


def _open_initial_workspace() -> str:
    """Return the fallback workspace ID only when a requested restore failed."""
    last = projects_registry.last_active if settings_store.settings.general.restore_last_project else ""
    if last:
        try:
            project_manager.open_project(Path(last), restoring=True)
            return ""
        except Exception:
            # The drive may be temporarily unavailable. Retry on the next launch.
            pass
    demo = get_writable_demo_dir()
    if demo.is_dir():
        project_manager.open_project(demo, remember=False)
        if last:
            return project_manager.current_session().workspace_id
    return ""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        host = os.environ.get("PW_HOST", "127.0.0.1").strip() or "127.0.0.1"
        raw_port = os.environ.get("PW_PORT", "8765").strip()
        port = int(raw_port) if raw_port.isdigit() else 8765
        packaged = bool(getattr(sys, "frozen", False) or os.environ.get("PW_PACKAGED") == "1")
        backend_exe = os.environ.get("PW_BACKEND_EXE", "").strip() or (sys.executable if getattr(sys, "frozen", False) else "")
        write_runtime_info(f"http://{host}:{port}", pid=os.getpid(), packaged=packaged, backend_exe=backend_exe)
    except Exception:
        pass
    _app.state.restore_failed_workspace = _open_initial_workspace()
    if project_manager.config is not None:
        await _restart_file_watcher(project_manager.config.root_dir)
    try:
        yield
    finally:
        await _cancel_active_project_tasks()
        await _stop_file_watcher()
        await provider_registry.close_all_sessions()
        project_manager.close()


app = FastAPI(title="Paper Workbench API", version=get_current_version(), lifespan=lifespan)


@app.exception_handler(DatabaseClosedError)
async def _handle_db_closed(_request: Request, _exc: DatabaseClosedError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": "工程已切换，旧工作区数据库已关闭，请重新加载快照。"},
    )


@app.exception_handler(WorkspaceSwitchedError)
async def _handle_workspace_switched(_request: Request, _exc: WorkspaceSwitchedError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": "工程已切换，请重新加载当前工作区。"},
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(ALLOWED_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def enforce_localhost_origin(request: Request, call_next: Any):
    origin = request.headers.get("origin")
    if origin and not _is_allowed_origin(origin):
        return JSONResponse(
            status_code=403,
            content={"detail": f"Forbidden Origin: {origin}. Only local Paper Workbench origins are allowed."},
        )
    session = project_manager.session
    token = request.headers.get("X-Workspace-Id")
    if token and (not session or token != session.workspace_id):
        return JSONResponse(status_code=409, content={"detail": "工程已切换，当前窗口仍保留旧草稿，请重新打开工程。"})
    response = await call_next(request)
    if request.url.path in ("/", "/index.html", "/api/turns/active"):
        response.headers["Cache-Control"] = "no-store"
    return response


# --- Project & Compilation APIs ---

@app.get("/api/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "version": get_current_version()}


@app.get("/api/runtime/mcp-config")
async def api_runtime_mcp_config(request: Request) -> Dict[str, Any]:
    """Return live backend URL and ready-to-paste T3 Code MCP server configuration."""
    runtime = read_runtime_info()
    req_base = str(request.base_url).rstrip("/")
    backend_url = req_base or str(runtime.get("backend_url") or "http://127.0.0.1:8765").rstrip("/")
    packaged = bool(
        getattr(sys, "frozen", False)
        or os.environ.get("PW_PACKAGED") == "1"
        or runtime.get("packaged")
    )
    backend_exe = (
        str(runtime.get("backend_exe") or "").strip()
        or os.environ.get("PW_BACKEND_EXE", "").strip()
        or (sys.executable if getattr(sys, "frozen", False) else "")
    )
    if packaged and backend_exe:
        command = backend_exe
        args = ["--mcp"]
        cwd = ""
        server_entry: Dict[str, Any] = {"command": command, "args": args}
    else:
        backend_dir = str((Path(__file__).resolve().parent.parent).resolve())
        command = sys.executable
        args = ["-m", "app.mcp_server"]
        cwd = backend_dir
        server_entry = {
            "command": command,
            "args": args,
            "cwd": cwd,
            "env": {"PYTHONPATH": backend_dir},
        }

    mcp_config = {"mcpServers": {"paper-workbench": server_entry}}
    return {
        "backend_url": backend_url,
        "runtime_json_path": str(get_runtime_info_path()),
        "packaged": packaged,
        "command": command,
        "args": args,
        "cwd": cwd,
        "mcp_config": mcp_config,
        "mcp_config_json": json.dumps(mcp_config, indent=2, ensure_ascii=False),
    }


@app.post("/api/attachments/upload", response_model=AttachmentInfo)
async def api_upload_attachment(req: AttachmentUploadRequest) -> AttachmentInfo:
    cfg = project_manager.ensure_open()
    try:
        saved = save_attachment(cfg.workbench_dir, req.data_url, req.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AttachmentInfo(**saved)


@app.get("/api/attachments/{attachment_id}")
async def api_get_attachment(attachment_id: str) -> FileResponse:
    cfg = project_manager.ensure_open()
    resolved = resolve_attachment_path(cfg.workbench_dir, attachment_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    att_path, mime_type = resolved
    return FileResponse(path=str(att_path), media_type=mime_type, headers={"Cache-Control": "max-age=3600"})


@app.get("/api/updates/check")
async def api_check_updates() -> Dict[str, Any]:
    _installer_receipt.clear()
    upd = settings_store.settings.updates
    res = await check_for_updates(github_repo=normalize_github_repo(upd.github_repo))
    res["auto_check_on_startup"] = bool(upd.auto_check_on_startup)
    res["skipped_version"] = str(upd.skipped_version or "")
    return res


@app.post("/api/updates/apply")
async def api_apply_update(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    upd = settings_store.settings.updates
    tag_name = str((payload or {}).get("tag_name") or "").strip() or None
    return await apply_github_update(
        tag_name=tag_name,
        github_repo=normalize_github_repo(upd.github_repo),
    )


@app.post("/api/updates/download-installer")
async def api_download_installer(payload: Dict[str, Any]) -> Dict[str, Any]:
    upd = settings_store.settings.updates
    result = await download_and_verify_installer(
        expected=payload,
        github_repo=normalize_github_repo(upd.github_repo),
    )
    if result.get("verified"):
        _installer_receipt.clear()
        _installer_receipt.update(result)
    return result


_installer_receipt: Dict[str, Any] = {}


@app.post("/api/updates/verify-launch")
async def verify_launch(payload: Dict[str, Any]) -> Dict[str, bool]:
    if not _installer_receipt or _installer_receipt != payload or (
        payload.get("github_repo") != normalize_github_repo(settings_store.settings.updates.github_repo)
    ):
        raise HTTPException(409, "更新目标已变更，请重新下载安装包。")
    _installer_receipt.clear()
    return {"ok": True}


@app.post("/api/updates/skip")
async def api_skip_update(payload: Dict[str, Any]) -> Dict[str, Any]:
    version = str((payload or {}).get("version") or "").strip().lstrip("vV")
    settings_store.update({"updates": {"skipped_version": version}})
    await ws_hub.broadcast("settings_updated", settings_store.to_public_dict())
    return {"ok": True, "skipped_version": version}


@app.get("/api/project", response_model=ProjectInfoResponse)
async def get_project_info() -> ProjectInfoResponse:
    return project_manager.get_info()


def _get_last_undoable_payload(session: Optional[WorkspaceSession] = None) -> Dict[str, Any]:
    sess = session or project_manager.current_session()
    row = sess.db.get_last_undoable_turn()
    if not row:
        return {"available": False, "turn": None}
    backups = json.loads(row.get("backup_files_json") or "{}")
    return {
        "available": True,
        "turn": {
            "workspace_id": sess.workspace_id,
            "project_root": str(sess.config.root_dir),
            "accept_seq": row["accept_seq"],
            "turn_id": row["turn_id"],
            "provider": row["provider"],
            "model": row["model"],
            "user_prompt": row["user_prompt"],
            "files": sorted(backups.keys()),
            "created_at": row["created_at"],
        },
    }


@app.get("/api/workspace/snapshot")
async def get_workspace_snapshot() -> Dict[str, Any]:
    """Single-round-trip aggregated workspace payload bound atomically to a single WorkspaceSession."""
    session = project_manager.current_session()
    try:
        blocks, macros, text_sig = await project_manager.refresh_structure_async(session=session)
        if not project_manager.is_session_current(session):
            raise WorkspaceSwitchedError("Workspace switched during snapshot structure refresh.")
        figures = await asyncio.to_thread(project_manager.list_figure_assets, session)
        if not project_manager.is_session_current(session):
            raise WorkspaceSwitchedError("Workspace switched during snapshot asset scan.")
        info = project_manager.get_info(_text_sig=text_sig, session=session, macros=macros)
        block_views = project_manager.get_block_views(session=session, blocks=blocks)
        marks = [MarkItem(**r).model_dump() for r in session.db.list_marks(status="active")]
        try:
            summary = project_manager.read_summary(session=session)
        except UnicodeDecodeError:
            summary = ""
        bib_entries = project_manager.list_bib_entries(_text_sig=text_sig, session=session)
        sessions = session.db.list_sessions()
        last_undoable = _get_last_undoable_payload(session=session)
        if not project_manager.is_session_current(session):
            raise WorkspaceSwitchedError("Workspace switched before snapshot serialization.")
    except (WorkspaceSwitchedError, DatabaseClosedError) as exc:
        raise HTTPException(status_code=409, detail="工程已切换，请重新加载当前工程快照。") from exc
    return {
        "workspace_id": session.workspace_id,
        "restore_failed": getattr(app.state, "restore_failed_workspace", "") == session.workspace_id,
        "project": info.model_dump(),
        "blocks": [b.model_dump() for b in block_views],
        "marks": marks,
        "summary": summary,
        "bib_entries": bib_entries,
        "figures": figures,
        "sessions": sessions,
        "last_undoable": last_undoable,
    }


@app.post("/api/project/open", response_model=ProjectInfoResponse)
async def open_project(req: ProjectOpenRequest) -> ProjectInfoResponse:
    try:
        # Keep watching the current project until the replacement has opened.
        if project_manager.config is not None:
            try:
                await orchestrator.cancel_active_turn(emit=ws_hub.broadcast)
            except Exception:
                pass
        await _cancel_active_project_tasks()
        orchestrator.clear_session_permissions(None)
        await provider_registry.close_all_sessions()
        info = project_manager.open_project(
            Path(req.root_dir),
            main_tex=req.main_tex,
            compiler=req.compiler,
        )
        await _restart_file_watcher(Path(info.root_dir))
        return info
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/settings")
async def get_settings() -> Dict[str, Any]:
    return settings_store.to_public_dict()


@app.put("/api/settings")
async def update_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        settings_store.update(payload)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, "设置无效或无法安全保存，请检查翻译地址、用户凭据与设置文件。") from exc
    if "providers" in payload or "translation" in payload:
        # Invalidate cached provider probes so updated binary/API settings take effect immediately
        for adapter in provider_registry._adapters.values():
            if hasattr(adapter, "_cached_info_ts"):
                setattr(adapter, "_cached_info_ts", 0.0)
            if hasattr(adapter, "_cached_quota_ts"):
                setattr(adapter, "_cached_quota_ts", 0.0)
            if hasattr(adapter, "_cached_models_ts"):
                setattr(adapter, "_cached_models_ts", 0.0)
    await ws_hub.broadcast("settings_updated", settings_store.to_public_dict())
    return settings_store.to_public_dict()


@app.get("/api/toolchain")
async def probe_toolchain() -> Dict[str, Any]:
    async def _probe_bin(bin_name: str) -> Dict[str, Any]:
        resolved = bin_name if Path(bin_name).exists() else (shutil.which(bin_name) or "")
        if not resolved:
            return {"configured": bin_name, "resolved": "", "available": False, "version": ""}
        version = ""
        try:
            argv = resolve_command(resolved, ["--version"])
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=build_clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            first_line = (decode_process_output(out_b) or decode_process_output(err_b)).strip().splitlines()
            version = first_line[0][:140] if first_line else ""
        except Exception:
            pass
        return {"configured": bin_name, "resolved": resolved, "available": True, "version": version}

    latex_cfg = settings_store.settings.latex
    return {
        "latexmk": await _probe_bin(latex_cfg.latexmk_bin),
        "synctex": await _probe_bin(latex_cfg.synctex_bin),
    }


@app.get("/api/projects")
async def list_projects() -> List[Dict[str, Any]]:
    return projects_registry.list_enriched()


@app.post("/api/projects")
async def add_project(payload: Dict[str, Any]) -> Dict[str, Any]:
    dir_path = str(payload.get("path") or "").strip()
    alias = str(payload.get("alias") or "").strip()
    if not dir_path or not Path(dir_path).is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {dir_path}")
    entry = projects_registry.touch(Path(dir_path), alias=alias, opened=False)
    return {"ok": True, "project": entry.model_dump(), "projects": projects_registry.list_enriched()}


@app.patch("/api/projects")
async def patch_project(payload: Dict[str, Any]) -> Dict[str, Any]:
    dir_path = str(payload.get("path") or "").strip()
    updated = projects_registry.update_entry(
        dir_path,
        alias=payload.get("alias"),
        pinned=payload.get("pinned"),
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"未找到工程记录: {dir_path}")
    return {"ok": True, "project": updated.model_dump(), "projects": projects_registry.list_enriched()}


@app.delete("/api/projects")
async def remove_project(path: str = Query(...)) -> Dict[str, Any]:
    removed = projects_registry.remove(path)
    return {"ok": removed, "projects": projects_registry.list_enriched()}


@app.put("/api/project/settings", response_model=ProjectInfoResponse)
async def update_project_settings(req: ProjectSettingsUpdate) -> ProjectInfoResponse:
    try:
        return project_manager.update_project_settings(
            main_tex=req.main_tex,
            compiler=req.compiler,
            shell_escape=req.shell_escape,
            trusted_workspace=req.trusted_workspace,
            page_limit=req.page_limit,
            clear_page_limit=req.clear_page_limit,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/project/trust")
async def trust_project_workspace(req: ProjectTrustRequest | None = None) -> Dict[str, Any]:
    trusted = True if req is None else bool(req.trusted)
    run_compile = True if req is None else bool(req.compile)
    info = project_manager.set_workspace_trusted(trusted)
    compile_res: Optional[CompileResult] = None
    if trusted and run_compile:
        start_epoch = project_manager.project_epoch
        compile_res = await project_manager.compile(auto=False)
        if project_manager.project_epoch == start_epoch:
            await ws_hub.broadcast("compile_done", compile_res.model_dump())
            info = project_manager.get_info()
    return {
        "ok": True,
        "project": info.model_dump(),
        "compile_result": compile_res.model_dump() if compile_res else None,
    }


@app.post("/api/project/clean-rebuild", response_model=CompileResult)
async def clean_rebuild_project() -> CompileResult:
    start_epoch = project_manager.project_epoch
    res = await project_manager.clean_and_rebuild()
    if project_manager.project_epoch == start_epoch:
        await ws_hub.broadcast("compile_done", res.model_dump())
    return res


@app.post("/api/project/reveal-pdf")
async def reveal_project_pdf() -> Dict[str, Any]:
    import os
    import subprocess
    import sys

    pdf_path = project_manager.get_root_pdf_path()
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="PDF 尚未生成，请先点击编译。")
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", f"/select,{str(pdf_path)}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(pdf_path)])
        else:
            subprocess.Popen(["xdg-open", str(pdf_path.parent)])
        return {"ok": True, "path": str(pdf_path)}
    except Exception as exc:
        return {"ok": False, "path": str(pdf_path), "error": str(exc)}


@app.get("/api/bib")
async def list_bib_entries() -> List[Dict[str, Any]]:
    project_manager.ensure_open()
    return project_manager.list_bib_entries()


@app.get("/api/project/check/static")
async def get_static_check_report() -> Dict[str, Any]:
    cfg = project_manager.ensure_open()
    return run_static_paper_checks(
        cfg.root_dir,
        last_compile=project_manager.last_compile,
        page_limit=cfg.page_limit,
    )


_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
_FIGURE_EXTS = _IMAGE_EXTS | {".pdf", ".eps"}


@app.get("/api/project/assets")
async def list_project_assets() -> Dict[str, Any]:
    project_manager.ensure_open()
    return {
        "sources": project_manager.list_source_files(),
        "figures": project_manager.list_figure_assets(),
    }


@app.get("/api/files/asset")
async def get_project_asset(file: str = Query(...)) -> FileResponse:
    try:
        target = project_manager.safe_resolve_file(file)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Asset not found: {file}")
    if target.suffix.lower() not in _FIGURE_EXTS:
        raise HTTPException(status_code=403, detail="Unsupported asset file type")
    return FileResponse(path=str(target), headers={"Cache-Control": "no-cache"})


@app.post("/api/translation/test")
async def test_translation() -> Dict[str, Any]:
    project_manager.ensure_open()
    assert project_manager.translator is not None
    started = time.monotonic()
    result = await project_manager.translator.test_connection()
    result["latency_ms"] = round((time.monotonic() - started) * 1000)
    if not result.get("ok"):
        result["error"] = result.get("message", "连接失败")
    return result


@app.post("/api/translation/clear-cache")
async def clear_translation_cache() -> Dict[str, Any]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    deleted = project_manager.db.clear_translation_cache()
    return {"ok": True, "deleted_entries": deleted}


@app.put("/api/config/binaries")
async def update_binaries(req: BinariesConfigUpdate) -> Dict[str, Any]:
    """Update executable binary paths strictly in user's global ~/.paper-workbench/settings.json."""
    latex_patch: Dict[str, Any] = {}
    prov_patch: Dict[str, Any] = {}
    if req.latexmk is not None and req.latexmk.strip():
        latex_patch["latexmk_bin"] = req.latexmk.strip()
    if req.synctex is not None and req.synctex.strip():
        latex_patch["synctex_bin"] = req.synctex.strip()
    if req.codex is not None and req.codex.strip():
        prov_patch["codex_bin"] = req.codex.strip()
    if req.agy is not None and req.agy.strip():
        prov_patch["agy_bin"] = req.agy.strip()
    if req.agy_app_data_dir is not None:
        prov_patch["agy_app_data_dir"] = req.agy_app_data_dir.strip()
    patch: Dict[str, Any] = {}
    if latex_patch:
        patch["latex"] = latex_patch
    if prov_patch:
        patch["providers"] = prov_patch
    if patch:
        settings_store.update(patch)
    return {"ok": True, "binaries": project_manager.get_info().binaries}


@app.post("/api/compile", response_model=CompileResult)
async def compile_project(req: CompileRequest | None = None) -> CompileResult:
    start_epoch = project_manager.project_epoch
    compiler_override = req.compiler if req else None
    is_auto = bool(req.auto) if req else False
    try:
        res = await project_manager.compile(compiler_override=compiler_override, auto=is_auto)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if project_manager.project_epoch == start_epoch:
        await ws_hub.broadcast("compile_done", res.model_dump())
    return res


@app.get("/api/pdf")
async def get_pdf(v: int = Query(default=0), project: str = Query(default="")) -> FileResponse:
    cfg = project_manager.ensure_open()
    if project.strip():
        cur_norm = str(cfg.root_dir.resolve()).lower() if os.name == "nt" else str(cfg.root_dir.resolve())
        req_norm = str(Path(project).resolve()).lower() if os.name == "nt" else str(Path(project).resolve())
        if cur_norm != req_norm:
            raise HTTPException(status_code=409, detail="Requested PDF belongs to a previously open project.")
    if not cfg.pdf_path.exists():
        raise HTTPException(status_code=404, detail="PDF not compiled yet. Call POST /api/compile first.")
    return FileResponse(
        path=str(cfg.pdf_path),
        media_type="application/pdf",
        headers={"Cache-Control": "no-store", "X-PDF-Version": str(project_manager.pdf_version or v)},
    )


def _verify_request_project_root(session: WorkspaceSession, requested_root: Optional[str]) -> None:
    """Reject cross-tab/cross-project file reads or writes with HTTP 409 when project_root mismatches."""
    if not requested_root or not requested_root.strip():
        return
    cur_norm = str(session.config.root_dir.resolve())
    req_norm = str(Path(requested_root.strip()).resolve())
    if os.name == "nt":
        cur_norm = cur_norm.lower()
        req_norm = req_norm.lower()
    if cur_norm != req_norm:
        raise HTTPException(
            status_code=409,
            detail=f"工程已切换：请求目标工程为 {requested_root}，但当前打开工程为 {session.config.root_dir}。",
        )


@app.get("/api/files/read")
async def read_file(
    preview_invalid: bool = Query(default=False),
    file: str = Query(...),
    project_root: Optional[str] = Query(default=None),
    workspace_id: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    session = project_manager.current_session()
    _verify_request_project_root(session, project_root)
    if workspace_id and workspace_id != session.workspace_id:
        raise HTTPException(status_code=409, detail="工程已切换，请重新读取文件。")
    cfg = session.config
    target = (cfg.root_dir / file).resolve()
    if cfg.root_dir != target and cfg.root_dir not in target.parents:
        raise HTTPException(status_code=400, detail=f"Path escapes project root: {file}")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=400, detail=f"File not found: {file}")
    # Single atomic byte snapshot: decode content AND compute SHA-256 from the exact same bytes!
    raw_bytes = target.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    readonly = False
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if not preview_invalid:
            raise HTTPException(422, "该文件不是有效的 UTF-8，已禁止编辑。请备份原件后在外部编辑器中转换编码。") from exc
        readonly = True
        content = raw_bytes.decode("utf-8", errors="replace")
    return {
        "readonly": readonly,
        "file": file,
        "content": content,
        "sha256": digest,
        "workspace_id": session.workspace_id,
        "doc_revision": project_manager.doc_revision,
        "project_root": str(cfg.root_dir),
    }


@app.post("/api/files/save")
async def save_file(req: FileSaveRequest) -> Dict[str, Any]:
    session = project_manager.current_session()
    _verify_request_project_root(session, req.project_root)
    if not req.project_root or req.workspace_id != session.workspace_id:
        raise HTTPException(status_code=409, detail="工程已切换或缺少草稿所属工程，请重新加载。")
    cfg = session.config

    async with session.write_lock:
        if not project_manager.is_session_current(session):
            raise HTTPException(status_code=409, detail="工程在保存期间已切换，已阻止写入。")
        target = (cfg.root_dir / req.file).resolve()
        if cfg.root_dir != target and cfg.root_dir not in target.parents:
            raise HTTPException(status_code=400, detail=f"Path escapes project root: {req.file}")

        original = None
        if not req.force:
            expected = (req.expected_sha256 or "").strip()
            if target.exists():
                if not target.is_file():
                    raise HTTPException(status_code=409, detail=f"目标路径不是常规文件：{req.file}")
                if not expected:
                    raise HTTPException(
                        status_code=409,
                        detail=f"保存被拒绝：已有文件 {req.file} 必须提供有效的基线哈希 expected_sha256，防止未加载完成盲写覆盖。",
                    )
                original = target.read_bytes()
                cur_hash = hashlib.sha256(original).hexdigest()
                if cur_hash != expected:
                    raise HTTPException(
                        status_code=409,
                        detail=f"保存冲突：{req.file} 已被外部修改（哈希不匹配），请重新加载最新版本以避免覆盖。",
                    )
            else:
                if expected:
                    raise HTTPException(
                        status_code=409,
                        detail=f"保存冲突：{req.file} 已在外部被删除或重命名，已阻止静默重建旧文件。",
                    )
                if not req.allow_create:
                    raise HTTPException(
                        status_code=409,
                        detail=f"目标文件 {req.file} 不存在且未设置 allow_create=True，已阻止隐式新建。",
                    )

        content = req.content
        if target.is_file():
            if original is None:
                original = target.read_bytes()
            try:
                original.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "文件不是有效的 UTF-8，已阻止覆盖。") from exc
            if original.startswith(b"\xef\xbb\xbf") and not content.startswith("\ufeff"):
                content = "\ufeff" + content
        project_manager.mark_internal_write()
        atomic_write_text(target, content)
        new_sha = sha256_file(target) if target.exists() else ""
        project_manager.bump_revision()
        project_manager.refresh_structure()

    compile_res = await project_manager.compile(expected_session=session) if req.recompile else None
    if project_manager.is_session_current(session):
        await reanchor_open_marks(project_manager, session=session)
        await ws_hub.broadcast("marks_updated", {"reason": "manual_save"})
    return {
        "ok": True,
        "file": req.file,
        "sha256": new_sha,
        "doc_revision": project_manager.doc_revision,
        "project_root": str(cfg.root_dir),
        "workspace_id": session.workspace_id,
        "compile_result": compile_res.model_dump() if compile_res else None,
    }


@app.get("/api/summary")
async def get_summary() -> Dict[str, str]:
    try:
        return {"content": project_manager.read_summary()}
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "摘要不是有效的 UTF-8 文件。") from exc


@app.put("/api/summary")
async def update_summary(payload: Dict[str, str]) -> Dict[str, Any]:
    try:
        project_manager.write_summary(payload.get("content", ""))
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "摘要不是有效的 UTF-8 文件，已阻止覆盖。") from exc
    return {"ok": True}


# --- SyncTeX Bidirectional Sync ---

@app.post("/api/sync/reverse", response_model=SyncReverseResponse)
async def api_reverse_sync(req: SyncReverseRequest) -> SyncReverseResponse:
    cfg = project_manager.ensure_open()
    assert project_manager.synctex is not None
    block_dicts = [
        {
            "block_id": b.block_id,
            "file": b.file,
            "kind": b.kind,
            "start_line": b.start_line,
            "end_line": b.end_line,
        }
        for b in project_manager.blocks
    ]
    return await reverse_sync(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=project_manager.synctex,
        page=req.page,
        x=req.x,
        y=req.y,
        end_page=req.end_page,
        end_x=req.end_x,
        end_y=req.end_y,
        selected_text=req.selected_text,
        blocks=block_dicts,
        synctex_bin=settings_store.settings.latex.synctex_bin or cfg.binaries.synctex,
    )


@app.post("/api/sync/forward", response_model=SyncForwardResponse)
async def api_forward_sync(req: SyncForwardRequest) -> SyncForwardResponse:
    cfg = project_manager.ensure_open()
    assert project_manager.synctex is not None
    return await forward_sync(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=project_manager.synctex,
        rel_file=req.file,
        line=req.line,
        end_line=req.end_line,
        synctex_bin=settings_store.settings.latex.synctex_bin or cfg.binaries.synctex,
    )


@app.post("/api/sync/region", response_model=SyncReverseResponse)
async def api_region_sync(req: SyncRegionRequest) -> SyncReverseResponse:
    cfg = project_manager.ensure_open()
    assert project_manager.synctex is not None
    block_dicts = [
        {
            "block_id": b.block_id,
            "file": b.file,
            "kind": b.kind,
            "start_line": b.start_line,
            "end_line": b.end_line,
        }
        for b in project_manager.blocks
    ]
    return await reverse_sync_region(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=project_manager.synctex,
        page=req.page,
        left=req.left,
        top=req.top,
        width=req.width,
        height=req.height,
        blocks=block_dicts,
        synctex_bin=settings_store.settings.latex.synctex_bin or cfg.binaries.synctex,
    )


# --- Batch Marks Queue APIs ---

@app.get("/api/marks", response_model=List[MarkItem])
async def api_list_marks(
    status: str = Query(default="active"),
    selected_only: bool = Query(default=False),
) -> List[MarkItem]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    rows = project_manager.db.list_marks(status=status, selected_only=selected_only)
    return [MarkItem(**r) for r in rows]


@app.post("/api/marks", response_model=MarkItem)
async def api_create_mark(req: MarkCreateRequest) -> MarkItem:
    session = project_manager.current_session()
    cfg = session.config
    db = session.db
    synctex = session.synctex or project_manager.synctex
    assert synctex is not None

    raw_tex = req.raw_tex
    if not raw_tex:
        try:
            target = (cfg.root_dir / req.file).resolve()
            if cfg.root_dir == target or cfg.root_dir in target.parents:
                lines = target.read_text(encoding="utf-8").splitlines()
                s = max(1, req.start_line)
                e = min(len(lines), max(s, req.end_line))
                raw_tex = "\n".join(lines[s - 1 : e])
        except Exception:
            raw_tex = ""

    pdf_boxes = [b.model_dump() for b in req.pdf_boxes]
    if not pdf_boxes and cfg.pdf_path.exists():
        fwd = await forward_sync(
            root_dir=cfg.root_dir,
            build_dir=cfg.build_dir,
            pdf_path=cfg.pdf_path,
            synctex_index=synctex,
            rel_file=req.file,
            line=req.start_line,
            synctex_bin=settings_store.settings.latex.synctex_bin or cfg.binaries.synctex,
        )
        if not project_manager.is_session_current(session):
            raise HTTPException(status_code=409, detail="工程已切换，批注未保存。")
        if fwd.found:
            pdf_boxes = [b.model_dump() for b in fwd.boxes[:4]]

    if not project_manager.is_session_current(session):
        raise HTTPException(status_code=409, detail="工程已切换，批注未保存。")

    block_id = req.block_id
    if not block_id:
        for blk in project_manager.blocks:
            if blk.file == req.file and blk.start_line <= req.start_line <= blk.end_line:
                block_id = blk.block_id
                break

    thumbnail_rel = ""
    if req.thumbnail_data_url and req.thumbnail_data_url.startswith("data:image/"):
        try:
            _, b64_part = req.thumbnail_data_url.split(",", 1)
            raw_bytes = base64.b64decode(b64_part)
            if len(raw_bytes) <= 1_500_000:
                thumbs_dir = cfg.workbench_dir / "mark_thumbs"
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                fname = f"thumb_{uuid.uuid4().hex[:10]}.png"
                (thumbs_dir / fname).write_bytes(raw_bytes)
                thumbnail_rel = f"mark_thumbs/{fname}"
        except Exception:
            thumbnail_rel = ""

    created = db.create_mark(
        source=req.source,
        file_path=req.file,
        start_line=req.start_line,
        end_line=req.end_line,
        block_id=block_id,
        selected_text=req.selected_text,
        raw_tex=raw_tex,
        instruction=req.instruction,
        pdf_boxes=pdf_boxes,
        confidence=req.confidence,
        doc_revision=project_manager.doc_revision,
        thumbnail_path=thumbnail_rel,
    )
    await ws_hub.broadcast("marks_updated", {"reason": "created", "mark_id": created["id"]})
    return MarkItem(**created)


@app.get("/api/marks/{mark_id}/thumbnail")
async def api_get_mark_thumbnail(mark_id: int) -> FileResponse:
    cfg = project_manager.ensure_open()
    assert project_manager.db is not None
    mark = project_manager.db.get_mark(mark_id)
    if not mark or not mark.get("thumbnail_path"):
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    thumb_file = (cfg.workbench_dir / mark["thumbnail_path"]).resolve()
    if cfg.workbench_dir.resolve() not in thumb_file.parents or not thumb_file.exists():
        raise HTTPException(status_code=404, detail="Thumbnail file missing")
    return FileResponse(path=str(thumb_file), media_type="image/png", headers={"Cache-Control": "max-age=3600"})


@app.patch("/api/marks/{mark_id}", response_model=MarkItem)
async def api_update_mark(mark_id: int, req: MarkUpdateRequest) -> MarkItem:
    project_manager.ensure_open()
    assert project_manager.db is not None
    updated = project_manager.db.update_mark(
        mark_id,
        instruction=req.instruction,
        selected=req.selected,
        status=req.status,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Mark not found: {mark_id}")
    await ws_hub.broadcast("marks_updated", {"reason": "updated", "mark_id": mark_id})
    return MarkItem(**updated)


@app.post("/api/marks/select-all")
async def api_select_all_marks(req: MarkSelectAllRequest) -> Dict[str, Any]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    count = project_manager.db.set_all_open_marks_selected(req.selected)
    await ws_hub.broadcast("marks_updated", {"reason": "select_all", "selected": req.selected})
    return {"ok": True, "updated_count": count}


@app.delete("/api/marks/{mark_id}")
async def api_delete_mark(mark_id: int) -> Dict[str, Any]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    deleted = project_manager.db.delete_mark(mark_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Mark not found: {mark_id}")
    await ws_hub.broadcast("marks_updated", {"reason": "deleted", "mark_id": mark_id})
    return {"ok": True, "deleted": True}


@app.get("/api/mcp/marks")
async def api_mcp_list_marks(
    selected_only: bool = Query(default=True),
    status: str = Query(default="open"),
    include_context: bool = Query(default=True),
) -> Dict[str, Any]:
    cfg = project_manager.ensure_open()
    assert project_manager.db is not None
    all_open = project_manager.db.list_marks(status="open")
    marks = project_manager.db.list_marks(status=status, selected_only=selected_only)
    enriched = enrich_marks_for_mcp(marks, cfg.root_dir, include_context=include_context)
    checklist = compose_batch_marks_checklist(marks, cfg.root_dir)
    return {
        "project_root": str(cfg.root_dir),
        "main_tex": cfg.main_tex,
        "doc_revision": project_manager.doc_revision,
        "total_open": len(all_open),
        "selected_open": sum(1 for m in all_open if m["selected"]),
        "returned_count": len(enriched),
        "mark_ids": [m["id"] for m in marks],
        "marks": enriched,
        "formatted_checklist": checklist,
    }


# --- MCP Selection & External IDE Bridge APIs ---

@app.get("/api/selection")
async def get_selection() -> Dict[str, Any]:
    cfg = project_manager.ensure_open()
    return {
        "has_selection": project_manager.active_selection is not None,
        "project_root": str(cfg.root_dir),
        "main_tex": cfg.main_tex,
        "doc_revision": project_manager.doc_revision,
        "selection": project_manager.active_selection.model_dump() if project_manager.active_selection else None,
    }


@app.put("/api/selection")
async def set_selection(sel: ActiveSelectionState) -> Dict[str, Any]:
    saved = project_manager.set_selection(sel)
    await ws_hub.broadcast("selection_updated", saved.model_dump())
    return {"ok": True, "selection": saved.model_dump()}


@app.delete("/api/selection")
async def clear_selection() -> Dict[str, Any]:
    project_manager.clear_selection()
    await ws_hub.broadcast("selection_updated", {"cleared": True})
    return {"ok": True}


@app.post("/api/mcp/read-context")
async def mcp_read_context(req: McpReadContextRequest) -> Dict[str, Any]:
    cfg = project_manager.ensure_open()
    project_manager.refresh_structure()

    target_file = req.file
    start_line = req.start_line
    end_line = req.end_line

    if req.block_id:
        for blk in project_manager.blocks:
            if blk.block_id == req.block_id:
                target_file = blk.file
                start_line = blk.start_line
                end_line = blk.end_line
                break

    if not target_file:
        if project_manager.active_selection:
            target_file = project_manager.active_selection.file
            start_line = start_line or max(1, project_manager.active_selection.start_line - 15)
            end_line = end_line or (project_manager.active_selection.end_line + 15)
        else:
            target_file = cfg.main_tex

    try:
        full_text = project_manager.read_source_file(target_file)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    all_lines = full_text.splitlines()
    total_lines = len(all_lines)
    s = max(1, start_line or 1)
    e = min(total_lines, end_line or min(total_lines, s + 120))
    numbered = "\n".join(f"{idx}: {all_lines[idx - 1]}" for idx in range(s, e + 1))

    resp: Dict[str, Any] = {
        "project_root": str(cfg.root_dir),
        "main_tex": cfg.main_tex,
        "files": project_manager.list_source_files(),
        "doc_revision": project_manager.doc_revision,
        "file": target_file,
        "start_line": s,
        "end_line": e,
        "total_lines": total_lines,
        "numbered_content": numbered,
        "raw_content": "\n".join(all_lines[s - 1 : e]),
    }
    if req.include_summary:
        resp["paper_summary"] = project_manager.read_summary()
    return resp


@app.post("/api/mcp/propose-edit", response_model=McpProposeEditResponse)
async def mcp_propose_edit(req: McpProposeEditRequest) -> McpProposeEditResponse:
    return await orchestrator.propose_external_edit(req, ws_hub.broadcast)


@app.get("/api/mcp/diagnostics")
async def mcp_diagnostics(turn_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    cfg = project_manager.ensure_open()
    assert project_manager.db is not None
    if turn_id:
        row = project_manager.db.get_turn(turn_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"Turn not found: {turn_id}")
        diff_summary = json.loads(row.get("diff_summary_json") or "{}")
        return {
            "scope": "staging_turn",
            "turn_id": turn_id,
            "status": row["status"],
            "build_status": row["build_status"],
            "build_summary": diff_summary.get("build_summary", ""),
            "diagnostics": diff_summary.get("diagnostics", {}),
            "doc_revision": project_manager.doc_revision,
        }

    if project_manager.last_compile is None:
        return {
            "scope": "project",
            "project_root": str(cfg.root_dir),
            "compiled": False,
            "build_summary": "Project has not been compiled in this session yet.",
            "doc_revision": project_manager.doc_revision,
        }

    return {
        "scope": "project",
        "project_root": str(cfg.root_dir),
        "compiled": True,
        "doc_revision": project_manager.doc_revision,
        "diagnostics": project_manager.last_compile.model_dump(),
    }


# --- Blocks, Incremental Translation & Glossary ---

@app.get("/api/blocks", response_model=List[DocumentBlockView])
async def get_blocks() -> List[DocumentBlockView]:
    session = project_manager.current_session()
    blocks, _macros, _sig = await project_manager.refresh_structure_async(session=session)
    if not project_manager.is_session_current(session):
        raise HTTPException(status_code=409, detail="工程已切换，请重新加载段落列表。")
    return project_manager.get_block_views(session=session, blocks=blocks)


def _is_local_loopback_ollama() -> bool:
    t = settings_store.settings.translation
    if t.provider != "ollama":
        return False
    base = (t.base_url or "http://localhost:11434/v1").strip()
    host = (urlparse(base).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


@app.post("/api/translate/viewport")
async def translate_viewport(req: TranslateViewportRequest) -> Dict[str, Any]:
    session = project_manager.current_session()
    assert project_manager.translator is not None
    workspace_trusted = project_manager.is_workspace_trusted(session.config.root_dir)
    # Security boundary: block automatic/cloud paper exfiltration for untrusted workspaces
    if not workspace_trusted and not _is_local_loopback_ollama():
        raise HTTPException(
            status_code=403,
            detail="当前工程尚未确认信任，已阻止向云端发送论文文本；请先在顶部信任该工程。",
        )
    if not project_manager.translator.is_configured():
        raise HTTPException(
            status_code=400,
            detail=f"未配置翻译 API Key：请在「设置 → 同步翻译与隐私」填写或配置环境变量 {settings_store.settings.translation.api_key_env}",
        )

    # Freeze immutable translation endpoint/model/language/trust snapshot for the ENTIRE batch
    translator = project_manager.translator
    snapshot_blocks = list(project_manager.blocks)

    async def _on_done(view: DocumentBlockView) -> None:
        if not project_manager.is_session_current(session):
            return
        await ws_hub.broadcast("translation_block_done", {**view.model_dump(), "workspace_id": session.workspace_id})

    try:
        batch_config = translator.freeze_batch_config(workspace_trusted=workspace_trusted)
        results = await translator.translate_blocks_sequential_context(
            snapshot_blocks,
            req.block_ids,
            force=req.force,
            on_block_done=_on_done,
            should_continue=lambda: project_manager.is_session_current(session) and (
                not workspace_trusted or project_manager.is_workspace_trusted(session.config.root_dir)
            ),
            batch_config=batch_config,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {
        "translated_count": len(results),
        "blocks": [r.model_dump() for r in results],
    }


@app.get("/api/glossary")
async def list_glossary() -> List[Dict[str, Any]]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    return project_manager.db.list_glossary()


@app.put("/api/glossary", response_model=GlossaryUpdateResponse)
async def upsert_glossary(req: GlossaryTermUpsert) -> GlossaryUpdateResponse:
    project_manager.ensure_open()
    assert project_manager.db is not None
    changed = project_manager.db.upsert_glossary_term(
        req.source_term,
        req.target_term,
        locked=req.locked,
        note=req.note,
        respect_lock=False,
    )
    invalidated = len(project_manager.db.find_cache_keys_by_term(req.source_term)) if changed else 0
    affected = project_manager.find_blocks_matching_term(req.source_term) if changed else []
    return GlossaryUpdateResponse(
        updated=changed,
        invalidated_cache_entries=invalidated,
        affected_block_ids=affected,
    )


@app.delete("/api/glossary/{source_term}")
async def delete_glossary(source_term: str) -> Dict[str, Any]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    invalidated = len(project_manager.db.find_cache_keys_by_term(source_term))
    deleted = project_manager.db.delete_glossary_term(source_term)
    affected = project_manager.find_blocks_matching_term(source_term)
    return {
        "deleted": deleted,
        "invalidated_cache_entries": invalidated,
        "affected_block_ids": affected,
    }


# --- Agent Providers, Live Quota & Staging Diff Review ---

@app.get("/api/providers", response_model=List[ProviderInfo])
async def list_providers() -> List[ProviderInfo]:
    return await provider_registry.list_providers(force_refresh=False)


@app.post("/api/providers/refresh", response_model=List[ProviderInfo])
async def refresh_providers() -> List[ProviderInfo]:
    return await provider_registry.list_providers(force_refresh=True)


@app.get("/api/providers/{provider_id}/quota", response_model=ProviderQuota)
async def get_provider_quota(provider_id: str, force: bool = Query(default=False)) -> ProviderQuota:
    try:
        adapter = provider_registry.get(provider_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await adapter.get_quota(force_refresh=force)


@app.post("/api/providers/{provider_id}/login")
async def trigger_provider_login(provider_id: str) -> Dict[str, Any]:
    try:
        adapter = provider_registry.get(provider_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await adapter.trigger_login()


@app.get("/api/turns")
async def list_turns() -> List[Dict[str, Any]]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    return project_manager.db.list_turns()


@app.get("/api/turns/active")
async def get_active_turn_state() -> Dict[str, Any]:
    """Return latest pending_review proposal & running turn state for boot/project-open/WS-reconnect sync."""
    session = project_manager.current_session()
    cfg = session.config
    db = session.db
    active = db.get_active_turns()
    pending_row = active.get("pending_review")
    running_row = active.get("running")

    pending_payload: Optional[Dict[str, Any]] = None
    if pending_row:
        tid = pending_row["turn_id"]
        valid_dir = validate_staging_dir(cfg.staging_root, tid, pending_row.get("staging_dir"))
        if valid_dir is None or not valid_dir.is_dir():
            db.update_turn(tid, status="expired")
            db.transition_turn_marks(tid, "open")
        else:
            ds = json.loads(pending_row.get("diff_summary_json") or "{}")
            pending_payload = {
                "turn_id": tid,
                "status": pending_row["status"],
                "provider": pending_row["provider"],
                "model": pending_row["model"],
                "source": "external-mcp" if pending_row["provider"] == "external-mcp" else "agent",
                "build_status": pending_row["build_status"],
                "build_summary": ds.get("build_summary", ""),
                "user_prompt": pending_row["user_prompt"],
                "files": ds.get("files", []),
                "created_at": str(pending_row.get("created_at") or ""),
            }

    live_handle = orchestrator.get_running_turn_for_project(cfg.root_dir)
    is_running = (live_handle is not None) or (running_row is not None)
    running_tid = (
        live_handle.turn_id
        if live_handle is not None
        else (running_row["turn_id"] if running_row else "")
    )

    return {
        "has_pending_review": pending_payload is not None,
        "pending_turn": pending_payload,
        "has_running": is_running,
        "running_turn_id": running_tid,
        "running_chat": (
            {"session_id": running_row["session_id"], "prompt": running_row["user_prompt"]}
            if running_row and running_row["turn_id"] == running_tid and running_row["provider"] != "external-mcp"
            else None
        ),
        "pending_permissions": (
            orchestrator.list_pending_permissions(running_tid, workspace_id=session.workspace_id)
            if is_running and running_tid
            else []
        ),
    }


@app.post("/api/turns/cancel")
async def cancel_active_turn(req: TurnCancelRequest | None = None) -> Dict[str, Any]:
    """Cancel the currently running Agent turn for the active project from any client/tab."""
    tid = req.turn_id if req else None
    return await orchestrator.cancel_active_turn(turn_id=tid, emit=ws_hub.broadcast)


@app.post("/api/turns/steer")
async def steer_active_turn(req: TurnSteerRequest) -> Dict[str, Any]:
    """Inject live mid-turn guidance into the currently running Agent turn."""
    return await orchestrator.steer_active_turn(req, ws_hub.broadcast)


@app.post("/api/turns/permission")
async def reply_turn_permission(req: PermissionReplyRequest) -> Dict[str, Any]:
    """Reply to an interactive Agent permission approval request."""
    return await orchestrator.resolve_permission(req, ws_hub.broadcast)


@app.get("/api/turns/last-undoable")
async def get_last_undoable_turn() -> Dict[str, Any]:
    return _get_last_undoable_payload()


@app.post("/api/turns/undo-last")
async def undo_last_turn(req: UndoLastTurnRequest) -> Dict[str, Any]:
    session = project_manager.current_session()
    _verify_request_project_root(session, req.project_root)
    try:
        res = await orchestrator.undo_last_turn(
            force=req.force, expected_turn=req.turn_id, expected_seq=req.accept_seq,
            workspace_id=req.workspace_id,
        )
    except TurnStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not res.get("ok"):
        if res.get("conflicts"):
            return {
                "ok": False,
                "conflicts": res["conflicts"],
                "missing_post_hashes": bool(res.get("missing_post_hashes", False)),
                "error": res.get("error", "文件在 Accept 后已被修改，默认拒绝覆盖。"),
            }
        raise HTTPException(status_code=400, detail=res.get("error", "无法撤回"))
    comp = res.get("compile_result")
    if project_manager.is_session_current(session):
        if comp is not None:
            await ws_hub.broadcast("compile_done", comp.model_dump())
        await ws_hub.broadcast("marks_updated", {"reason": "turn_undone", "turn_id": res["undone_turn_id"]})
    return {
        "ok": True,
        "conflicts": [],
        "undone_turn_id": res["undone_turn_id"],
        "user_prompt": res.get("user_prompt", ""),
        "restored_files": res.get("restored_files", []),
        "compile_result": comp.model_dump() if comp is not None else None,
    }


@app.post("/api/turns/{turn_id}/verify-compile", response_model=CompileResult)
async def verify_turn_compile(turn_id: str, req: TurnVerifyCompileRequest) -> CompileResult:
    try:
        return await orchestrator.verify_turn_compile(turn_id, file_overrides=req.file_overrides)
    except TurnStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- Persistent Short Chat Sessions ---

@app.get("/api/sessions")
async def list_chat_sessions() -> List[Dict[str, Any]]:
    project_manager.ensure_open()
    assert project_manager.db is not None
    return project_manager.db.list_sessions()


def _chat_workspace(workspace_id: str):
    session = project_manager.current_session()
    if workspace_id and workspace_id != session.workspace_id:
        raise HTTPException(status_code=409, detail="工程已切换，已停止会话操作。")
    return session


@app.post("/api/sessions")
async def save_chat_session(req: ChatSessionSaveRequest) -> Dict[str, Any]:
    saved = _chat_workspace(req.workspace_id).db.upsert_session(
        session_id=req.session_id,
        title=req.title,
        provider=req.provider,
        model=req.model,
        messages=req.messages,
    )
    return {"ok": True, "session": saved}


@app.get("/api/sessions/{session_id}")
async def get_chat_session(session_id: str, workspace_id: str = "") -> Dict[str, Any]:
    sess = _chat_workspace(workspace_id).db.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    return sess


@app.delete("/api/sessions/{session_id}")
async def delete_chat_session(session_id: str, workspace_id: str = "") -> Dict[str, Any]:
    session = _chat_workspace(workspace_id)
    orchestrator.clear_session_permissions(session_id)
    await provider_registry.close_session(session_id)
    if not project_manager.is_session_current(session):
        raise HTTPException(status_code=409, detail="工程已切换，已停止会话操作。")
    access_file(settings_store.path.parent, session.config.root_dir, session_id).unlink(missing_ok=True)
    deleted = session.db.delete_session(session_id)
    return {"ok": deleted}


@app.post("/api/sessions/{session_id}/reset-provider")
async def reset_chat_session_provider(
    session_id: str,
    req: ChatSessionResetRequest | None = None,
) -> Dict[str, Any]:
    """Close warm provider session, clear provider_session_id, and optionally persist truncated branch messages."""
    session = project_manager.current_session()
    orchestrator.clear_session_permissions(session_id)
    await provider_registry.close_session(session_id)
    if not project_manager.is_session_current(session):
        raise HTTPException(status_code=409, detail="工程已切换，已停止会话操作。")
    updated = session.db.reset_session_provider(
        session_id,
        messages=req.messages if req else None,
        title=req.title if req else None,
        provider=req.provider if req else None,
        model=req.model if req else None,
    )
    return {"ok": True, "session_id": session_id, "provider_reset": True, "session": updated}


@app.get("/api/turns/{turn_id}/diff", response_model=TurnDiffResponse)
async def get_turn_diff(turn_id: str) -> TurnDiffResponse:
    try:
        return orchestrator.get_turn_diff(turn_id)
    except TurnStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/turns/{turn_id}/accept", response_model=TurnAcceptResponse)
async def accept_turn(turn_id: str, req: TurnAcceptRequest | None = None) -> TurnAcceptResponse:
    try:
        start_epoch = project_manager.project_epoch
        res = await orchestrator.accept_turn(
            turn_id,
            accepted_files=req.accepted_files if req else None,
            file_overrides=req.file_overrides if req else None,
            force=bool(req.force) if req else False,
        )
        if res["ok"] and project_manager.project_epoch == start_epoch:
            if res.get("compile_result"):
                await ws_hub.broadcast("compile_done", res["compile_result"].model_dump())
            if not res.get("partial"):
                await ws_hub.broadcast("turn_resolved", {"turn_id": turn_id, "status": "accepted"})
            await ws_hub.broadcast("marks_updated", {"reason": "turn_accepted", "turn_id": turn_id})
        return TurnAcceptResponse(**res)
    except TurnStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/turns/{turn_id}/reject")
async def reject_turn(turn_id: str) -> Dict[str, Any]:
    try:
        res = await orchestrator.reject_turn(turn_id)
        await ws_hub.broadcast("turn_resolved", {"turn_id": turn_id, "status": res.get("status", "rejected")})
        await ws_hub.broadcast("marks_updated", {"reason": "turn_rejected", "turn_id": turn_id})
        return res
    except TurnStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# --- WebSocket Real-time Channel ---

@app.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    if not _is_allowed_origin(ws.headers.get("origin")):
        await ws.close(code=1008)
        return
    await ws_hub.connect(ws)
    try:
        while True:
            raw_text = await ws.receive_text()
            try:
                msg = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            action = msg.get("action")
            data = msg.get("payload") or {}
            request_id = str(data.get("request_id") or "") if isinstance(data, dict) else ""
            if msg.get("workspace_id") and msg["workspace_id"] != project_manager.current_session().workspace_id:
                await ws_hub.send(ws, "error", {"message": "工程已切换，请重新打开工程。", "request_id": request_id})
                continue

            if action in ("agent_turn", "turn_receipt"):
                try:
                    session = project_manager.current_session()
                    req = AgentTurnRequest(**data)
                    key = (session.workspace_id, req.session_id or "", request_id)
                    if request_id and (key in _turn_receipts or action == "turn_receipt"):
                        await ws_hub.send(ws, "turn_admitted", {
                            "request_id": request_id, "turn_id": _turn_receipts.get(key, ""),
                            "workspace_id": session.workspace_id,
                        })
                        continue
                    if action != "agent_turn":
                        continue
                    if req.permission_mode == "full-access" and not has_full_access(
                        settings_store.path.parent, session.config.root_dir, req.session_id or "", data.get("access_token")
                    ):
                        raise TurnStateError("Full access 授权无效，请重新确认或切回智能审批。")
                    if data.get("branch") is not None:
                        handle = await orchestrator.start_branch_task(
                            req, ChatSessionResetRequest(**data["branch"]),
                            str(data.get("discard_id") or ""), ws_hub.broadcast,
                        )
                    else:
                        if request_id:
                            provider_registry.get(req.provider)
                            orchestrator._collect_turn_images_split(req, [], session.config.root_dir)
                        handle = orchestrator.start_turn_task(req, ws_hub.broadcast)
                    _active_project_tasks.add(handle.task)
                    handle.task.add_done_callback(_active_project_tasks.discard)
                    if request_id:
                        _turn_receipts[key] = handle.turn_id
                        if len(_turn_receipts) > 512:
                            _turn_receipts.pop(next(iter(_turn_receipts)))
                        await ws_hub.send(ws, "turn_admitted", {
                            "request_id": request_id, "turn_id": handle.turn_id, "workspace_id": session.workspace_id,
                        })
                except Exception as exc:
                    message = str(exc) if isinstance(exc, TurnStateError) else "启动失败，请检查会话和模型设置。"
                    await ws_hub.send(ws, "error", {"message": message, "request_id": request_id})

            elif action == "agent_steer":
                req = TurnSteerRequest(**msg.get("payload", {}))
                res = await orchestrator.steer_active_turn(req, ws_hub.broadcast)
                if not res.get("ok"):
                    await ws_hub.send(ws, "error", {"message": res.get("error") or "实时引导失败"})

            elif action == "agent_permission_reply":
                req = PermissionReplyRequest(**msg.get("payload", {}))
                res = await orchestrator.resolve_permission(req, ws_hub.broadcast)
                if not res.get("ok"):
                    await ws_hub.send(ws, "error", {"message": res.get("error") or "权限审批回复失败"})

            elif action == "agent_interrupt":
                payload = msg.get("payload") or {}
                req_tid = payload.get("turn_id") if isinstance(payload, dict) else None
                await orchestrator.cancel_active_turn(turn_id=req_tid, emit=ws_hub.broadcast)

            elif action == "ping":
                await ws_hub.send(ws, "pong", {})
    except WebSocketDisconnect:
        pass
    finally:
        ws_hub.disconnect(ws)


# Serve built frontend automatically when available (works in both source and PyInstaller packaged modes)
_FRONTEND_DIST = (get_bundle_root() / "frontend" / "dist").resolve()
if _FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIST), html=True), name="frontend")
