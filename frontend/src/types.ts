export type PrecisionLevel = 'exact' | 'block' | 'ambiguous'

export type PermissionMode = 'workspace-auto' | 'strict-auto' | 'full-access'
export type PermissionDecision = 'allow_once' | 'allow_session' | 'reject'

export interface PendingPermissionRequest {
  request_id: string
  turn_id: string
  workspace_id?: string
  provider: string
  tool_name: string
  kind: string
  detail: string
  file?: string
  cwd?: string
  command?: string
  args?: string[]
  target_paths?: string[]
  reason?: string
  expires_at?: string
  sensitive_redacted?: boolean
  options?: PermissionDecision[]
}

export const MASK_SENTINEL = '__PW_KEY_MASKED__'

export interface CompileDiagnostic {
  level: 'error' | 'warning' | 'layout'
  file: string
  line: number
  message: string
}

export interface CompileResult {
  ok: boolean
  engine: string
  used_biber: boolean
  duration_ms: number
  page_count: number
  pdf_version: number
  errors: CompileDiagnostic[]
  warnings: CompileDiagnostic[]
  layout_warnings: CompileDiagnostic[]
  summary_text: string
}

export interface RenderedSegment {
  kind: 'text' | 'math' | 'cite' | 'ref' | 'macro'
  value: string
  raw: string
  placeholder_id: string
}

export interface DocumentBlockView {
  block_id: string
  file: string
  kind: string
  start_line: number
  end_line: number
  raw_tex: string
  skeleton_text: string
  skeleton_hash: string
  cache_key: string
  translatable: boolean
  label?: string | null
  level: number
  env_name?: string | null
  env_title?: string | null
  math_content?: string | null
  caption_raw?: string | null
  code_content?: string | null
  source_segments?: RenderedSegment[]
  translated_text?: string | null
  translated_segments: RenderedSegment[]
  translation_status: 'cached' | 'stale' | 'pending' | 'skipped' | 'warning' | 'error'
  integrity_ok: boolean
  integrity_warnings: string[]
  pdf_page?: number
  pdf_top?: number
}

export interface TexCandidateItem {
  file: string
  has_documentclass: boolean
}

export interface ProjectInfo {
  workspace_id: string
  recovery_reports: string[]
  root_dir: string
  main_tex: string
  compiler: string
  shell_escape: boolean
  trusted_workspace?: boolean
  page_limit?: number | null
  files: string[]
  tex_candidates: TexCandidateItem[]
  pdf_ready: boolean
  pdf_version: number
  root_pdf_path?: string
  doc_revision: number
  macros: Record<string, string>
  translation_configured: boolean
  translation_model: string
  binaries: Record<string, string>
  stats: {
    cached_entries: number
    glossary_terms: number
  }
}

export interface ProjectSettingsUpdate {
  main_tex?: string
  compiler?: string
  shell_escape?: boolean
  trusted_workspace?: boolean
  page_limit?: number | null
  clear_page_limit?: boolean
}

export interface WorkspaceProjectItem {
  path: string
  name: string
  alias: string
  pinned: boolean
  last_opened: string
  exists: boolean
  open_marks_count: number
  trusted_workspace?: boolean
  is_active: boolean
}

export interface HighlightBox {
  page: number
  left: number
  top: number
  width: number
  height: number
}

export interface SyncReverseResponse {
  found: boolean
  file: string
  start_line: number
  end_line: number
  block_id: string
  raw_tex: string
  surrounding_tex: string
  confidence: PrecisionLevel
  confidence_score: number
  confidence_reason: string
  pdf_boxes?: HighlightBox[]
}

export type MarkSource = 'pdf' | 'pdf_region' | 'translation' | 'source' | 'block'

export interface MarkDraft {
  source: MarkSource
  file: string
  start_line: number
  end_line: number
  block_id?: string
  selected_text?: string
  raw_tex?: string
  pdf_boxes?: HighlightBox[]
  thumbnail_data_url?: string
  confidence: PrecisionLevel
  confidence_reason?: string
  anchorX: number
  anchorY: number
}

export interface MarkItem {
  id: number
  mark_no: number
  source: MarkSource
  file: string
  start_line: number
  end_line: number
  block_id: string
  selected_text: string
  raw_tex: string
  instruction: string
  pdf_boxes: HighlightBox[]
  thumbnail_url?: string
  confidence: PrecisionLevel
  doc_revision: number
  status: 'open' | 'in_review' | 'resolved'
  selected: boolean
  anchor_stale: boolean
  turn_id: string
  created_at: string
  updated_at: string
}

export interface SelectionContext {
  source: 'pdf' | 'translation' | 'manual'
  file: string
  start_line: number
  end_line: number
  block_id: string
  selected_text: string
  raw_tex: string
  surrounding_tex: string
  confidence: PrecisionLevel
  confidence_reason?: string
}

export interface ActiveSelectionState extends SelectionContext {
  locked: boolean
  doc_revision: number
  updated_at?: string
}

export interface GlossaryEntry {
  id: number
  source_term: string
  target_term: string
  locked: number
  note: string
  updated_at: string
}

export interface FileDiffItem {
  file: string
  status: 'modified' | 'added' | 'deleted'
  before_content: string
  after_content: string
  unified_diff: string
  added_lines: number
  removed_lines: number
}

export interface TurnDiffResponse {
  turn_id: string
  status: string
  build_status: string
  build_summary: string
  files: FileDiffItem[]
}

export interface ReasoningEffortOption {
  effort: string
  label: string
  description?: string
}

export interface ProviderModelOption {
  id: string
  label: string
  description?: string
  is_default?: boolean
  default_effort?: string
  supported_efforts: ReasoningEffortOption[]
  context_window: number
}

export interface ProviderInfo {
  id: string
  name: string
  protocol: string
  available: boolean
  authenticated: boolean
  status_message: string
  models: ProviderModelOption[]
  default_model: string
  supports_login: boolean
  supports_quota: boolean
}

export interface QuotaWindow {
  label: string
  group?: string
  used_percent: number
  window_mins: number
  resets_at?: number | null
}

export interface ProviderQuota {
  provider_id: string
  supported: boolean
  plan_type: string
  primary?: QuotaWindow | null
  secondary?: QuotaWindow | null
  windows?: QuotaWindow[]
  credits_balance?: string | null
  unlimited: boolean
  session_input_tokens: number
  session_output_tokens: number
  summary: string
  fetched_at: string
  error: string
}

export interface ProviderUsageSnapshot {
  provider_id: string
  input_tokens: number
  output_tokens: number
  context_used_tokens?: number | null
  context_window?: number
}

export interface QuickMarkTag {
  id: string
  label: string
  text: string
}

export interface SlashCommandTemplate {
  id: string
  command: string
  label: string
  description: string
  prompt: string
  mode: 'edit' | 'ask'
}

export interface GeneralSettings {
  ui_language: 'zh' | 'en'
  agent_reply_language: 'zh' | 'en' | 'auto'
  translation_target_language: 'zh' | 'en' | 'ja'
  restore_last_project: boolean
  auto_translate_on_accept: boolean
}

export type PdfColorMode = 'auto' | 'sepia' | 'original'

export interface AppearanceSettings {
  theme: 'light' | 'dark' | 'system'
  translation_font: 'sans' | 'serif'
  translation_font_size: number
  translation_line_height: number
  diff_font_size: number
  pdf_dark_filter: boolean
  pdf_color_mode?: PdfColorMode
  ui_zoom?: number
}

export interface ProviderSettings {
  codex_bin: string
  agy_bin: string
  agy_app_data_dir: string
  custom_api_base_url: string
  custom_api_key: string
  custom_api_model: string
  custom_api_key_masked?: string
  has_stored_api_key?: boolean
  has_env_api_key?: boolean
  clear_custom_api_key?: boolean
}

export interface GlobalTranslationSettings {
  provider: 'deepseek' | 'deepl' | 'ollama' | 'custom'
  base_url: string
  api_key: string
  api_key_env: string
  model: string
  concurrency: number
  timeout_seconds: number
  auto_cloud_translation: boolean
  auto_viewport_lazy_translate: boolean
  api_key_masked?: string
  has_stored_api_key?: boolean
  has_env_api_key?: boolean
  clear_api_key?: boolean
}

export interface LatexToolchainSettings {
  latexmk_bin: string
  synctex_bin: string
  sync_pdf_to_root?: boolean
}

export interface CommandsSettings {
  global_rules: string
  quick_mark_tags: QuickMarkTag[]
  slash_commands: SlashCommandTemplate[]
}

export interface NotificationsSettings {
  trigger_mode: 'unfocused' | 'always' | 'off'
  notify_permission?: boolean
  notify_agent_done: boolean
  notify_mcp_diff: boolean
  notify_errors: boolean
  sound_enabled: boolean
  sound_volume: number
  sound_tone: 'chime' | 'soft' | 'bell'
}

export interface UpdateSettings {
  auto_check_on_startup: boolean
  skipped_version: string
  github_repo: string
}

export interface UpdateAssetInfo {
  digest?: string
  name: string
  size: number
  download_url: string
}

export interface UpdateCheckResponse {
  ok: boolean
  current_version: string
  latest_version: string
  tag_name: string
  release_name: string
  release_notes: string
  published_at: string
  html_url: string
  has_update: boolean
  github_repo: string
  packaged?: boolean
  update_mode: 'git' | 'installer' | 'manual'
  can_auto_apply: boolean
  can_download_installer?: boolean
  assets: UpdateAssetInfo[]
  recommended_asset?: UpdateAssetInfo | null
  checksums_asset?: UpdateAssetInfo | null
  git_available?: boolean
  git_dirty?: boolean
  git_dirty_files?: string[]
  git_branch?: string
  auto_check_on_startup?: boolean
  skipped_version?: string
  error?: string
  message?: string
}

export interface UpdateInstallerDownloadResponse {
  github_repo?: string
  ok: boolean
  verified: boolean
  current_version: string
  latest_version: string
  tag_name?: string
  file_name?: string
  installer_path?: string
  sha256?: string
  size?: number
  error?: string
}

export interface UpdateApplyResponse {
  ok: boolean
  already_up_to_date?: boolean
  dirty_working_tree?: boolean
  dirty_files?: string[]
  previous_version: string
  updated_to: string
  tag_name?: string
  needs_restart: boolean
  steps: string[]
  error?: string
}

export interface GlobalSettings {
  general: GeneralSettings
  appearance: AppearanceSettings
  providers: ProviderSettings
  translation: GlobalTranslationSettings
  latex: LatexToolchainSettings
  commands: CommandsSettings
  notifications: NotificationsSettings
  updates?: UpdateSettings
  shortcuts: Record<string, string>
}

export interface BibEntry {
  key: string
  entry_type: string
  title: string
  author: string
  year: string
  venue: string
  doi?: string
  url?: string
  file: string
  line: number
  raw: string
}

export interface CheckFinding {
  id: string
  source: 'static' | 'agent'
  severity: 'error' | 'warning' | 'info'
  category: string
  title: string
  detail: string
  file: string
  start_line: number
  end_line: number
  suggested_instruction: string
}

export interface StaticCheckReport {
  counts: {
    total: number
    errors: number
    warnings: number
    info: number
    bib_entries: number
    labels: number
    overfull_count: number
    page_count: number
    page_limit?: number | null
  }
  overfull: { file: string; line: number; pt: number; message: string }[]
  findings: CheckFinding[]
}

export interface ProjectFigureAsset {
  file: string
  name: string
  ext: string
  size: number
  is_image: boolean
  url: string
}

export interface ChatSessionMeta {
  session_id: string
  title: string
  provider: string
  model: string
  message_count: number
  created_at: string
  updated_at: string
}

export interface ChatSessionDetail extends ChatSessionMeta {
  messages: ChatMessageItem[]
}

export interface UndoableTurnInfo {
  workspace_id: string
  project_root: string
  accept_seq: number
  turn_id: string
  provider: string
  model: string
  user_prompt: string
  files: string[]
  created_at: string
}

export interface ActiveTurnState {
  has_pending_review: boolean
  pending_turn: {
    turn_id: string
    status: string
    provider: string
    model: string
    source: string
    build_status: string
    build_summary: string
    user_prompt: string
    files: string[]
    created_at: string
  } | null
  has_running: boolean
  running_turn_id: string
  running_chat?: { session_id: string; prompt: string } | null
  pending_permissions?: PendingPermissionRequest[]
}

export interface ToolchainBinaryStatus {
  configured: string
  resolved: string
  available: boolean
  version: string
}

export interface ToolchainStatus {
  latexmk: ToolchainBinaryStatus
  synctex: ToolchainBinaryStatus
}

export interface DiffFileStat {
  file: string
  status: string
  added: number
  removed: number
}

export type ToolActivityKind =
  | 'read'
  | 'edit'
  | 'search'
  | 'compile'
  | 'check'
  | 'permission'
  | 'other'

export interface ToolActivityItem {
  call_id?: string
  name: string
  kind?: ToolActivityKind
  detail?: string
  file?: string
  status?: string
  duration_ms?: number
  startedAt?: number
}

export interface ChatAttachment {
  id: string
  name: string
  mime_type: string
  size: number
  url: string
}

export interface RuntimeMcpConfig {
  backend_url: string
  runtime_json_path: string
  packaged: boolean
  command: string
  args: string[]
  cwd: string
  mcp_config: Record<string, any>
  mcp_config_json: string
}

export interface ChatMessageItem {
  id: string
  role: 'user' | 'assistant' | 'system'
  text: string
  rawPrompt?: string
  steered?: boolean
  mode?: 'edit' | 'ask'
  markIds?: number[]
  attachments?: ChatAttachment[]
  thoughts?: string
  thoughtStartedAt?: number
  thoughtDurationMs?: number
  thoughtDone?: boolean
  tools?: ToolActivityItem[]
  contextChip?: SelectionContext | null
  turnId?: string
  checkFindings?: CheckFinding[]
  diffSummary?: {
    turn_id: string
    build_status: string
    build_summary: string
    file_count: number
    files: string[]
    file_stats?: DiffFileStat[]
    added_lines?: number
    removed_lines?: number
    source?: string
    partial_aborted?: boolean
  }
  status?: 'streaming' | 'done' | 'error'
}

export interface QueuedAgentMessage {
  id: string
  workspaceId: string
  sessionId: string
  provider: string
  model: string
  effort: string
  permissionMode: PermissionMode
  prompt: string
  mode: 'edit' | 'ask'
  contextChip: SelectionContext | null
  markIds: number[]
  markNos: number[]
  attachments?: ChatAttachment[]
  createdAt: number
}

export interface RecentProjectItem {
  path: string
  name: string
  lastOpened: string
}

export interface WorkspaceSnapshot {
  restore_failed?: boolean
  workspace_id: string
  project: ProjectInfo
  blocks: DocumentBlockView[]
  marks: MarkItem[]
  summary: string
  bib_entries: BibEntry[]
  figures: ProjectFigureAsset[]
  sessions: ChatSessionMeta[]
  last_undoable: {
    available: boolean
    turn: UndoableTurnInfo | null
  }
}

export interface PaperDesktopAPI {
  isDesktop: boolean
  enableAccess?: (root: string, sid: string) => Promise<boolean>
  access?: (root: string, sid: string, revoke?: boolean) => string | null
  drafts?: (root: string, value?: string) => string | boolean | null
  platform: string
  openFolderDialog: () => Promise<string | null>
  openFileDialog?: (title?: string) => Promise<string | null>
  showItemInFolder?: (targetPath: string) => Promise<boolean>
  openExternalUrl?: (url: string) => Promise<boolean>
  getAppVersion?: () => Promise<string>
  relaunchApp?: () => Promise<boolean>
  launchInstaller?: (receipt: UpdateInstallerDownloadResponse) => Promise<{ ok: boolean; error?: string }>
  getRecentProjects: () => Promise<RecentProjectItem[]>
  addRecentProject: (dirPath: string) => Promise<RecentProjectItem[]>
  removeRecentProject: (dirPath: string) => Promise<RecentProjectItem[]>
  setTitleBarTheme: (theme: 'light' | 'dark') => void
  setUiZoom?: (percent: number) => void
  isWindowFocused?: () => Promise<boolean>
  showNotification?: (payload: {
    title: string
    body: string
    silent?: boolean
    flashFrame?: boolean
    action?: 'diff' | 'agent'
    turnId?: string
  }) => Promise<{ ok: boolean; focused?: boolean; reason?: string }>
  onNotificationClick?: (cb: (data: { action?: string; turnId?: string }) => void) => () => void
}

declare global {
  interface Window {
    paperDesktop?: PaperDesktopAPI
  }
}
