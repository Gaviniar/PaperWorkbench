"""Orchestrates staging-isolated agent turns, /check static+Agent review, verify-compile, and Undo."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import (
    AgentTurnRequest,
    CompileResult,
    FileDiffItem,
    McpProposeEditRequest,
    McpProposeEditResponse,
    TurnDiffResponse,
)
from app.services.agents.base import EventCallback, ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.marks import collect_mark_image_paths, compose_batch_marks_checklist, reanchor_open_marks
from app.services.paper_checker import run_static_paper_checks
from app.services.project import ProjectManager, WorkspaceSession, atomic_write_text, sha256_file
from app.services import file_transaction as tx
from app.services.staging import (
    planned_targets,
    build_candidate_tree_snapshot,
    compile_staging,
    compute_dir_tree_hash,
    compute_staging_diffs,
    make_file_diff_item,
    prepare_candidate_staging,
    prepare_staging,
    safe_discard_staging,
    validate_staging_dir,
)


def _sync_staging_file(staged_path: Path, content: Optional[str]) -> None:
    """Write or remove a single file inside staging_dir (isolated helper for atomic rollback & testing)."""
    if content is None:
        if staged_path.exists():
            staged_path.unlink()
    else:
        atomic_write_text(staged_path, content)


@dataclass
class RunningTurnHandle:
    """Project-level handle tracking a live background Agent turn across WebSocket reconnects/tabs."""

    turn_id: str
    provider_id: str
    project_key: str
    project_root: Path
    session: WorkspaceSession
    task: asyncio.Task[Any]
    cancelling: bool = False


class TurnStateError(ValueError):
    """Raised when an operation is attempted on a turn that is not in pending_review or whose staging expired."""

_CHECK_FINDINGS_BLOCK_RE = re.compile(r"```pw-check-findings\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_agent_check_findings(reply_text: str) -> List[Dict[str, Any]]:
    """Parse structured JSON findings emitted inside a ```pw-check-findings``` fence."""
    m = _CHECK_FINDINGS_BLOCK_RE.search(reply_text or "")
    if not m:
        return []
    raw = m.group(1).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    items = parsed if isinstance(parsed, list) else parsed.get("findings") or []
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        detail = str(item.get("detail") or "").strip()
        if not title and not detail:
            continue
        sev = str(item.get("severity") or "warning").lower()
        if sev not in ("error", "warning", "info"):
            sev = "warning"
        s_line = max(1, int(item.get("start_line") or item.get("line") or 1))
        e_line = max(s_line, int(item.get("end_line") or s_line))
        out.append(
            {
                "id": f"agent_{idx}_{uuid.uuid4().hex[:6]}",
                "source": "agent",
                "severity": sev,
                "category": str(item.get("category") or "consistency"),
                "title": title or "语义一致性问题",
                "detail": detail,
                "file": str(item.get("file") or ""),
                "start_line": s_line,
                "end_line": e_line,
                "suggested_instruction": str(
                    item.get("suggested_instruction") or f"核查并修复：{title} — {detail}"
                ),
            }
        )
    return out


def _compose_agent_prompt(
    req: AgentTurnRequest,
    paper_summary: str,
    marks_checklist: str = "",
    global_rules: str = "",
    reply_language: str = "zh",
    diagnostics_note: str = "",
    session_history: str = "",
    attached_images: Optional[Sequence[Tuple[int, Path]]] = None,
) -> str:
    reply_lang_instruction = {
        "zh": "Respond and summarize your changes in concise Simplified Chinese.",
        "en": "Respond and summarize your changes in concise academic English.",
        "auto": "Respond in the same language as the user's instruction.",
    }.get(reply_language, "Respond and summarize your changes in concise Simplified Chinese.")

    # Objective hard redlines are always enforced; subjective style lives strictly in PAPER_SUMMARY.md
    lines: List[str] = [
        "You are assisting with a scientific LaTeX paper inside Paper Workbench.",
        "Mandatory objective guardrails (NEVER violate):",
        "- NEVER fabricate, guess, or invent .bib citations or bibliographic entries.",
        "- NEVER alter measured experimental numbers, benchmark tables, or statistical claims unless the user explicitly provides new data.",
        "- NEVER rename, delete, or break existing \\label{...} anchors or custom LaTeX macros.",
        "- Keep scope strictly focused on the requested region; do NOT run latexmk/pdflatex yourself unless needed (the workbench compiles automatically).",
        f"- {reply_lang_instruction}",
    ]
    if req.mode == "ask":
        lines.append("- MODE = ASK (READ-ONLY): Do NOT modify any files. Answer concisely.")
    else:
        lines.append(
            "- MODE = EDIT: Apply ALL requested revisions directly to the target .tex/.bib file(s) in this staging workspace, then summarize what you changed per item."
        )

    if global_rules.strip():
        lines.append(f"\n[User Global Objective Rules]\n{global_rules.strip()[:2000]}")

    if paper_summary.strip():
        lines.append(f"\n[Project Style & Conventions (PAPER_SUMMARY.md)]\n{paper_summary.strip()[:2000]}")

    if session_history.strip():
        lines.append(f"\n{session_history.strip()}")

    if diagnostics_note.strip():
        lines.append(f"\n[Latest Build & Static Diagnostics]\n{diagnostics_note.strip()[:2500]}")

    if marks_checklist:
        lines.append(f"\n{marks_checklist}")

    if attached_images:
        img_lines = [
            "[Attached Visual Screenshots of Cropped Figures/Tables/Equations]",
            "Inspect these local PNG crops to verify visual details, axes, legends, or equations:",
        ]
        for mark_no, img_path in attached_images:
            prefix = f"Mark #{mark_no}" if mark_no > 0 else "Selection"
            img_lines.append(f"- {prefix}: `{img_path}`")
        lines.append("\n" + "\n".join(img_lines))

    if req.context:
        ctx = req.context
        lines.append(
            f"\n[Focused Selection ({ctx.source})]\n"
            f"File: {ctx.file}\n"
            f"Lines: {ctx.start_line}-{ctx.end_line}\n"
            f"Selected snippet: {ctx.selected_text[:600]}\n"
            f"Target LaTeX:\n```latex\n{ctx.raw_tex[:2500]}\n```"
        )
        if ctx.surrounding_tex and ctx.surrounding_tex != ctx.raw_tex:
            lines.append(f"Surrounding context:\n```latex\n{ctx.surrounding_tex[:3000]}\n```")

    if req.prompt.strip():
        header = "[Global Additional Instruction]" if marks_checklist else "[User Instruction]"
        lines.append(f"\n{header}\n{req.prompt.strip()}")
    elif marks_checklist:
        lines.append("\n[User Instruction]\nComplete every item in the Batch Revision Checklist above.")
    return "\n".join(lines)


def _compose_check_prompt(
    focus: str,
    static_report: Dict[str, Any],
    paper_summary: str,
    target_snippet: str,
    global_rules: str,
    reply_language: str,
) -> str:
    reply_lang_instruction = {
        "zh": "Explain findings in concise Simplified Chinese.",
        "en": "Explain findings in concise academic English.",
        "auto": "Respond in the user's language.",
    }.get(reply_language, "Explain findings in concise Simplified Chinese.")

    static_lines = []
    for f in static_report.get("findings", [])[:20]:
        loc = f"{f['file']}:{f['start_line']}" if f.get("file") else "project"
        static_lines.append(f"- [{f['severity']}/{f['category']}] {loc}: {f['title']} — {f['detail']}")
    static_block = "\n".join(static_lines) if static_lines else "(None detected — all static checks passed.)"

    lines = [
        "MODE = READ-ONLY CONSISTENCY REVIEW (/check). Do NOT modify any files.",
        "Mandatory objective guardrails:",
        "- Focus strictly on objective technical/logical issues: inconsistent mathematical symbols or dimensions, contradictions between prose numbers and tables/equations, derivation skips, or unsupported claims.",
        "- Do NOT repeat the deterministic static issues already listed below.",
        f"- {reply_lang_instruction}",
        "\n[Deterministic Static Scan Already Completed (0 tokens)]",
        static_block,
    ]
    if global_rules.strip():
        lines.append(f"\n[User Global Rules]\n{global_rules.strip()[:1200]}")
    if paper_summary.strip():
        lines.append(f"\n[Project Style & Symbol Conventions (PAPER_SUMMARY.md)]\n{paper_summary.strip()[:1600]}")
    if focus:
        lines.append(f"\n[User Requested Review Focus]\n{focus}")
    if target_snippet:
        lines.append(f"\n[Target LaTeX Source With Line Numbers]\n```latex\n{target_snippet[:9000]}\n```")

    lines.append(
        "\nOutput format:\n"
        "1. First give a brief 2-4 line summary of your deep consistency audit.\n"
        "2. Then emit a single fenced block labeled `pw-check-findings` containing a JSON array of objective issues found (emit `[]` if none):\n"
        "```pw-check-findings\n"
        "[\n"
        "  {\n"
        '    "severity": "error | warning | info",\n'
        '    "category": "math_symbol | numeric_mismatch | derivation | logic",\n'
        '    "title": "Short issue title",\n'
        '    "detail": "Precise evidence citing line numbers or values",\n'
        '    "file": "relative/file.tex",\n'
        '    "start_line": 42,\n'
        '    "end_line": 45,\n'
        '    "suggested_instruction": "Actionable edit instruction if turned into a Mark"\n'
        "  }\n"
        "]\n"
        "```"
    )
    return "\n".join(lines)


class AgentOrchestrator:
    """Runs turns in isolated staging copies, manages global active turns, WAL Accept, and Undo."""

    def __init__(self, project: ProjectManager, registry: ProviderRegistry) -> None:
        self.project = project
        self.registry = registry
        self._active_turns: Dict[str, RunningTurnHandle] = {}

    @staticmethod
    def _project_key(root_dir: Path) -> str:
        s = str(root_dir.resolve())
        return s.lower() if os.name == "nt" else s

    def get_running_turn_for_project(self, root_dir: Optional[Path] = None) -> Optional[RunningTurnHandle]:
        cfg = self.project.config
        target = root_dir or (cfg.root_dir if cfg else None)
        if target is None:
            return None
        key = self._project_key(target)
        handle = self._active_turns.get(key)
        if handle is not None and handle.task.done():
            self._active_turns.pop(key, None)
            return None
        return handle

    def _register(self, session, turn_id, provider_id, run) -> RunningTurnHandle:
        """Reserve synchronously, before the first await, for both Agent and MCP tasks."""
        key = self._project_key(session.config.root_dir)
        if self.get_running_turn_for_project(session.config.root_dir):
            raise TurnStateError("已有改稿任务正在执行，请等待完成或先点击停止。")

        async def runner():
            if not self.project.is_session_current(session):
                raise asyncio.CancelledError
            try:
                return await run()
            except (Exception, asyncio.CancelledError) as exc:
                status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                if session.db.cas_turn_status(turn_id, ("running",), status):
                    row = session.db.get_turn(turn_id)
                    session.db.transition_turn_marks(turn_id, "open")
                    if row and row["staging_dir"]:
                        safe_discard_staging(session.config.staging_root, turn_id, row["staging_dir"])
                raise

        def release(_):
            if self._active_turns.get(key) is handle:
                self._active_turns.pop(key, None)

        task = asyncio.create_task(runner())
        handle = RunningTurnHandle(turn_id, provider_id, key, session.config.root_dir, session, task)
        self._active_turns[key] = handle
        task.add_done_callback(release)
        return handle

    def start_turn_task(
        self,
        req: AgentTurnRequest,
        emit: EventCallback,
    ) -> RunningTurnHandle:
        """Start an Agent turn registered in the project-global ActiveTurnRegistry (survives WS disconnects)."""
        session = self.project.current_session()
        turn_id = f"turn_{uuid.uuid4().hex[:10]}"
        return self._register(
            session, turn_id, req.provider, lambda: self.execute_turn(req, emit, turn_id_override=turn_id),
        )

    async def cancel_active_turn(
        self,
        *,
        turn_id: Optional[str] = None,
        emit: Optional[EventCallback] = None,
        root_dir: Optional[Path] = None,
        timeout: float = 4.0,
    ) -> Dict[str, Any]:
        """Reliably interrupt & cancel ONLY a genuinely running turn without destroying completed pending_review proposals.

        Invariants:
        1) NEVER touch or delete any turn whose status is already non-'running' (e.g. pending_review/accepting/accepted).
        2) NEVER drop handle from _active_turns or claim cancelled=True before handle.task.done() is truly True.
        """
        session = self.project.current_session()
        target_root = root_dir or session.config.root_dir
        key = self._project_key(target_root)
        handle = self._active_turns.get(key)

        if handle is not None and turn_id and handle.turn_id != turn_id:
            handle = None

        async def _finalize_running_cancel(tid: str, target_db: Any, target_cfg: Any) -> Dict[str, Any]:
            row = target_db.get_turn(tid)
            if row and row.get("status") not in ("running", "cancelled"):
                # Turn already transitioned to pending_review/accepted/etc. before cancel took effect!
                return {
                    "ok": True,
                    "cancelled": False,
                    "already_finished": True,
                    "status": row["status"],
                    "turn_id": tid,
                }
            if row:
                if row.get("staging_dir"):
                    safe_discard_staging(target_cfg.staging_root, tid, row.get("staging_dir"))
                if row.get("status") == "running":
                    target_db.update_turn(tid, status="cancelled", build_status="cancelled")
            target_db.transition_turn_marks(tid, "open")
            if emit is not None:
                await emit("marks_updated", {"reason": "interrupted", "turn_id": tid})
                await emit(
                    "turn_done",
                    {
                        "turn_id": tid,
                        "status": "cancelled",
                        "has_diff": False,
                        "project_root": str(target_cfg.root_dir),
                    },
                )
            return {"ok": True, "cancelled": True, "turn_id": tid}

        if handle is not None:
            cancelled_turn_id = handle.turn_id
            target_db = handle.session.db
            target_cfg = handle.session.config
            row = target_db.get_turn(cancelled_turn_id)
            if row and row["status"] not in ("running", "cancelled"):
                return await _finalize_running_cancel(cancelled_turn_id, target_db, target_cfg)
            if handle.cancelling and not handle.task.done():
                return {"ok": True, "cancelled": False, "cancelling": True, "turn_id": cancelled_turn_id}
            handle.cancelling = True
            # 1. Signal underlying provider subprocess/RPC to interrupt
            try:
                await self.registry.get(handle.provider_id).interrupt(handle.turn_id)
            except Exception:
                pass
            # 2. Cancel the asyncio task and wait up to `timeout` for real termination
            if not handle.task.done():
                handle.task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(handle.task), timeout=timeout)
                except (asyncio.CancelledError, Exception):
                    pass

            # 3. If task STILL hasn't exited after timeout: keep handle registered, force-interrupt again,
            #    attach async finalizer on true exit, and report cancelling=True (NEVER lie cancelled=True!)
            if not handle.task.done():
                try:
                    await self.registry.get(handle.provider_id).interrupt(handle.turn_id)
                except Exception:
                    pass

                def _on_late_done(_t: asyncio.Task[Any]) -> None:
                    cur_h = self._active_turns.get(key)
                    if cur_h is not None and cur_h.turn_id == cancelled_turn_id:
                        self._active_turns.pop(key, None)
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(_finalize_running_cancel(cancelled_turn_id, target_db, target_cfg))
                    except RuntimeError:
                        # Fallback synchronous cleanup if event loop already closed
                        row = target_db.get_turn(cancelled_turn_id)
                        if row and row.get("status") in ("running", "cancelled"):
                            if row.get("staging_dir"):
                                safe_discard_staging(
                                    target_cfg.staging_root, cancelled_turn_id, row.get("staging_dir")
                                )
                            target_db.update_turn(
                                cancelled_turn_id, status="cancelled", build_status="cancelled"
                            )
                            target_db.transition_turn_marks(cancelled_turn_id, "open")

                handle.task.add_done_callback(_on_late_done)
                return {
                    "ok": True,
                    "cancelled": False,
                    "cancelling": True,
                    "turn_id": cancelled_turn_id,
                }

            if self._active_turns.get(key) is handle:
                self._active_turns.pop(key, None)
            return await _finalize_running_cancel(cancelled_turn_id, target_db, target_cfg)

        # No live handle in registry: inspect DB strictly and refuse to touch non-'running' turns!
        target_db = session.db
        target_cfg = session.config
        if turn_id:
            row = target_db.get_turn(turn_id)
            if not row:
                return {"ok": True, "cancelled": False, "turn_id": turn_id}
            if row.get("status") != "running":
                return {
                    "ok": True,
                    "cancelled": False,
                    "already_finished": True,
                    "status": row["status"],
                    "turn_id": turn_id,
                }
            return await _finalize_running_cancel(turn_id, target_db, target_cfg)

        active_row = target_db.get_active_turns().get("running")
        if active_row:
            return await _finalize_running_cancel(active_row["turn_id"], target_db, target_cfg)

        return {"ok": True, "cancelled": False, "turn_id": ""}

    def _check_publish(self, session: WorkspaceSession, tid: str) -> None:
        handle = self.get_running_turn_for_project(session.config.root_dir)
        row = session.db.get_turn(tid)
        if (not self.project.is_session_current(session) or not row or row["status"] != "running"
                or (handle and handle.turn_id == tid and handle.cancelling)):
            raise asyncio.CancelledError

    def _find_blocking_pending_turn(self, session: WorkspaceSession) -> Optional[str]:
        """Return turn_id if an active pending_review/accepting/verifying proposal exists (self-healing expired ones)."""
        active = session.db.get_active_turns()
        pending_row = active.get("pending_review")
        if not pending_row:
            return None
        tid = pending_row["turn_id"]
        valid_dir = validate_staging_dir(session.config.staging_root, tid, pending_row.get("staging_dir"))
        if valid_dir is None or not valid_dir.is_dir():
            session.db.update_turn(tid, status="expired")
            session.db.transition_turn_marks(tid, "open")
            return None
        return tid

    def _build_session_history_context(
        self,
        session_id: Optional[str],
        max_turns: int = 4,
        max_chars: int = 2500,
    ) -> str:
        """Extract up to recent 3-4 turns for same short session (capped at 2500 chars) from chat_sessions / agent_turns."""
        if not session_id or self.project.db is None:
            return ""

        pairs: List[Tuple[str, str]] = []

        # 1. Prefer persisted chat_sessions messages when available
        sess = self.project.db.get_session(session_id)
        if sess and isinstance(sess.get("messages"), list):
            msgs = sess["messages"]
            cur_user = ""
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                txt = str(m.get("text") or "").strip()
                if not txt:
                    continue
                if role == "user":
                    if cur_user:
                        pairs.append((cur_user, ""))
                    cur_user = txt
                elif role == "assistant":
                    pairs.append((cur_user, txt))
                    cur_user = ""
            if cur_user:
                pairs.append((cur_user, ""))

        # 2. Fallback / supplement from agent_turns for immediate multi-turn follow-ups before UI session flush
        if not pairs:
            turn_rows = self.project.db.list_session_turns(session_id, limit=max_turns)
            for row in turn_rows:
                u_txt = str(row.get("user_prompt") or "").strip()
                a_txt = str(row.get("assistant_reply") or "").strip()
                if not a_txt and row.get("diff_summary_json"):
                    try:
                        ds = json.loads(row["diff_summary_json"])
                        if ds.get("files"):
                            a_txt = f"已生成修改提案，涉及文件: {', '.join(ds['files'])}。"
                    except Exception:
                        pass
                if u_txt or a_txt:
                    pairs.append((u_txt, a_txt))

        recent = pairs[-max_turns:]
        if not recent:
            return ""

        header = "[Recent Short-Session History (Use for follow-up continuity only)]"
        entries: List[str] = []
        used = len(header) + 2
        per_field_cap = max(240, (max_chars - used) // max(1, len(recent) * 2))

        for idx, (u_txt, a_txt) in enumerate(recent, start=1):
            parts: List[str] = []
            if u_txt:
                u_clean = u_txt[:per_field_cap] + ("…" if len(u_txt) > per_field_cap else "")
                parts.append(f"Turn {idx} User: {u_clean}")
            if a_txt:
                a_clean = a_txt[:per_field_cap] + ("…" if len(a_txt) > per_field_cap else "")
                parts.append(f"Turn {idx} Assistant: {a_clean}")
            block = "\n".join(parts)
            if used + len(block) + 2 > max_chars:
                remaining = max_chars - used - 2
                if remaining > 60:
                    entries.append(block[:remaining] + "…")
                break
            entries.append(block)
            used += len(block) + 2

        if not entries:
            return ""
        return header + "\n" + "\n\n".join(entries)

    def _collect_turn_images(
        self,
        req: AgentTurnRequest,
        batch_marks: Sequence[Dict[str, Any]],
        root_dir: Path,
    ) -> List[Tuple[int, Path]]:
        """Collect cropped PNG screenshots from batch marks and any active mark overlapping req.context."""
        images = collect_mark_image_paths(batch_marks, root_dir)
        seen = {str(p).lower() for _, p in images}
        if req.context and self.project.db is not None:
            ctx = req.context
            for m in self.project.db.list_marks(status="active"):
                if not m.get("thumbnail_path"):
                    continue
                same_block = bool(ctx.block_id and m.get("block_id") == ctx.block_id)
                overlaps = (
                    m.get("file") == ctx.file
                    and int(m["start_line"]) <= ctx.end_line
                    and int(m["end_line"]) >= ctx.start_line
                )
                if same_block or overlaps:
                    for mno, p in collect_mark_image_paths([m], root_dir):
                        key = str(p).lower()
                        if key not in seen:
                            seen.add(key)
                            images.append((mno, p))
        return images

    @staticmethod
    async def _invoke_adapter_turn(
        adapter: ProviderAdapter,
        *,
        turn_id: str,
        cwd: Path,
        prompt: str,
        model: str,
        effort: str,
        session_id: Optional[str],
        read_only: bool,
        image_paths: Sequence[Path],
        emit: EventCallback,
    ) -> ProviderTurnResult:
        kwargs: Dict[str, Any] = {
            "turn_id": turn_id,
            "cwd": cwd,
            "prompt": prompt,
            "model": model,
            "effort": effort,
            "session_id": session_id,
            "read_only": read_only,
            "emit": emit,
        }
        sig = inspect.signature(adapter.run_turn)
        if "image_paths" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            kwargs["image_paths"] = list(image_paths)
        return await adapter.run_turn(**kwargs)

    def _build_numbered_target_snippet(self, req: AgentTurnRequest) -> str:
        cfg = self.project.ensure_open()
        if req.context and req.context.file:
            try:
                lines = self.project.read_source_file(req.context.file).splitlines()
                s = max(1, req.context.start_line - 20)
                e = min(len(lines), req.context.end_line + 20)
                body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
                return f"% File: {req.context.file} (lines {s}-{e})\n{body}"
            except Exception:
                pass
        # Otherwise assemble concise numbered excerpts of main_tex + included .tex files
        chunks: List[str] = []
        total_chars = 0
        for rel in [cfg.main_tex] + [f for f in self.project.list_source_files() if f.endswith(".tex") and f != cfg.main_tex]:
            if total_chars >= 8500:
                break
            try:
                lines = self.project.read_source_file(rel).splitlines()
            except Exception:
                continue
            numbered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[:220], start=1))
            chunk = f"% === File: {rel} ===\n{numbered}"
            chunks.append(chunk)
            total_chars += len(chunk)
        return "\n\n".join(chunks)

    def _build_key(self, cfg, tree_hash: str) -> str:
        # Changing the document entry point or engine also invalidates verification.
        tool = self.project.settings_store.settings.latex.latexmk_bin or cfg.binaries.latexmk
        payload = json.dumps([tree_hash, cfg.main_tex, cfg.compiler, cfg.shell_escape, tool])
        return hashlib.sha256(payload.encode()).hexdigest()

    async def _compile_proposal(self, staging_dir, cfg, baseline_hashes, latexmk_bin):
        def fingerprint():
            tree_hash = compute_dir_tree_hash(
                staging_dir, baseline_hashes.keys(), orig_root_dir=cfg.root_dir, main_tex=cfg.main_tex,
            )
            return self._build_key(cfg, tree_hash)
        before = fingerprint()
        result = await compile_staging(
            staging_dir, cfg.main_tex, cfg.compiler, latexmk_bin=latexmk_bin,
            orig_root_dir=cfg.root_dir, shell_escape=cfg.shell_escape,
        )
        if result.ok and fingerprint() != before:
            result = result.model_copy(update={"ok": False, "summary_text": "编译输入已变化，请重新验证。"})
        return result, before if result.ok else ""

    async def execute_turn(
        self,
        req: AgentTurnRequest,
        emit: EventCallback,
        *,
        turn_id_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        session = self.project.current_session()
        start_cfg = session.config
        start_db = session.db
        if turn_id_override is None:
            return await self.start_turn_task(req, emit).task
        adapter = self.registry.get(req.provider)

        def _is_stale() -> bool:
            return not self.project.is_session_current(session)

        async def _safe_emit(ev_type: str, payload: Dict[str, Any]) -> None:
            if _is_stale():
                return
            enriched = dict(payload)
            enriched.setdefault("project_root", str(start_cfg.root_dir))
            enriched.setdefault("workspace_id", session.workspace_id)
            await emit(ev_type, enriched)

        turn_id = turn_id_override or f"turn_{uuid.uuid4().hex[:10]}"
        session_id = req.session_id or f"sess_{uuid.uuid4().hex[:8]}"
        batch_marks = start_db.list_marks(mark_ids=req.mark_ids) if req.mark_ids else []
        marks_checklist = compose_batch_marks_checklist(batch_marks, start_cfg.root_dir) if batch_marks else ""
        attached_images = self._collect_turn_images(req, batch_marks, start_cfg.root_dir)
        image_path_list = [p for _, p in attached_images]
        session_history = "" if req.new_session else self._build_session_history_context(req.session_id)
        stripped_prompt = req.prompt.strip()
        is_check_cmd = bool(re.match(r"^/check(?:\s|$)", stripped_prompt, re.IGNORECASE))
        is_fix_cmd = bool(re.match(r"^/fix(?:\s|$)", stripped_prompt, re.IGNORECASE))

        display_prompt = stripped_prompt or (
            f"批量处理 {len(batch_marks)} 条批注 (" + ", ".join(f"#{m['mark_no']}" for m in batch_marks) + ")"
        )

        gs = self.project.settings_store.settings
        global_rules = gs.commands.global_rules
        reply_lang = gs.general.agent_reply_language
        latexmk_bin = gs.latex.latexmk_bin or start_cfg.binaries.latexmk

        staging_dir: Optional[Path] = None
        baseline_hashes: Dict[str, str] = {}
        turn_created = False

        async def _emit_fresh_quota() -> None:
            if _is_stale():
                return
            try:
                q = await adapter.get_quota(force_refresh=True)
                await _safe_emit("quota_updated", q.model_dump())
            except Exception:
                pass

        def _cleanup_aborted_turn(final_status: str = "cancelled") -> None:
            if turn_created and not start_db.cas_turn_status(turn_id, ("running",), final_status):
                return
            snap_diffs: List[Dict[str, Any]] = []
            if staging_dir is not None and staging_dir.exists():
                try:
                    snap_diffs = [
                        d.model_dump()
                        for d in compute_staging_diffs(start_cfg.root_dir, staging_dir, baseline_hashes)
                    ]
                except Exception:
                    snap_diffs = []
                safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
            if turn_created:
                start_db.update_turn(
                    turn_id,
                    status=final_status,
                    build_status=final_status,
                    diffs=snap_diffs,
                )
                start_db.transition_turn_marks(turn_id, "open")

        try:
            # --- Special Flow: /check (Zero-token deterministic scan + Read-only Agent consistency audit) ---
            if is_check_cmd:
                focus = re.sub(r"^/check\s*", "", stripped_prompt, flags=re.IGNORECASE).strip()
                start_db.create_turn(
                    turn_id=turn_id,
                    session_id=session_id,
                    provider=req.provider,
                    model=req.model,
                    user_prompt=display_prompt,
                    context_obj=req.context.model_dump() if req.context else {},
                    staging_dir="",
                    baseline_hashes={},
                )
                turn_created = True
                await _safe_emit("turn_started", {"turn_id": turn_id, "provider": req.provider, "mode": "ask"})
                await _safe_emit(
                    "tool_call",
                    {
                        "name": "static_paper_check",
                        "detail": "执行零 Token 确定性静态扫描（cite/ref/label/孤立图表/缩写/Overfull/页数）...",
                    },
                )

                static_report = run_static_paper_checks(
                    start_cfg.root_dir,
                    last_compile=self.project.last_compile,
                    page_limit=start_cfg.page_limit,
                )
                static_findings = static_report["findings"]
                await _safe_emit(
                    "tool_result",
                    {
                        "name": "static_paper_check",
                        "status": "done",
                        "detail": f"静态扫描发现 {len(static_findings)} 项（{static_report['counts']['errors']} 错误 / {static_report['counts']['warnings']} 警告）",
                    },
                )
                await _safe_emit(
                    "check_findings",
                    {"turn_id": turn_id, "stage": "static", "findings": static_findings},
                )

                target_snippet = self._build_numbered_target_snippet(req)
                check_prompt = _compose_check_prompt(
                    focus=focus,
                    static_report=static_report,
                    paper_summary=self.project.read_summary(),
                    target_snippet=target_snippet,
                    global_rules=global_rules,
                    reply_language=reply_lang,
                )
                result = await adapter.run_turn(
                    turn_id=turn_id,
                    cwd=start_cfg.root_dir,
                    prompt=check_prompt,
                    model=req.model,
                    effort=req.effort,
                    session_id=None if req.new_session else req.session_id,
                    read_only=True,
                    emit=_safe_emit,
                )
                if _is_stale():
                    _cleanup_aborted_turn("cancelled")
                    return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}
                if not result.ok:
                    start_db.update_turn(turn_id, status="failed", build_status="skipped")
                    await _safe_emit("error", {"turn_id": turn_id, "message": result.error or "核查执行失败"})
                    await _safe_emit("turn_done", {"turn_id": turn_id, "status": "failed", "has_diff": False})
                    return {"turn_id": turn_id, "status": "failed", "error": result.error}

                agent_findings = _extract_agent_check_findings(result.final_message)
                merged_findings = static_findings + agent_findings
                await _safe_emit(
                    "check_findings",
                    {"turn_id": turn_id, "stage": "complete", "findings": merged_findings},
                )
                start_db.update_turn(
                    turn_id,
                    status="completed",
                    build_status="unchanged",
                    assistant_reply=result.final_message,
                )
                await _emit_fresh_quota()
                await _safe_emit(
                    "turn_done",
                    {
                        "turn_id": turn_id,
                        "status": "completed",
                        "has_diff": False,
                        "final_message": result.final_message,
                    },
                )
                return {"turn_id": turn_id, "status": "completed", "has_diff": False}

            # --- Read-only Ask mode (zero staging copy) ---
            if req.mode == "ask":
                start_db.create_turn(
                    turn_id=turn_id,
                    session_id=session_id,
                    provider=req.provider,
                    model=req.model,
                    user_prompt=display_prompt,
                    context_obj=req.context.model_dump() if req.context else {},
                    staging_dir="",
                    baseline_hashes={},
                )
                turn_created = True
                await _safe_emit("turn_started", {"turn_id": turn_id, "provider": req.provider, "mode": req.mode})
                prompt = _compose_agent_prompt(
                    req,
                    self.project.read_summary(),
                    marks_checklist,
                    global_rules,
                    reply_lang,
                    session_history=session_history,
                    attached_images=attached_images,
                )
                result = await self._invoke_adapter_turn(
                    adapter,
                    turn_id=turn_id,
                    cwd=start_cfg.root_dir,
                    prompt=prompt,
                    model=req.model,
                    effort=req.effort,
                    session_id=None if req.new_session else req.session_id,
                    read_only=True,
                    image_paths=image_path_list,
                    emit=_safe_emit,
                )
                if _is_stale():
                    _cleanup_aborted_turn("cancelled")
                    return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}
                if not result.ok:
                    start_db.update_turn(turn_id, status="failed", build_status="skipped")
                    await _safe_emit("error", {"turn_id": turn_id, "message": result.error or "Agent execution failed"})
                    await _safe_emit("turn_done", {"turn_id": turn_id, "status": "failed", "has_diff": False})
                    return {"turn_id": turn_id, "status": "failed", "error": result.error}

                start_db.update_turn(
                    turn_id,
                    status="completed",
                    build_status="unchanged",
                    assistant_reply=result.final_message,
                )
                await _emit_fresh_quota()
                await _safe_emit(
                    "turn_done",
                    {
                        "turn_id": turn_id,
                        "status": "completed",
                        "has_diff": False,
                        "final_message": result.final_message,
                    },
                )
                return {"turn_id": turn_id, "status": "completed", "has_diff": False}

            # --- Edit mode: single-pending-proposal guard + lightweight text-only staging copy ---
            blocking_tid = self._find_blocking_pending_turn(session)
            if blocking_tid:
                msg = (
                    f"当前已有待审阅的改稿 Diff（{blocking_tid}）尚未处理，"
                    "请先接受或放弃后再发起新一轮改稿。"
                )
                await _safe_emit("error", {"turn_id": turn_id, "message": msg})
                await _safe_emit("turn_done", {"turn_id": turn_id, "status": "failed", "has_diff": False})
                return {"turn_id": turn_id, "status": "blocked_pending_review", "has_diff": False, "error": msg}

            diagnostics_note = ""
            if is_fix_cmd or "Overfull" in stripped_prompt or "编译" in stripped_prompt:
                static_rep = run_static_paper_checks(
                    start_cfg.root_dir,
                    last_compile=self.project.last_compile,
                    page_limit=start_cfg.page_limit,
                )
                diag_parts: List[str] = []
                if self.project.last_compile:
                    diag_parts.append(self.project.last_compile.summary_text)
                for f in static_rep["findings"][:15]:
                    if f["category"] in ("compile_error", "undefined_cite", "undefined_ref", "duplicate_label", "overfull"):
                        diag_parts.append(f"- [{f['category']}] {f['file']}:{f['start_line']}: {f['title']} — {f['detail']}")
                diagnostics_note = "\n".join(diag_parts)

            staging_dir, baseline_hashes = prepare_staging(start_cfg.root_dir, start_cfg.staging_root, turn_id)
            start_db.create_turn(
                turn_id=turn_id,
                session_id=session_id,
                provider=req.provider,
                model=req.model,
                user_prompt=display_prompt,
                context_obj=req.context.model_dump() if req.context else {},
                staging_dir=str(staging_dir),
                baseline_hashes=baseline_hashes,
            )
            turn_created = True
            if batch_marks:
                start_db.bind_marks_to_turn([m["id"] for m in batch_marks], turn_id, "in_review")
                await _safe_emit("marks_updated", {"reason": "bound_in_review", "turn_id": turn_id})

            await _safe_emit("turn_started", {"turn_id": turn_id, "provider": req.provider, "mode": req.mode})

            prompt = _compose_agent_prompt(
                req,
                self.project.read_summary(),
                marks_checklist,
                global_rules,
                reply_lang,
                diagnostics_note=diagnostics_note,
                session_history=session_history,
                attached_images=attached_images,
            )
            result = await self._invoke_adapter_turn(
                adapter,
                turn_id=turn_id,
                cwd=staging_dir,
                prompt=prompt,
                model=req.model,
                effort=req.effort,
                session_id=None if req.new_session else req.session_id,
                read_only=False,
                image_paths=image_path_list,
                emit=_safe_emit,
            )

            if _is_stale():
                _cleanup_aborted_turn("cancelled")
                return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}

            if not result.ok:
                safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
                if batch_marks:
                    start_db.transition_turn_marks(turn_id, "open")
                    await _safe_emit("marks_updated", {"reason": "reverted_failed", "turn_id": turn_id})
                start_db.update_turn(turn_id, status="failed", build_status="skipped")
                await _safe_emit("error", {"turn_id": turn_id, "message": result.error or "Agent execution failed"})
                await _safe_emit("turn_done", {"turn_id": turn_id, "status": "failed", "has_diff": False})
                return {"turn_id": turn_id, "status": "failed", "error": result.error}

            diffs: List[FileDiffItem] = compute_staging_diffs(start_cfg.root_dir, staging_dir, baseline_hashes)

            if not diffs:
                safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
                if batch_marks:
                    start_db.transition_turn_marks(turn_id, "open")
                    await _safe_emit("marks_updated", {"reason": "reverted_no_diff", "turn_id": turn_id})
                start_db.update_turn(
                    turn_id,
                    status="completed",
                    build_status="unchanged",
                    diffs=[],
                    assistant_reply=result.final_message,
                )
                await _emit_fresh_quota()
                await _safe_emit(
                    "turn_done",
                    {
                        "turn_id": turn_id,
                        "status": "completed",
                        "has_diff": False,
                        "final_message": result.final_message,
                    },
                )
                return {"turn_id": turn_id, "status": "completed", "has_diff": False}

            await _safe_emit("tool_call", {"name": "staging_compile", "detail": f"正在 staging 副本中验证编译 ({start_cfg.main_tex})..."})
            comp, verified_hash = await self._compile_proposal(staging_dir, start_cfg, baseline_hashes, latexmk_bin)

            if _is_stale():
                _cleanup_aborted_turn("cancelled")
                return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}

            if not comp.ok:
                await _safe_emit("tool_result", {"name": "staging_compile", "status": "error", "detail": comp.summary_text})
                repair_prompt = (
                    "The LaTeX compilation of your revision in this staging directory failed.\n"
                    f"Trimmed compiler diagnostics:\n{comp.summary_text}\n\n"
                    "Please fix ONLY the compilation error(s) in the staging files and concisely explain the fix."
                )
                await _safe_emit("tool_call", {"name": "auto_repair", "detail": "已回传裁剪日志，Agent 正在 staging 内自动修复编译错误..."})
                await adapter.run_turn(
                    turn_id=f"{turn_id}_fix",
                    cwd=staging_dir,
                    prompt=repair_prompt,
                    model=req.model,
                    effort=req.effort,
                    read_only=False,
                    emit=_safe_emit,
                )
                if _is_stale():
                    _cleanup_aborted_turn("cancelled")
                    return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}
                comp, verified_hash = await self._compile_proposal(staging_dir, start_cfg, baseline_hashes, latexmk_bin)
                if _is_stale():
                    _cleanup_aborted_turn("cancelled")
                    return {"turn_id": turn_id, "status": "cancelled", "has_diff": False, "stale": True}
                diffs = compute_staging_diffs(start_cfg.root_dir, staging_dir, baseline_hashes)

            await _emit_fresh_quota()

            build_status = "ok" if comp.ok else "error"
            await _safe_emit(
                "tool_result",
                {"name": "staging_compile", "status": build_status, "detail": comp.summary_text},
            )

            total_added = sum(d.added_lines for d in diffs)
            total_removed = sum(d.removed_lines for d in diffs)
            file_stats = [
                {"file": d.file, "status": d.status, "added": d.added_lines, "removed": d.removed_lines}
                for d in diffs
            ]
            diff_summary = {
                "files": [d.file for d in diffs],
                "file_stats": file_stats,
                "added_lines": total_added,
                "removed_lines": total_removed,
                "build_summary": comp.summary_text,
                "page_count": comp.page_count,
            }
            self._check_publish(session, turn_id)
            start_db.update_turn(
                turn_id,
                status="pending_review",
                build_status=build_status,
                diff_summary=diff_summary,
                diffs=[d.model_dump() for d in diffs],
                verified_tree_hash=verified_hash,
                assistant_reply=result.final_message,
            )

            await _safe_emit(
                "diff_ready",
                {
                    "turn_id": turn_id,
                    "build_status": build_status,
                    "build_summary": comp.summary_text,
                    "file_count": len(diffs),
                    "files": [d.file for d in diffs],
                    "file_stats": file_stats,
                    "added_lines": total_added,
                    "removed_lines": total_removed,
                },
            )
            await _safe_emit(
                "turn_done",
                {
                    "turn_id": turn_id,
                    "status": "pending_review",
                    "has_diff": True,
                    "build_status": build_status,
                    "final_message": result.final_message,
                },
            )
            return {"turn_id": turn_id, "status": "pending_review", "has_diff": True}
        except asyncio.CancelledError:
            _cleanup_aborted_turn("cancelled")
            raise

    def _require_pending_staging(
        self,
        session: WorkspaceSession,
        turn_id: str,
        *,
        expected_status: str = "pending_review",
    ) -> Tuple[Dict[str, Any], Path, Dict[str, str]]:
        """Validate turn exists in session.db, status matches expected_status, and staging_dir is valid."""
        cfg = session.config
        db = session.db
        if not self.project.is_session_current(session):
            raise TurnStateError("工程已切换，请重新查看提案。")
        row = db.get_turn(turn_id)
        if not row:
            raise KeyError(f"Turn not found: {turn_id}")
        if row["status"] != expected_status:
            raise TurnStateError(
                f"Turn {turn_id} 状态为 '{row['status']}'（期望 '{expected_status}'），已拒绝并发或重复操作。"
            )
        staging_dir = validate_staging_dir(cfg.staging_root, turn_id, row.get("staging_dir"))
        if staging_dir is None or not staging_dir.is_dir():
            db.update_turn(turn_id, status="expired")
            db.transition_turn_marks(turn_id, "open")
            raise TurnStateError(
                f"Turn {turn_id} 的 Staging 副本已丢失或过期，已将状态标记为 expired 并拒绝写回。"
            )
        baseline_hashes = json.loads(row.get("baseline_hashes_json") or "{}")
        return row, staging_dir, baseline_hashes

    def get_turn_diff(self, turn_id: str) -> TurnDiffResponse:
        session = self.project.current_session()
        cfg = session.config
        db = session.db
        row = db.get_turn(turn_id)
        if not row:
            raise KeyError(f"Turn not found: {turn_id}")

        diff_summary = json.loads(row.get("diff_summary_json") or "{}")
        status = row["status"]

        # Only compute live diffs when turn is actively pending_review (or in-flight transition) AND staging_dir exists
        if status in ("pending_review", "accepting", "verifying"):
            staging_dir = validate_staging_dir(cfg.staging_root, turn_id, row.get("staging_dir"))
            if staging_dir is None or not staging_dir.is_dir():
                db.update_turn(turn_id, status="expired")
                db.transition_turn_marks(turn_id, "open")
                raise TurnStateError(
                    f"Staging workspace missing or invalid for pending turn {turn_id}; marked expired."
                )
            baseline_hashes = json.loads(row.get("baseline_hashes_json") or "{}")
            files = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
            return TurnDiffResponse(
                turn_id=turn_id,
                status=status,
                build_status=row["build_status"],
                build_summary=diff_summary.get("build_summary", ""),
                files=files,
            )

        # Closed turns ALWAYS return their persisted read-only snapshot (never fabricate deleted diffs!)
        raw_diffs = json.loads(row.get("diffs_json") or "[]")
        files: List[FileDiffItem] = []
        for item in raw_diffs:
            try:
                files.append(FileDiffItem.model_validate(item))
            except Exception:
                continue
        return TurnDiffResponse(
            turn_id=turn_id,
            status=status,
            build_status=row["build_status"],
            build_summary=diff_summary.get("build_summary", ""),
            files=files,
        )

    @staticmethod
    def _validate_overrides(row, diffs, overrides):
        # A verification can temporarily remove a diff by restoring the original.
        # Keep its review scope until the user closes the proposal.
        summary = json.loads(row.get("diff_summary_json") or "{}")
        allowed = set(summary.get("files", [])) | {d.file for d in diffs}
        if set(overrides) - allowed:
            raise TurnStateError("微调文件不属于当前待审阅范围，请刷新差异后重试。")

    async def verify_turn_compile(
        self,
        turn_id: str,
        file_overrides: Optional[Dict[str, str]] = None,
    ) -> CompileResult:
        """Apply user's manual Diff tweaks and compile-verify the exact merged candidate tree (`root_dir` + diffs)."""
        session = self.project.current_session()
        cfg = session.config
        db = session.db
        file_overrides = file_overrides or {}

        candidate_id = ""
        candidate_dir: Optional[Path] = None

        async with session.write_lock:
            row, staging_dir, baseline_hashes = self._require_pending_staging(session, turn_id)
            self._validate_overrides(row, compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes), file_overrides)
            if not db.cas_turn_status(turn_id, ("pending_review",), "verifying"):
                raise TurnStateError(f"Turn {turn_id} 正在执行其他操作，无法并发验证编译。")

        # Immediate try/finally guarantees 'verifying' can NEVER leak on any exception
        try:
            async with session.write_lock:
                for rel, content in file_overrides.items():
                    clean_rel = rel.replace("\\", "/")
                    target = (staging_dir / clean_rel).resolve()
                    if staging_dir != target and staging_dir not in target.parents:
                        raise ValueError(f"Path escapes staging workspace: {rel}")
                    atomic_write_text(target, content)

                diffs_all = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                all_targets = planned_targets((d.file for d in diffs_all), None, file_overrides)
                candidate_tree, candidate_tree_hash = build_candidate_tree_snapshot(
                    root_dir=cfg.root_dir,
                    staging_dir=staging_dir,
                    baseline_hashes=baseline_hashes,
                    target_files=all_targets,
                    file_overrides=file_overrides,
                    main_tex=cfg.main_tex,
                )
                candidate_tree_hash = self._build_key(cfg, candidate_tree_hash)
                candidate_id = f"cand_{uuid.uuid4().hex[:10]}"
                candidate_dir = prepare_candidate_staging(
                    root_dir=cfg.root_dir,
                    staging_root=cfg.staging_root,
                    candidate_id=candidate_id,
                    staging_dir=staging_dir,
                    baseline_hashes=baseline_hashes,
                    target_files=all_targets,
                    file_overrides=file_overrides,
                    candidate_tree=candidate_tree,
                )

            latexmk_bin = self.project.settings_store.settings.latex.latexmk_bin or cfg.binaries.latexmk
            comp = await compile_staging(
                candidate_dir,
                cfg.main_tex,
                cfg.compiler,
                latexmk_bin=latexmk_bin,
                orig_root_dir=cfg.root_dir,
                shell_escape=cfg.shell_escape,
            )
            async with session.write_lock:
                if not self.project.is_session_current(session):
                    return comp
                if not staging_dir.is_dir():
                    raise TurnStateError(f"Turn {turn_id} Staging 副本在编译期间丢失。")
                diffs_now = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                _, current_tree_hash = build_candidate_tree_snapshot(
                    root_dir=cfg.root_dir,
                    staging_dir=staging_dir,
                    baseline_hashes=baseline_hashes,
                    target_files=planned_targets((d.file for d in diffs_now), None, file_overrides),
                    file_overrides=file_overrides,
                    main_tex=cfg.main_tex,
                )
                current_tree_hash = self._build_key(cfg, current_tree_hash)
                verified_hash = (
                    candidate_tree_hash if (comp.ok and current_tree_hash == candidate_tree_hash) else ""
                )
                if comp.ok and not verified_hash:
                    comp = comp.model_copy(update={"ok": False, "summary_text": "编译期间依赖发生变化，请重新验证。"})
                latest_row = db.get_turn(turn_id) or row
                diff_summary = json.loads(latest_row.get("diff_summary_json") or "{}")
                diff_summary["build_summary"] = comp.summary_text
                diff_summary["page_count"] = comp.page_count
                db.update_turn(
                    turn_id,
                    status="pending_review",
                    build_status="ok" if comp.ok else "error",
                    diff_summary=diff_summary,
                    diffs=[d.model_dump() for d in diffs_now],
                    verified_tree_hash=verified_hash,
                )
            return comp
        finally:
            if candidate_dir is not None and candidate_id:
                safe_discard_staging(cfg.staging_root, candidate_id, candidate_dir)
            db.cas_turn_status(turn_id, ("verifying",), "pending_review")

    async def accept_turn(
        self,
        turn_id: str,
        *,
        accepted_files: Optional[List[str]] = None,
        file_overrides: Optional[Dict[str, str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """WAL-isolated, single-commit-point, exact-candidate-tree-verified write-back with full rollback."""
        session = self.project.current_session()
        cfg = session.config
        db = session.db
        file_overrides = file_overrides or {}

        candidate_id = ""
        candidate_dir: Optional[Path] = None

        # Phase 1a: Acquire write lock & atomically CAS pending_review -> accepting
        async with session.write_lock:
            row, staging_dir, baseline_hashes = self._require_pending_staging(session, turn_id)
            if not db.cas_turn_status(turn_id, ("pending_review",), "accepting"):
                raise TurnStateError(f"Turn {turn_id} 正在执行其他状态变更，已拒绝并发接受。")

        # Immediate try/finally guarantees 'accepting' NEVER leaks even if candidate prep throws!
        try:
            # Phase 1b: Build exact candidate compile-input snapshot (`root_dir` + subset + overrides + assets)
            async with session.write_lock:
                diff_summary = json.loads(row.get("diff_summary_json") or "{}")
                effective_build_status = row.get("build_status") or ""
                prev_verified_hash = str(row.get("verified_tree_hash") or "")

                diffs_initial = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                self._validate_overrides(row, diffs_initial, file_overrides)
                all_diff_files = {d.file for d in diffs_initial} | set(file_overrides)
                target_files = planned_targets((d.file for d in diffs_initial), accepted_files, file_overrides)
                if not target_files:
                    raise TurnStateError("没有待写回的文件，请刷新或放弃空提案。")
                is_partial_subset = set(target_files) < all_diff_files

                # Validate every override path stays strictly inside staging_dir
                overrides_changed_staging = False
                for rel, content in file_overrides.items():
                    clean_rel = rel.replace("\\", "/")
                    target = (staging_dir / clean_rel).resolve()
                    if staging_dir != target and staging_dir not in target.parents:
                        raise ValueError(f"Path escapes staging workspace: {rel}")
                    current_staged = (
                        target.read_text(encoding="utf-8", errors="ignore") if target.exists() else None
                    )
                    if current_staged != content:
                        overrides_changed_staging = True

                candidate_tree, candidate_tree_hash = build_candidate_tree_snapshot(
                    root_dir=cfg.root_dir,
                    staging_dir=staging_dir,
                    baseline_hashes=baseline_hashes,
                    target_files=target_files,
                    file_overrides=file_overrides,
                    main_tex=cfg.main_tex,
                )
                candidate_tree_hash = self._build_key(cfg, candidate_tree_hash)

                # SINGLE UNIFIED COMPILE GATE INVARIANT:
                # Skip compile ONLY when exact candidate_tree_hash (sources + assets) == verified_tree_hash & build_status == "ok".
                already_verified = bool(
                    prev_verified_hash
                    and prev_verified_hash == candidate_tree_hash
                    and effective_build_status == "ok"
                )
                needs_candidate_compile = not already_verified
                if needs_candidate_compile and not force:
                    candidate_id = f"cand_{uuid.uuid4().hex[:10]}"
                    candidate_dir = prepare_candidate_staging(
                        root_dir=cfg.root_dir,
                        staging_root=cfg.staging_root,
                        candidate_id=candidate_id,
                        staging_dir=staging_dir,
                        baseline_hashes=baseline_hashes,
                        target_files=target_files,
                        file_overrides=file_overrides,
                        candidate_tree=candidate_tree,
                    )

            # Phase 2: Run candidate-tree compilation outside write_lock (CAS 'accepting' blocks concurrent ops)
            compile_check_res: Optional[CompileResult] = None
            candidate_build_failed = False
            candidate_build_error = ""
            if needs_candidate_compile and not force and candidate_dir is not None:
                latexmk_bin = self.project.settings_store.settings.latex.latexmk_bin or cfg.binaries.latexmk
                compile_check_res = await compile_staging(
                    candidate_dir,
                    cfg.main_tex,
                    cfg.compiler,
                    latexmk_bin=latexmk_bin,
                    orig_root_dir=cfg.root_dir,
                    shell_escape=cfg.shell_escape,
                )
                if not compile_check_res.ok:
                    candidate_build_failed = True
                    candidate_build_error = compile_check_res.summary_text

            # Phase 3: Re-acquire write_lock, re-verify session/status/staging & candidate_tree_hash_now,
            #          strictly check conflicts BEFORE writing wal_journal_json, then single SQLite commit point!
            should_compile_project = False
            cleanup_final_staging = False
            final_result: Dict[str, Any]
            async with session.write_lock:
                if not self.project.is_session_current(session):
                    return {
                        "ok": False,
                        "written_files": [],
                        "conflicts": [],
                        "compile_result": None,
                        "partial": False,
                        "remaining_diff": None,
                        "build_error": "工程已切换，已安全中止对旧工程的写回。",
                    }

                row, staging_dir, baseline_hashes = self._require_pending_staging(
                    session,
                    turn_id,
                    expected_status="accepting",
                )

                # If full-accept overrides failed compile, persist edited overrides & error status into staging/DB
                # so subsequent retry/force sees the exact state, while leaving real project files 100% untouched.
                if candidate_build_failed and not force:
                    if not is_partial_subset and overrides_changed_staging:
                        for rel, content in file_overrides.items():
                            clean_rel = rel.replace("\\", "/")
                            target = (staging_dir / clean_rel).resolve()
                            if staging_dir != target and staging_dir not in target.parents:
                                raise ValueError(f"Path escapes staging workspace: {rel}")
                            atomic_write_text(target, content)
                        diffs_after_override = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                        diff_summary["build_summary"] = candidate_build_error
                        if compile_check_res is not None:
                            diff_summary["page_count"] = compile_check_res.page_count
                        db.update_turn(
                            turn_id,
                            build_status="error",
                            diff_summary=diff_summary,
                            diffs=[d.model_dump() for d in diffs_after_override],
                            verified_tree_hash="",
                        )
                    return {
                        "ok": False,
                        "written_files": [],
                        "conflicts": [],
                        "compile_result": compile_check_res,
                        "partial": False,
                        "remaining_diff": None,
                        "build_error": candidate_build_error
                        or "候选版本 LaTeX 编译未通过，已阻止写回真实源码。",
                    }

                # Step 3a: Re-verify full compile input hash (sources + .dat + binary assets) right before write!
                diffs_before = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                diff_by_file_before = {d.file: d for d in diffs_before}
                effective_targets = planned_targets(diff_by_file_before, accepted_files, file_overrides)
                if set(effective_targets) != set(target_files):
                    raise TurnStateError("审核文件列表已经变化，请重新审阅。")
                current_tree, candidate_tree_hash_now = build_candidate_tree_snapshot(
                    root_dir=cfg.root_dir,
                    staging_dir=staging_dir,
                    baseline_hashes=baseline_hashes,
                    target_files=effective_targets,
                    file_overrides=file_overrides,
                    main_tex=cfg.main_tex,
                )
                candidate_tree_hash_now = self._build_key(cfg, candidate_tree_hash_now)
                if not force and candidate_tree_hash_now != candidate_tree_hash:
                    return {
                        "ok": False,
                        "written_files": [],
                        "conflicts": [],
                        "compile_result": None,
                        "partial": False,
                        "remaining_diff": None,
                        "build_error": "候选编译校验期间工程依赖文件（源码、数据文件或插图资源）发生变化，原校验结果已过期，请重新点击接受以基于最新工程状态验证编译。",
                    }

                # Freeze the write plan once. Do not re-enumerate staging after journaling.
                plan = {rel: current_tree.get(rel) for rel in effective_targets}
                backups_new = tx.snapshot(cfg.root_dir, plan)
                pre_conflicts = [
                    rel for rel, value in backups_new.items()
                    if tx.digest(value) != baseline_hashes.get(rel, "__DELETED__")
                ]
                if pre_conflicts:
                    return {
                        "ok": False,
                        "written_files": [],
                        "conflicts": pre_conflicts,
                        "compile_result": None,
                        "partial": False,
                        "remaining_diff": None,
                        "build_error": "",
                    }

                if compile_check_res is not None and compile_check_res.ok:
                    effective_build_status = "ok"
                    diff_summary["build_summary"] = compile_check_res.summary_text
                    diff_summary["page_count"] = compile_check_res.page_count

                merged_backups = {**backups_new, **json.loads(row.get("backup_files_json") or "{}")}
                # A partial accept must retain unsaved overrides for the remaining files,
                # even when verification temporarily removed them from the live diff.
                staged_plan = {**file_overrides, **plan}
                staged_before = tx.snapshot(staging_dir, staged_plan)
                tx.begin(db, turn_id, "pending_review", backups_new, plan, staged_before, staged_plan)
                db_committed = False
                try:
                    tx.apply(cfg.root_dir, backups_new, plan)
                    tx.apply(staging_dir, staged_before, staged_plan, _sync_staging_file)
                    written = list(plan)
                    post_hashes_new = {rel: tx.digest(content) for rel, content in plan.items()}
                    updated_baselines = dict(baseline_hashes)
                    accepted_diffs_map = dict(diff_summary.get("accepted_diffs") or {})
                    for rel, content in plan.items():
                        if content is None:
                            updated_baselines.pop(rel, None)
                        else:
                            updated_baselines[rel] = post_hashes_new[rel]
                        accepted_diffs_map[rel] = make_file_diff_item(
                            rel, backups_new[rel], content
                        ).model_dump()

                    merged_post_hashes: Dict[str, str] = json.loads(row.get("post_accept_hashes_json") or "{}")
                    merged_post_hashes.update(post_hashes_new)
                    diff_summary["accepted_diffs"] = accepted_diffs_map

                    remaining_diffs = compute_staging_diffs(cfg.root_dir, staging_dir, updated_baselines)
                    new_verified_hash = (
                        candidate_tree_hash_now
                        if (
                            not force
                            and (already_verified or (compile_check_res is not None and compile_check_res.ok))
                        )
                        else ""
                    )

                    if remaining_diffs:
                        diff_summary["files"] = [d.file for d in remaining_diffs]
                        diff_summary["file_stats"] = [
                            {
                                "file": d.file,
                                "status": d.status,
                                "added": d.added_lines,
                                "removed": d.removed_lines,
                            }
                            for d in remaining_diffs
                        ]
                        db.commit_turn_accept_state(
                            turn_id,
                            status="pending_review",
                            build_status=effective_build_status,
                            diff_summary=diff_summary,
                            diffs=[d.model_dump() for d in remaining_diffs],
                            baseline_hashes=updated_baselines,
                            backup_files=merged_backups,
                            post_accept_hashes=merged_post_hashes,
                            verified_tree_hash=new_verified_hash,
                            resolve_marks=False,
                        )
                        db_committed = True
                        remaining_resp = TurnDiffResponse(
                            turn_id=turn_id,
                            status="pending_review",
                            build_status=effective_build_status,
                            build_summary=diff_summary.get("build_summary", ""),
                            files=remaining_diffs,
                        )
                        final_result = {
                            "ok": True,
                            "written_files": written,
                            "conflicts": [],
                            "compile_result": None,
                            "partial": True,
                            "remaining_diff": remaining_resp,
                            "build_error": "",
                        }
                    else:
                        final_history_diffs = (
                            list(accepted_diffs_map.values())
                            if accepted_diffs_map
                            else [d.model_dump() for d in diffs_before]
                        )
                        # Single atomic SQLite commit: updates turn + clears wal_journal + resolves marks!
                        db.commit_turn_accept_state(
                            turn_id,
                            status="accepted",
                            build_status=effective_build_status,
                            diff_summary=diff_summary,
                            diffs=final_history_diffs,
                            baseline_hashes=updated_baselines,
                            backup_files=merged_backups,
                            post_accept_hashes=merged_post_hashes,
                            verified_tree_hash=new_verified_hash,
                            resolve_marks=True,
                        )
                        db_committed = True
                        cleanup_final_staging = True
                        final_result = {
                            "ok": True,
                            "written_files": written,
                            "conflicts": [],
                            "compile_result": None,
                            "partial": False,
                            "remaining_diff": None,
                            "build_error": "",
                        }
                except Exception:
                    if not db_committed:
                        tx.recover(db, turn_id, cfg.root_dir, staging_dir)
                    raise

                # Step 3e: Post-commit non-fatal cleanup & metadata updates (NEVER triggers rollback!)
                if cleanup_final_staging:
                    try:
                        safe_discard_staging(cfg.staging_root, turn_id, staging_dir)
                    except Exception:
                        pass
                self.project.mark_internal_write()
                self.project.bump_revision()
                should_compile_project = True

            if should_compile_project and self.project.is_session_current(session):
                compile_res = await self.project.compile(expected_session=session)
                final_result["compile_result"] = compile_res
                if self.project.is_session_current(session):
                    await reanchor_open_marks(self.project, session=session)
            return final_result
        finally:
            if candidate_dir is not None and candidate_id:
                safe_discard_staging(cfg.staging_root, candidate_id, candidate_dir)
            # Always release 'accepting' back to 'pending_review' if not committed to a final state
            db.cas_turn_status(turn_id, ("accepting",), "pending_review")

    async def undo_last_turn(
        self, force: bool = False, *, expected_turn: Optional[str] = None,
        expected_seq: Optional[int] = None, workspace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically roll back the most recently accepted/partially_accepted turn with strict hash guard."""
        session = self.project.current_session()
        cfg = session.config
        db = session.db

        async with session.write_lock:
            if not self.project.is_session_current(session):
                return {"ok": False, "conflicts": [], "error": "工程已切换，已取消撤回操作。"}

            row = db.get_last_undoable_turn()
            if (workspace_id is not None and session.workspace_id != workspace_id) or (
                expected_turn is not None and (
                    not row or row["turn_id"] != expected_turn or row["accept_seq"] != expected_seq
                )
            ):
                raise TurnStateError("工程或可撤销轮次已经变化，请重新查看撤销目标。")
            if not row:
                return {"ok": False, "conflicts": [], "error": "没有可撤回的已接受修改记录。"}

            turn_id = row["turn_id"]
            backups: Dict[str, Optional[str]] = json.loads(row.get("backup_files_json") or "{}")
            if not backups:
                return {"ok": False, "conflicts": [], "error": "该轮次未包含可恢复的文件快照。"}

            post_hashes: Dict[str, str] = json.loads(row.get("post_accept_hashes_json") or "{}")
            missing_post = (not post_hashes) or any(rel not in post_hashes for rel in backups)
            if not force and missing_post:
                return {
                    "ok": False,
                    "conflicts": sorted(backups.keys()),
                    "missing_post_hashes": True,
                    "error": "该历史记录缺少写回后文件哈希快照，为防止覆盖后续手工修改已默认阻止自动恢复；确认无误后可选择强制撤回。",
                }

            if not force:
                conflicts: List[str] = []
                for rel in backups.keys():
                    expected_hash = post_hashes[rel]
                    real_path = (cfg.root_dir / rel).resolve()
                    if cfg.root_dir != real_path and cfg.root_dir not in real_path.parents:
                        raise ValueError(f"Path escapes project root: {rel}")
                    if expected_hash == "__DELETED__":
                        if real_path.exists():
                            conflicts.append(rel)
                    else:
                        if not real_path.exists() or not real_path.is_file() or sha256_file(real_path) != expected_hash:
                            conflicts.append(rel)
                if conflicts:
                    return {
                        "ok": False,
                        "conflicts": conflicts,
                        "missing_post_hashes": False,
                        "error": f"以下文件在 Accept 后被用户或外部编辑器修改，默认拒绝覆盖：{', '.join(conflicts)}",
                    }

            before = tx.snapshot(cfg.root_dir, backups)
            if not force and any(tx.digest(value) != post_hashes[rel] for rel, value in before.items()):
                raise TurnStateError("撤销前文件发生变化，请重新检查。")
            tx.begin(db, turn_id, row["status"], before, backups)
            try:
                tx.apply(cfg.root_dir, before, backups)
                db.commit_turn_undo(turn_id, row["accept_seq"])
            except Exception:
                tx.recover(db, turn_id, cfg.root_dir, None)
                raise
            restored = list(backups)
            self.project.mark_internal_write()
            self.project.bump_revision()

        compile_res: Optional[CompileResult] = None
        if self.project.is_session_current(session):
            compile_res = await self.project.compile(expected_session=session)
            if self.project.is_session_current(session):
                await reanchor_open_marks(self.project, session=session)
        return {
            "ok": True,
            "conflicts": [],
            "missing_post_hashes": False,
            "undone_turn_id": turn_id,
            "user_prompt": row.get("user_prompt", ""),
            "restored_files": restored,
            "compile_result": compile_res,
        }

    async def propose_external_edit(
        self,
        req: McpProposeEditRequest,
        emit: EventCallback,
    ) -> McpProposeEditResponse:
        session = self.project.current_session()
        tid = f"mcp_{uuid.uuid4().hex[:10]}"

        async def scoped_emit(event, data):
            if self.project.is_session_current(session):
                await emit(event, {**data, "workspace_id": session.workspace_id,
                                   "project_root": str(session.config.root_dir)})

        try:
            handle = self._register(
                session, tid, "external-mcp", lambda: self._propose_external_edit(req, scoped_emit, tid),
            )
        except TurnStateError as exc:
            return McpProposeEditResponse(ok=False, errors=[str(exc)])
        try:
            return await handle.task
        except asyncio.CancelledError:
            if not handle.cancelling:
                raise
            return McpProposeEditResponse(ok=False, turn_id=tid, build_status="cancelled", errors=["已取消"])

    async def _propose_external_edit(
        self, req: McpProposeEditRequest, emit: EventCallback, turn_id: str,
    ) -> McpProposeEditResponse:
        session = self.project.current_session()
        start_cfg = session.config
        start_db = session.db

        def _is_stale() -> bool:
            return not self.project.is_session_current(session)

        # Single-pending-proposal guard: refuse shadowing an unresolved pending_review proposal & locking marks
        blocking_tid = self._find_blocking_pending_turn(session)
        if blocking_tid:
            return McpProposeEditResponse(
                ok=False,
                doc_revision=self.project.doc_revision,
                errors=[
                    f"当前已有待审阅的改稿 Diff（{blocking_tid}）尚未处理，请先接受或放弃后再发起新一轮改稿。"
                ],
            )

        if req.expected_doc_revision is not None and req.expected_doc_revision != self.project.doc_revision:
            return McpProposeEditResponse(
                ok=False,
                doc_revision=self.project.doc_revision,
                errors=[
                    f"Stale doc_revision: expected {req.expected_doc_revision}, current is {self.project.doc_revision}. "
                    "Re-read selection/context before proposing edits."
                ],
            )

        if not req.edits:
            return McpProposeEditResponse(
                ok=False,
                doc_revision=self.project.doc_revision,
                errors=["No edits provided."],
            )

        staging_dir, baseline_hashes = prepare_staging(start_cfg.root_dir, start_cfg.staging_root, turn_id)
        start_db.create_turn(
            turn_id=turn_id,
            session_id="external_mcp",
            provider="external-mcp",
            model="mcp",
            user_prompt=req.summary,
            context_obj=self.project.active_selection.model_dump() if self.project.active_selection else {},
            staging_dir=str(staging_dir),
            baseline_hashes=baseline_hashes,
        )

        apply_errors: List[str] = []
        for item in req.edits:
            rel = item.file.replace("\\", "/").removeprefix("./")
            target = (staging_dir / rel).resolve()
            if staging_dir != target and staging_dir not in target.parents:
                apply_errors.append(f"Path escapes staging workspace: {item.file}")
                continue
            if item.content is not None:
                atomic_write_text(target, item.content)
            elif item.search is not None and item.replace is not None:
                if not target.exists():
                    apply_errors.append(f"File not found for search/replace: {rel}")
                    continue
                cur_text = target.read_text(encoding="utf-8", errors="ignore")
                count = cur_text.count(item.search)
                if count == 0:
                    apply_errors.append(f"Search snippet not found verbatim in {rel}")
                    continue
                if count > 1:
                    apply_errors.append(f"Search snippet matched {count} times in {rel}; provide more surrounding lines")
                    continue
                atomic_write_text(target, cur_text.replace(item.search, item.replace, 1))
            else:
                apply_errors.append(f"Edit for {rel} must provide either 'content' or both 'search' and 'replace'")

        if apply_errors:
            safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
            start_db.update_turn(turn_id, status="failed", build_status="skipped")
            return McpProposeEditResponse(
                ok=False,
                turn_id=turn_id,
                doc_revision=self.project.doc_revision,
                errors=apply_errors,
            )

        diffs = compute_staging_diffs(start_cfg.root_dir, staging_dir, baseline_hashes)
        if not diffs:
            safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
            start_db.update_turn(turn_id, status="completed", build_status="unchanged", diffs=[])
            return McpProposeEditResponse(
                ok=True,
                turn_id=turn_id,
                build_status="unchanged",
                build_summary="No textual differences detected.",
                files=[],
                doc_revision=self.project.doc_revision,
            )

        latexmk_bin = self.project.settings_store.settings.latex.latexmk_bin or start_cfg.binaries.latexmk
        comp, verified_hash = await self._compile_proposal(staging_dir, start_cfg, baseline_hashes, latexmk_bin)
        if _is_stale():
            safe_discard_staging(start_cfg.staging_root, turn_id, staging_dir)
            start_db.update_turn(turn_id, status="cancelled", build_status="cancelled")
            return McpProposeEditResponse(
                ok=False,
                turn_id=turn_id,
                build_status="cancelled",
                errors=["Project switched while proposal was compiling."],
            )

        build_status = "ok" if comp.ok else "error"
        total_added = sum(d.added_lines for d in diffs)
        total_removed = sum(d.removed_lines for d in diffs)
        file_stats = [
            {"file": d.file, "status": d.status, "added": d.added_lines, "removed": d.removed_lines}
            for d in diffs
        ]
        diff_summary = {
            "files": [d.file for d in diffs],
            "file_stats": file_stats,
            "added_lines": total_added,
            "removed_lines": total_removed,
            "build_summary": comp.summary_text,
            "page_count": comp.page_count,
            "diagnostics": comp.model_dump(),
        }
        self._check_publish(session, turn_id)
        start_db.update_turn(
            turn_id,
            status="pending_review",
            build_status=build_status,
            diff_summary=diff_summary,
            diffs=[d.model_dump() for d in diffs],
            verified_tree_hash=verified_hash,
            assistant_reply=req.summary,
        )
        if req.mark_ids:
            start_db.bind_marks_to_turn(req.mark_ids, turn_id, "in_review")
            await emit("marks_updated", {"reason": "mcp_bound_in_review", "turn_id": turn_id})

        await emit(
            "diff_ready",
            {
                "turn_id": turn_id,
                "source": "external-mcp",
                "summary": req.summary,
                "build_status": build_status,
                "build_summary": comp.summary_text,
                "file_count": len(diffs),
                "files": [d.file for d in diffs],
                "file_stats": file_stats,
                "added_lines": total_added,
                "removed_lines": total_removed,
            },
        )
        return McpProposeEditResponse(
            ok=comp.ok,
            turn_id=turn_id,
            build_status=build_status,
            build_summary=comp.summary_text,
            files=[d.file for d in diffs],
            doc_revision=self.project.doc_revision,
            errors=[f"{e.file}:{e.line}: {e.message}" for e in comp.errors],
        )

    async def reject_turn(self, turn_id: str) -> Dict[str, Any]:
        """Reject remaining diffs under per-project write lock & CAS; preserve partially_accepted undoability."""
        session = self.project.current_session()
        cfg = session.config
        db = session.db

        async with session.write_lock:
            row, staging_dir, baseline_hashes = self._require_pending_staging(session, turn_id)
            if not db.cas_turn_status(turn_id, ("pending_review",), "rejecting"):
                raise TurnStateError(f"Turn {turn_id} 正在执行其他状态变更，已拒绝并发放弃。")
            try:
                existing_backups: Dict[str, Optional[str]] = json.loads(row.get("backup_files_json") or "{}")
                diff_summary: Dict[str, Any] = json.loads(row.get("diff_summary_json") or "{}")
                accepted_diffs_map: Dict[str, Dict[str, Any]] = dict(diff_summary.get("accepted_diffs") or {})
                has_accepted = bool(existing_backups) or bool(accepted_diffs_map)

                rem_diffs = compute_staging_diffs(cfg.root_dir, staging_dir, baseline_hashes)
                rem_dicts = [d.model_dump() for d in rem_diffs]

                file_outcomes: Dict[str, str] = {f: "accepted" for f in accepted_diffs_map.keys()}
                for d in rem_diffs:
                    file_outcomes[d.file] = "rejected"
                diff_summary["accepted_files"] = sorted(accepted_diffs_map.keys())
                diff_summary["rejected_files"] = [d.file for d in rem_diffs]
                diff_summary["file_outcomes"] = file_outcomes

                combined_diffs: List[Dict[str, Any]] = list(accepted_diffs_map.values())
                seen_files = set(accepted_diffs_map.keys())
                for rd in rem_dicts:
                    if rd.get("file") not in seen_files:
                        combined_diffs.append(rd)
                if not combined_diffs:
                    combined_diffs = json.loads(row.get("diffs_json") or "[]")

                final_status = "partially_accepted" if has_accepted else "rejected"
                db.update_turn(
                    turn_id,
                    status=final_status,
                    diff_summary=diff_summary,
                    diffs=combined_diffs,
                )
                db.transition_turn_marks(turn_id, "open")
                safe_discard_staging(cfg.staging_root, turn_id, staging_dir)
                return {
                    "ok": True,
                    "turn_id": turn_id,
                    "status": final_status,
                    "has_accepted_files": has_accepted,
                }
            finally:
                db.cas_turn_status(turn_id, ("rejecting",), "pending_review")
