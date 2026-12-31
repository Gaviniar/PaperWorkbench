import type {
  ActiveSelectionState,
  ActiveTurnState,
  BibEntry,
  ChatAttachment,
  ChatMessageItem,
  ChatSessionDetail,
  ChatSessionMeta,
  CompileResult,
  DocumentBlockView,
  GlobalSettings,
  GlossaryEntry,
  HighlightBox,
  MarkItem,
  MarkSource,
  PermissionDecision,
  PrecisionLevel,
  ProjectFigureAsset,
  ProjectInfo,
  ProjectSettingsUpdate,
  ProviderInfo,
  ProviderQuota,
  RuntimeMcpConfig,
  SelectionContext,
  StaticCheckReport,
  SyncReverseResponse,
  ToolchainStatus,
  TurnDiffResponse,
  UndoableTurnInfo,
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateInstallerDownloadResponse,
  WorkspaceProjectItem,
  WorkspaceSnapshot,
} from '../types'

// A tab follows the workspace it opened. Only an explicit open may rebind it.
let workspaceId = ''
const switched = () => new Error('工程已切换，请保留当前草稿并重新打开工程。')

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const owner = workspaceId
  const scoped = !/^\/api\/(project\/open|projects|settings|toolchain|providers)(?:[/?]|$)/.test(url)
  const headers = new Headers(init?.headers)
  headers.set('Content-Type', 'application/json')
  if (scoped && owner) headers.set('X-Workspace-Id', owner)
  const res = await fetch(url, { ...init, headers })
  if (!res.ok) {
    const body = await res.text()
    throw new Error(body || `HTTP ${res.status}`)
  }
  const result = await res.json()
  if (scoped && owner && owner !== workspaceId) throw switched()
  const resWorkspaceId: string | undefined = result?.workspace_id ?? result?.project?.workspace_id
  if (
    url === '/api/project/open' ||
    ((url === '/api/project' || url === '/api/workspace/snapshot') && !workspaceId)
  ) {
    if (resWorkspaceId) workspaceId = resWorkspaceId
  } else if (scoped && resWorkspaceId && resWorkspaceId !== workspaceId) {
    throw switched()
  }
  return result as T
}

export const api = {
  getProject: () => req<ProjectInfo>('/api/project'),
  getWorkspaceSnapshot: () => req<WorkspaceSnapshot>('/api/workspace/snapshot'),
  openProject: (root_dir: string, main_tex?: string) =>
    req<ProjectInfo>('/api/project/open', {
      method: 'POST',
      body: JSON.stringify({ root_dir, main_tex: main_tex || null }),
    }),
  updateProjectSettings: (patch: ProjectSettingsUpdate) =>
    req<ProjectInfo>('/api/project/settings', {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),
  trustProject: (trusted = true, compile = true) =>
    req<{ ok: boolean; project: ProjectInfo; compile_result?: CompileResult | null }>(
      '/api/project/trust',
      {
        method: 'POST',
        body: JSON.stringify({ trusted, compile }),
      },
    ),
  cleanRebuild: () =>
    req<CompileResult>('/api/project/clean-rebuild', {
      method: 'POST',
    }),
  revealPdf: () =>
    req<{ ok: boolean; path: string; error?: string }>('/api/project/reveal-pdf', {
      method: 'POST',
    }),
  listBib: () => req<BibEntry[]>('/api/bib'),
  getStaticCheck: () => req<StaticCheckReport>('/api/project/check/static'),
  listProjectAssets: () =>
    req<{ sources: string[]; figures: ProjectFigureAsset[] }>('/api/project/assets'),

  // Global Settings & Toolchain
  getSettings: () => req<GlobalSettings>('/api/settings'),
  updateSettings: (patch: Partial<GlobalSettings> | Record<string, any>) =>
    req<GlobalSettings>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),
  getToolchain: () => req<ToolchainStatus>('/api/toolchain'),
  getRuntimeMcpConfig: () => req<RuntimeMcpConfig>('/api/runtime/mcp-config'),
  uploadAttachment: (data_url: string, filename = '') =>
    req<ChatAttachment>('/api/attachments/upload', {
      method: 'POST',
      body: JSON.stringify({ data_url, filename }),
    }),

  // GitHub Release Auto-Update
  checkUpdates: () => req<UpdateCheckResponse>('/api/updates/check'),
  applyUpdate: (tag_name?: string) =>
    req<UpdateApplyResponse>('/api/updates/apply', {
      method: 'POST',
      body: JSON.stringify({ tag_name: tag_name || null }),
    }),
  downloadInstaller: ({ github_repo, tag_name, recommended_asset, checksums_asset }: UpdateCheckResponse) =>
    req<UpdateInstallerDownloadResponse>('/api/updates/download-installer', {
      body: JSON.stringify({ github_repo, tag_name, recommended_asset, checksums_asset }),
      method: 'POST',
    }),
  skipUpdate: (version: string) =>
    req<{ ok: boolean; skipped_version: string }>('/api/updates/skip', {
      method: 'POST',
      body: JSON.stringify({ version }),
    }),

  // Persistent Workspaces Registry
  listProjects: () => req<WorkspaceProjectItem[]>('/api/projects'),
  addProject: (path: string, alias?: string) =>
    req<{ ok: boolean; projects: WorkspaceProjectItem[] }>('/api/projects', {
      method: 'POST',
      body: JSON.stringify({ path, alias: alias || '' }),
    }),
  patchProject: (payload: { path: string; alias?: string; pinned?: boolean }) =>
    req<{ ok: boolean; projects: WorkspaceProjectItem[] }>('/api/projects', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  removeProject: (path: string) =>
    req<{ ok: boolean; projects: WorkspaceProjectItem[] }>(
      `/api/projects?path=${encodeURIComponent(path)}`,
      { method: 'DELETE' },
    ),

  // Translation utilities
  testTranslation: () =>
    req<{ ok: boolean; latency_ms?: number; model?: string; reply?: string; error?: string }>(
      '/api/translation/test',
      { method: 'POST' },
    ),
  clearTranslationCache: () =>
    req<{ ok: boolean; deleted_entries: number }>('/api/translation/clear-cache', {
      method: 'POST',
    }),

  compile: (compiler?: string, auto = false) =>
    req<CompileResult>('/api/compile', {
      method: 'POST',
      body: JSON.stringify({ compiler: compiler || null, auto }),
    }),
  getBlocks: () => req<DocumentBlockView[]>('/api/blocks'),
  translateViewport: (block_ids: string[], force = false) =>
    req<{ translated_count: number; blocks: DocumentBlockView[] }>('/api/translate/viewport', {
      method: 'POST',
      body: JSON.stringify({ block_ids, force }),
    }),
  syncReverse: (payload: {
    page: number
    x: number
    y: number
    end_page?: number
    end_x?: number
    end_y?: number
    selected_text: string
  }) =>
    req<SyncReverseResponse>('/api/sync/reverse', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  syncForward: (file: string, line: number, endLine?: number, signal?: AbortSignal) =>
    req<{ found: boolean; boxes: HighlightBox[] }>('/api/sync/forward', {
      method: 'POST',
      body: JSON.stringify({ file, line, end_line: endLine }),
      signal,
    }),
  syncRegion: (payload: { page: number; left: number; top: number; width: number; height: number }) =>
    req<SyncReverseResponse>('/api/sync/region', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listMarks: (status = 'active') =>
    req<MarkItem[]>(`/api/marks?status=${encodeURIComponent(status)}`),
  createMark: (payload: {
    source: MarkSource
    file: string
    start_line: number
    end_line: number
    block_id?: string
    selected_text?: string
    raw_tex?: string
    instruction: string
    pdf_boxes?: HighlightBox[]
    thumbnail_data_url?: string
    confidence?: PrecisionLevel
  }) =>
    req<MarkItem>('/api/marks', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateMark: (
    markId: number,
    payload: { instruction?: string; selected?: boolean; status?: 'open' | 'in_review' | 'resolved' },
  ) =>
    req<MarkItem>(`/api/marks/${markId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  selectAllMarks: (selected: boolean) =>
    req<{ ok: boolean; updated_count: number }>('/api/marks/select-all', {
      method: 'POST',
      body: JSON.stringify({ selected }),
    }),
  deleteMark: (markId: number) =>
    req<{ ok: boolean; deleted: boolean }>(`/api/marks/${markId}`, {
      method: 'DELETE',
    }),
  readFile: (file: string, projectRoot: string, owner: string) =>
    req<{ file: string; content: string; readonly?: boolean; sha256: string; doc_revision: number; workspace_id: string; project_root: string }>(
      `/api/files/read?${new URLSearchParams({ file, project_root: projectRoot, workspace_id: owner, preview_invalid: "true" })}`,
    ),
  saveFile: (
    file: string,
    content: string,
    recompile = true,
    expected_sha256: string | undefined,
    force = false,
    allow_create = false,
    projectRoot: string,
    owner: string,
  ) =>
    req<{ ok: boolean; file: string; sha256: string; doc_revision: number; compile_result?: CompileResult }>(
      '/api/files/save',
      {
        method: 'POST',
        body: JSON.stringify({
          file,
          content,
          recompile,
          expected_sha256: expected_sha256 || null,
          force,
          allow_create,
          project_root: projectRoot,
          workspace_id: owner,
        }),
      },
    ),
  getSummary: () => req<{ content: string }>('/api/summary'),
  saveSummary: (content: string) =>
    req<{ ok: boolean }>('/api/summary', {
      method: 'PUT',
      body: JSON.stringify({ content }),
    }),
  listGlossary: () => req<GlossaryEntry[]>('/api/glossary'),
  upsertGlossary: (entry: { source_term: string; target_term: string; locked: boolean; note?: string }) =>
    req<{ updated: boolean; invalidated_cache_entries: number; affected_block_ids: string[] }>(
      '/api/glossary',
      {
        method: 'PUT',
        body: JSON.stringify(entry),
      },
    ),
  deleteGlossary: (source_term: string) =>
    req<{ deleted: boolean; invalidated_cache_entries: number; affected_block_ids: string[] }>(
      `/api/glossary/${encodeURIComponent(source_term)}`,
      { method: 'DELETE' },
    ),

  // Providers, Dynamic Models, Live Quota & Browser Login
  listProviders: () => req<ProviderInfo[]>('/api/providers'),
  refreshProviders: () => req<ProviderInfo[]>('/api/providers/refresh', { method: 'POST' }),
  getProviderQuota: (providerId: string, force = false) =>
    req<ProviderQuota>(
      `/api/providers/${encodeURIComponent(providerId)}/quota?force=${force ? 'true' : 'false'}`,
    ),
  triggerProviderLogin: (providerId: string) =>
    req<{ ok: boolean; message: string }>(`/api/providers/${encodeURIComponent(providerId)}/login`, {
      method: 'POST',
    }),

  getTurnDiff: (turnId: string) => req<TurnDiffResponse>(`/api/turns/${encodeURIComponent(turnId)}/diff`),
  verifyTurnCompile: (turnId: string, file_overrides: Record<string, string>) =>
    req<CompileResult>(`/api/turns/${encodeURIComponent(turnId)}/verify-compile`, {
      method: 'POST',
      body: JSON.stringify({ file_overrides }),
    }),
  getActiveTurn: () => req<ActiveTurnState>('/api/turns/active'),
  cancelActiveTurn: (turnId?: string) =>
    req<{
      ok: boolean
      cancelled: boolean
      cancelling?: boolean
      already_finished?: boolean
      preserved_partial_diff?: boolean
      status?: string
      turn_id: string
    }>('/api/turns/cancel', {
      method: 'POST',
      body: JSON.stringify({ turn_id: turnId || null }),
    }),
  steerActiveTurn: (payload: {
    turn_id?: string
    prompt: string
    context?: SelectionContext | null
    mark_ids?: number[]
    attachments?: string[]
  }) =>
    req<{
      ok: boolean
      steered: boolean
      turn_id: string
      error?: string
    }>('/api/turns/steer', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  replyTurnPermission: (payload: {
    request_id: string
    turn_id?: string
    decision: PermissionDecision
  }) =>
    req<{
      ok: boolean
      resolved: boolean
      request_id: string
      turn_id?: string
      decision?: PermissionDecision
      error?: string
    }>('/api/turns/permission', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getLastUndoableTurn: () =>
    req<{ available: boolean; turn: UndoableTurnInfo | null }>('/api/turns/last-undoable'),
  undoLastTurn: (target: UndoableTurnInfo, force = false) =>
    req<{
      ok: boolean
      conflicts?: string[]
      missing_post_hashes?: boolean
      error?: string
      undone_turn_id?: string
      user_prompt?: string
      restored_files?: string[]
      compile_result?: CompileResult
    }>('/api/turns/undo-last', {
      method: 'POST',
      body: JSON.stringify({
        force, workspace_id: target.workspace_id, project_root: target.project_root,
        turn_id: target.turn_id, accept_seq: target.accept_seq,
      }),
    }),
  listSessions: () => req<ChatSessionMeta[]>('/api/sessions'),
  saveSession: (payload: {
    workspace_id: string
    session_id: string
    title: string
    provider: string
    model: string
    messages: ChatMessageItem[]
  }) =>
    req<{ ok: boolean; session: ChatSessionDetail }>('/api/sessions', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getSession: (sessionId: string, workspace: string) =>
    req<ChatSessionDetail>(`/api/sessions/${encodeURIComponent(sessionId)}?workspace_id=${encodeURIComponent(workspace)}`),
  deleteSession: (sessionId: string, workspace: string) =>
    req<{ ok: boolean }>(`/api/sessions/${encodeURIComponent(sessionId)}?workspace_id=${encodeURIComponent(workspace)}`, { method: 'DELETE' }),
  resetSessionProvider: (
    sessionId: string,
    payload?: {
      messages?: ChatMessageItem[]
      title?: string
      provider?: string
      model?: string
    },
  ) =>
    req<{ ok: boolean; session_id: string; provider_reset: boolean }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/reset-provider`,
      {
        method: 'POST',
        body: JSON.stringify(payload || {}),
      },
    ),
  acceptTurn: (
    turnId: string,
    accepted_files?: string[],
    file_overrides?: Record<string, string>,
    force = false,
  ) =>
    req<{
      ok: boolean
      written_files: string[]
      conflicts: string[]
      compile_result?: CompileResult
      partial?: boolean
      remaining_diff?: TurnDiffResponse | null
      build_error?: string
    }>(`/api/turns/${encodeURIComponent(turnId)}/accept`, {
      method: 'POST',
      body: JSON.stringify({
        accepted_files: accepted_files ?? null,
        file_overrides: file_overrides ?? {},
        force,
      }),
    }),
  rejectTurn: (turnId: string) =>
    req<{ ok: boolean; turn_id: string; status: string; has_accepted_files?: boolean }>(
      `/api/turns/${encodeURIComponent(turnId)}/reject`,
      { method: 'POST' },
    ),
  getSelection: () =>
    req<{
      has_selection: boolean
      doc_revision: number
      selection: ActiveSelectionState | null
    }>('/api/selection'),
  setSelection: (sel: ActiveSelectionState) =>
    req<{ ok: boolean; selection: ActiveSelectionState }>('/api/selection', {
      method: 'PUT',
      body: JSON.stringify(sel),
    }),
  clearSelection: () =>
    req<{ ok: boolean }>('/api/selection', { method: 'DELETE' }),
}

export function createEventsSocket(
  onEvent: (type: string, payload: any) => void,
  options?: {
    onOpen?: () => void
    onStatusChange?: (connected: boolean) => void
  },
): {
  send: (action: string, payload?: any) => boolean
  isConnected: () => boolean
  close: () => void
} {
  let ws: WebSocket | null = null
  let closed = false

  const connect = () => {
    if (closed) return
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${proto}//${window.location.host}/ws/events`
    ws = new WebSocket(url)
    ws.onopen = () => {
      options?.onStatusChange?.(true)
      options?.onOpen?.()
    }
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data)
        onEvent(msg.type, msg.payload || {})
      } catch {
        // ignore malformed packets
      }
    }
    ws.onerror = () => {
      options?.onStatusChange?.(false)
    }
    ws.onclose = () => {
      options?.onStatusChange?.(false)
      if (!closed) {
        window.setTimeout(connect, 1800)
      }
    }
  }

  connect()

  return {
    send: (action: string, payload?: any) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ action, payload, workspace_id: workspaceId }))
          return true
        } catch {
          return false
        }
      }
      return false
    },
    isConnected: () => Boolean(ws && ws.readyState === WebSocket.OPEN),
    close: () => {
      closed = true
      options?.onStatusChange?.(false)
      ws?.close()
    },
  }
}
