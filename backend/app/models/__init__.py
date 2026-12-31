"""Pydantic schemas shared across FastAPI routers and services."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class ProjectOpenRequest(BaseModel):
    root_dir: str
    main_tex: Optional[str] = None
    compiler: Optional[str] = None


class CompileRequest(BaseModel):
    compiler: Optional[str] = None
    auto: bool = False


class ProjectTrustRequest(BaseModel):
    trusted: bool = True
    compile: bool = True


class CompileDiagnostic(BaseModel):
    level: Literal["error", "warning", "layout"]
    file: str = ""
    line: int = 0
    message: str


class CompileResult(BaseModel):
    ok: bool
    engine: str
    used_biber: bool = False
    duration_ms: int = 0
    page_count: int = 0
    pdf_version: int = 0
    errors: List[CompileDiagnostic] = Field(default_factory=list)
    warnings: List[CompileDiagnostic] = Field(default_factory=list)
    layout_warnings: List[CompileDiagnostic] = Field(default_factory=list)
    summary_text: str = ""


class RenderedSegment(BaseModel):
    kind: Literal["text", "math", "cite", "ref", "macro"]
    value: str
    raw: str = ""
    placeholder_id: str = ""


class DocumentBlockView(BaseModel):
    block_id: str
    file: str
    kind: str
    start_line: int
    end_line: int
    raw_tex: str
    skeleton_text: str
    skeleton_hash: str
    cache_key: str
    translatable: bool
    label: Optional[str] = None
    level: int = 0
    env_name: Optional[str] = None
    env_title: Optional[str] = None
    math_content: Optional[str] = None
    caption_raw: Optional[str] = None
    code_content: Optional[str] = None
    source_segments: List[RenderedSegment] = Field(default_factory=list)
    translated_text: Optional[str] = None
    translated_segments: List[RenderedSegment] = Field(default_factory=list)
    translation_status: Literal["cached", "stale", "pending", "skipped", "warning", "error"] = "pending"
    integrity_ok: bool = True
    integrity_warnings: List[str] = Field(default_factory=list)
    pdf_page: int = 0
    pdf_top: float = 0.0


class ProjectInfoResponse(BaseModel):
    workspace_id: str = ""
    recovery_reports: List[str] = Field(default_factory=list)
    root_dir: str
    main_tex: str
    compiler: str
    shell_escape: bool = False
    trusted_workspace: bool = False
    page_limit: Optional[int] = None
    files: List[str]
    tex_candidates: List[Dict[str, Any]] = Field(default_factory=list)
    pdf_ready: bool
    pdf_version: int
    root_pdf_path: str = ""
    doc_revision: int = 1
    macros: Dict[str, str]
    translation_configured: bool
    translation_model: str
    binaries: Dict[str, str] = Field(default_factory=dict)
    stats: Dict[str, int]


class ProjectSettingsUpdate(BaseModel):
    main_tex: Optional[str] = None
    compiler: Optional[str] = None
    shell_escape: Optional[bool] = None
    trusted_workspace: Optional[bool] = None
    page_limit: Optional[int] = None
    clear_page_limit: bool = False


class SyncReverseRequest(BaseModel):
    page: int
    x: float
    y: float
    end_page: Optional[int] = None
    end_x: Optional[float] = None
    end_y: Optional[float] = None
    selected_text: str = ""


class SyncReverseResponse(BaseModel):
    found: bool
    file: str = ""
    start_line: int = 0
    end_line: int = 0
    block_id: str = ""
    raw_tex: str = ""
    surrounding_tex: str = ""
    confidence: Literal["exact", "block", "ambiguous"] = "ambiguous"
    confidence_score: float = 0.0
    confidence_reason: str = ""
    pdf_boxes: List["HighlightBox"] = Field(default_factory=list)


class SyncRegionRequest(BaseModel):
    page: int
    left: float
    top: float
    width: float
    height: float


class SyncForwardRequest(BaseModel):
    file: str
    line: int
    end_line: Optional[int] = None


class HighlightBox(BaseModel):
    page: int
    left: float
    top: float
    width: float
    height: float


class SyncForwardResponse(BaseModel):
    found: bool
    boxes: List[HighlightBox] = Field(default_factory=list)


class TranslateViewportRequest(BaseModel):
    block_ids: List[str] = Field(default_factory=list)
    force: bool = False


class GlossaryTermUpsert(BaseModel):
    source_term: str
    target_term: str
    locked: bool = True
    note: str = ""


class GlossaryUpdateResponse(BaseModel):
    updated: bool
    invalidated_cache_entries: int = 0
    affected_block_ids: List[str] = Field(default_factory=list)


class FileSaveRequest(BaseModel):
    workspace_id: str = ""
    file: str
    content: str
    recompile: bool = True
    expected_sha256: Optional[str] = None
    force: bool = False
    allow_create: bool = False
    project_root: Optional[str] = None


class TurnCancelRequest(BaseModel):
    turn_id: Optional[str] = None


class TurnSteerRequest(BaseModel):
    turn_id: Optional[str] = None
    prompt: str = ""
    context: Optional["SelectionContext"] = None
    mark_ids: List[int] = Field(default_factory=list)
    attachments: List[str] = Field(default_factory=list)


class AttachmentUploadRequest(BaseModel):
    data_url: str
    filename: str = ""


class AttachmentInfo(BaseModel):
    id: str
    name: str
    mime_type: str
    size: int
    url: str


class ChatSessionResetRequest(BaseModel):
    messages: Optional[List[Dict[str, Any]]] = None
    title: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None


class FileDiffItem(BaseModel):
    file: str
    status: Literal["modified", "added", "deleted"]
    before_content: str
    after_content: str
    unified_diff: str
    added_lines: int = 0
    removed_lines: int = 0


class TurnDiffResponse(BaseModel):
    turn_id: str
    status: str
    build_status: str
    build_summary: str = ""
    files: List[FileDiffItem] = Field(default_factory=list)


class TurnAcceptRequest(BaseModel):
    accepted_files: Optional[List[str]] = None
    file_overrides: Dict[str, str] = Field(default_factory=dict)
    force: bool = False


class UndoLastTurnRequest(BaseModel):
    workspace_id: str
    project_root: str
    turn_id: str
    accept_seq: int
    force: bool = False


class TurnVerifyCompileRequest(BaseModel):
    file_overrides: Dict[str, str] = Field(default_factory=dict)


class ChatSessionSaveRequest(BaseModel):
    workspace_id: str = ""
    session_id: str
    title: str = ""
    provider: str = ""
    model: str = ""
    messages: List[Dict[str, Any]] = Field(default_factory=list)


class CheckFinding(BaseModel):
    id: str
    source: Literal["static", "agent"] = "static"
    severity: Literal["error", "warning", "info"] = "warning"
    category: str
    title: str
    detail: str
    file: str = ""
    start_line: int = 1
    end_line: int = 1
    suggested_instruction: str = ""


class TurnAcceptResponse(BaseModel):
    ok: bool
    written_files: List[str] = Field(default_factory=list)
    conflicts: List[str] = Field(default_factory=list)
    compile_result: Optional[CompileResult] = None
    partial: bool = False
    remaining_diff: Optional[TurnDiffResponse] = None
    build_error: str = ""


class ReasoningEffortOption(BaseModel):
    effort: str
    label: str
    description: str = ""


class ProviderModelOption(BaseModel):
    id: str
    label: str
    description: str = ""
    is_default: bool = False
    default_effort: str = "medium"
    supported_efforts: List[ReasoningEffortOption] = Field(default_factory=list)
    context_window: int = 200000


class ProviderInfo(BaseModel):
    id: str
    name: str
    protocol: str
    available: bool
    authenticated: bool
    status_message: str
    models: List[ProviderModelOption] = Field(default_factory=list)
    default_model: str = ""
    supports_login: bool = False
    supports_quota: bool = False


class QuotaWindow(BaseModel):
    label: str
    group: str = ""
    used_percent: float
    window_mins: int = 0
    resets_at: Optional[int] = None


class ProviderQuota(BaseModel):
    provider_id: str
    supported: bool = False
    plan_type: str = ""
    primary: Optional[QuotaWindow] = None
    secondary: Optional[QuotaWindow] = None
    windows: List[QuotaWindow] = Field(default_factory=list)
    credits_balance: Optional[str] = None
    unlimited: bool = False
    session_input_tokens: int = 0
    session_output_tokens: int = 0
    summary: str = ""
    fetched_at: str = ""
    error: str = ""


class SelectionContext(BaseModel):
    source: Literal["pdf", "translation", "manual"] = "pdf"
    file: str
    start_line: int
    end_line: int
    block_id: str = ""
    selected_text: str = ""
    raw_tex: str = ""
    surrounding_tex: str = ""
    confidence: Literal["exact", "block", "ambiguous"] = "exact"
    confidence_reason: str = ""


class AgentTurnRequest(BaseModel):
    provider: str = "codex"
    model: str = ""
    effort: str = "medium"
    mode: Literal["edit", "ask"] = "edit"
    permission_mode: Literal["workspace-auto", "strict-auto", "full-access"] = "workspace-auto"
    prompt: str = ""
    context: Optional[SelectionContext] = None
    mark_ids: List[int] = Field(default_factory=list)
    attachments: List[str] = Field(default_factory=list)
    session_id: Optional[str] = None
    new_session: bool = False
    carry_overrides: Dict[str, str] = Field(default_factory=dict)


class PermissionReplyRequest(BaseModel):
    request_id: str
    turn_id: str = ""
    decision: Literal["allow_once", "allow_session", "reject"]


class MarkCreateRequest(BaseModel):
    source: Literal["pdf", "pdf_region", "translation", "source", "block"] = "pdf"
    file: str
    start_line: int
    end_line: int
    block_id: str = ""
    selected_text: str = ""
    raw_tex: str = ""
    instruction: str
    pdf_boxes: List[HighlightBox] = Field(default_factory=list)
    thumbnail_data_url: Optional[str] = None
    confidence: Literal["exact", "block", "ambiguous"] = "exact"


class MarkUpdateRequest(BaseModel):
    instruction: Optional[str] = None
    selected: Optional[bool] = None
    status: Optional[Literal["open", "in_review", "resolved"]] = None


class MarkSelectAllRequest(BaseModel):
    selected: bool


class MarkItem(BaseModel):
    id: int
    mark_no: int
    source: str
    file: str
    start_line: int
    end_line: int
    block_id: str = ""
    selected_text: str = ""
    raw_tex: str = ""
    instruction: str
    pdf_boxes: List[HighlightBox] = Field(default_factory=list)
    thumbnail_url: str = ""
    confidence: Literal["exact", "block", "ambiguous"] = "exact"
    doc_revision: int = 1
    status: Literal["open", "in_review", "resolved"] = "open"
    selected: bool = True
    anchor_stale: bool = False
    turn_id: str = ""
    created_at: str = ""
    updated_at: str = ""


class ActiveSelectionState(BaseModel):
    source: Literal["pdf", "translation", "manual"] = "pdf"
    file: str
    start_line: int
    end_line: int
    block_id: str = ""
    selected_text: str = ""
    raw_tex: str = ""
    surrounding_tex: str = ""
    confidence: Literal["exact", "block", "ambiguous"] = "exact"
    confidence_reason: str = ""
    locked: bool = False
    doc_revision: int = 1
    updated_at: str = ""


class McpReadContextRequest(BaseModel):
    file: Optional[str] = None
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    block_id: Optional[str] = None
    include_summary: bool = True


class McpEditItem(BaseModel):
    file: str
    content: Optional[str] = None
    search: Optional[str] = None
    replace: Optional[str] = None


class McpProposeEditRequest(BaseModel):
    summary: str = "External MCP edit proposal"
    edits: List[McpEditItem]
    expected_doc_revision: Optional[int] = None
    mark_ids: List[int] = Field(default_factory=list)


class McpProposeEditResponse(BaseModel):
    ok: bool
    turn_id: str = ""
    build_status: str = ""
    build_summary: str = ""
    files: List[str] = Field(default_factory=list)
    doc_revision: int = 1
    errors: List[str] = Field(default_factory=list)


class BinariesConfigUpdate(BaseModel):
    latexmk: Optional[str] = None
    synctex: Optional[str] = None
    codex: Optional[str] = None
    agy: Optional[str] = None
    agy_app_data_dir: Optional[str] = None
