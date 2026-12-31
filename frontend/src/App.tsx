import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { readingKey, readState, saveState } from './utils/readingState'
import { rememberChoice, resolveChoice, restoredChoice, type AgentChoice } from './utils/agentChoice'
import { chatDraftKey, discardChatDraft } from './utils/chatDraft'
import { useDraftRecovery } from './utils/drafts'
import { Group, Panel, Separator, useDefaultLayout, useGroupRef } from 'react-resizable-panels'
import { ShieldAlert, WifiOff } from 'lucide-react'
import { AgentPane } from './components/AgentPane'
import { BuildInspector } from './components/BuildInspector'
import { CommandPalette } from './components/CommandPalette'
import { GlossaryModal } from './components/GlossaryModal'
import { LeftSidebar, type SidebarTab } from './components/LeftSidebar'
import { MarkPopover } from './components/MarkPopover'
import { PdfPane } from './components/PdfPane'
import { ProjectSettingsModal } from './components/ProjectSettingsModal'
import { SettingsModal, type SettingsTab } from './components/SettingsModal'
import type { SourceDraftEntry } from './components/SourcePane'
import { TopBar } from './components/TopBar'
import { TranslationPane } from './components/TranslationPane'
import { UpdateModal } from './components/UpdateModal'
import { api, createEventsSocket } from './services/api'
import type {
  ActiveSelectionState,
  AppearanceSettings,
  BibEntry,
  ChatAttachment,
  ChatMessageItem,
  ChatSessionMeta,
  CheckFinding,
  CompileResult,
  DocumentBlockView,
  GlobalSettings,
  HighlightBox,
  MarkDraft,
  MarkItem,
  PdfColorMode,
  PendingPermissionRequest,
  PermissionDecision,
  PermissionMode,
  ProjectFigureAsset,
  ProjectInfo,
  ProviderInfo,
  ProviderQuota,
  ProviderUsageSnapshot,
  QueuedAgentMessage,
  SelectionContext,
  SlashCommandTemplate,
  TurnDiffResponse,
  UndoableTurnInfo,
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateInstallerDownloadResponse,
  WorkspaceProjectItem,
  WorkspaceSnapshot,
} from './types'
import { dispatchTaskNotification } from './utils/notifications'
import { matchesShortcut } from './utils/shortcuts'
import {
  canDispatchQueuedMessage,
  dispatchQueueHead,
  acknowledgeQueueHead,
  findRetryUserMessageIndex,
  findTruncatedPendingTurnId,
  reconcileActiveTurnState,
  resetBranchBeforeResend,
} from './utils/turnSync'

interface SendOverride {
  workspaceId?: string
  sessionId?: string
  provider?: string
  model?: string
  effort?: string
  permissionMode?: PermissionMode
  queueId?: string
  branch?: { messages: ChatMessageItem[]; title: string }
  discardId?: string
  onReceipt?: (ok: boolean) => void
}

const EMPTY_MACROS: Record<string, string> = {}
const EMPTY_FILES: string[] = []
const EMPTY_SLASH_COMMANDS: SlashCommandTemplate[] = []
const PROVIDERS_CACHE_KEY = 'pw_cached_providers_v2'

function readCachedProviders(): ProviderInfo[] {
  try {
    const raw = localStorage.getItem(PROVIDERS_CACHE_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    return Array.isArray(parsed) ? (parsed as ProviderInfo[]) : []
  } catch {
    return []
  }
}

function writeCachedProviders(provs: ProviderInfo[]): void {
  try {
    localStorage.setItem(PROVIDERS_CACHE_KEY, JSON.stringify(provs))
  } catch {
    // ignore storage quota errors
  }
}

function resolveSystemTheme(): 'light' | 'dark' {
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

// Load the local editor and its worker only when entering Source or Diff.
const SourcePane = lazy(async () => {
  await import('./lib/monacoSetup')
  return { default: (await import('./components/SourcePane')).SourcePane }
})
const DiffPane = lazy(async () => {
  await import('./lib/monacoSetup')
  return { default: (await import('./components/DiffPane')).DiffPane }
})

export default function App() {
  const [settings, setSettings] = useState<GlobalSettings | null>(null)
  const [systemTheme, setSystemTheme] = useState<'light' | 'dark'>(resolveSystemTheme)

  const [project, setProject] = useState<ProjectInfo | null>(null)
  const [workspaces, setWorkspaces] = useState<WorkspaceProjectItem[]>([])
  const [paperSummary, setPaperSummary] = useState('')
  const [blocks, setBlocks] = useState<DocumentBlockView[]>([])
  const [bibEntries, setBibEntries] = useState<BibEntry[]>([])
  const [projectFigures, setProjectFigures] = useState<ProjectFigureAsset[]>([])
  const [sessions, setSessions] = useState<ChatSessionMeta[]>([])
  const [undoableTurn, setUndoableTurn] = useState<UndoableTurnInfo | null>(null)
  const [undoBusy, setUndoBusy] = useState(false)

  const [providers, setProviders] = useState<ProviderInfo[]>(() => readCachedProviders())
  const [quotas, setQuotas] = useState<Record<string, ProviderQuota>>({})
  const [providerUsage, setProviderUsage] = useState<ProviderUsageSnapshot | null>(null)

  const [wanted, setWanted] = useState<AgentChoice>()
  const { provider: selectedProvider, model: selectedModel, effort } = useMemo(
    () => resolveChoice(providers, wanted), [providers, wanted],
  )
  const [agentMode, setAgentMode] = useState<'edit' | 'ask'>('edit')

  const [compiling, setCompiling] = useState(false)
  const [translating, setTranslating] = useState(false)
  const [lastCompile, setLastCompile] = useState<CompileResult | null>(null)

  const [middleMode, setMiddleMode] = useState<'translation' | 'diff' | 'source'>('translation')
  const [mcpMode, setMcpMode] = useState(false)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [sidebarTab, setSidebarTab] = useState<SidebarTab>('outline')
  const [scrollSyncLocked, setScrollSyncLocked] = useState(false)
  const [glossaryOpen, setGlossaryOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [settingsInitialTab, setSettingsInitialTab] = useState<SettingsTab>('general')
  const [projectSettingsOpen, setProjectSettingsOpen] = useState(false)
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false)
  const [buildInspectorOpen, setBuildInspectorOpen] = useState(false)
  const [sourceJumpTarget, setSourceJumpTarget] = useState<{
    file: string
    line: number
    seq: number
  } | null>(null)
  const [sendSignal, setSendSignal] = useState(0)

  const [highlightBoxes, setHighlightBoxes] = useState<HighlightBox[]>([])
  const [pdfScrollTarget, setPdfScrollTarget] = useState<{
    page: number
    top: number
    seq: number
  } | null>(null)
  const locationRequest = useRef<AbortController | null>(null)
  useEffect(() => {
    setHighlightBoxes([])
    setPdfScrollTarget(null)
    return () => locationRequest.current?.abort()
  }, [project?.workspace_id, project?.main_tex, project?.pdf_version, project?.pdf_ready])
  const approvalRevision = useRef(0)
  useEffect(() => {
    setPendingPermissions((prev) => prev.filter((p) => p.workspace_id === project?.workspace_id))
  }, [project?.workspace_id])
  const [activeBlockId, setActiveBlockId] = useState('')
  const [contextChip, setContextChip] = useState<SelectionContext | null>(null)
  const [lockedSelection, setLockedSelection] = useState<ActiveSelectionState | null>(null)
  const [marks, setMarks] = useState<MarkItem[]>([])
  const [activeMarkId, setActiveMarkId] = useState<number | null>(null)
  const [markDraft, setMarkDraft] = useState<MarkDraft | null>(null)

  const [messages, setMessages] = useState<ChatMessageItem[]>([])
  const [queuedMessages, setQueuedMessages] = useState<QueuedAgentMessage[]>([])
  const [permissionMode, setPermissionMode] = useState<PermissionMode>('workspace-auto')
  const [pendingPermissions, setPendingPermissions] = useState<PendingPermissionRequest[]>([])
  const [interruptedChat, setInterruptedChat] = useState<{
    workspace: string; turn: string; session_id: string; prompt: string
  } | null>(null)
  const [agentRunning, setAgentRunning] = useState(false)
  const [sessionId, setSessionId] = useState<string>('')
  const [restoringChat, setRestoringChat] = useState(false)

  const [pendingDiff, setPendingDiff] = useState<TurnDiffResponse | null>(null)
  const [pendingDiffSource, setPendingDiffSource] = useState<string>('')
  const [diffOverrides, setDiffOverrides] = useState<Record<string, string>>({})
  const [diffOverridesVerified, setDiffOverridesVerified] = useState<boolean>(true)
  const [sourceDrafts, setSourceDrafts] = useState<Record<string, SourceDraftEntry>>({})
  const [diffBusy, setDiffBusy] = useState(false)
  const [wsConnected, setWsConnected] = useState(false)
  const [trustBusy, setTrustBusy] = useState(false)
  const [toast, setToast] = useState<string>('')
  const [updateInfo, setUpdateInfo] = useState<UpdateCheckResponse | null>(null)
  const [updateModalOpen, setUpdateModalOpen] = useState(false)
  const [checkingUpdates, setCheckingUpdates] = useState(false)
  const [applyingUpdate, setApplyingUpdate] = useState(false)
  const [updateApplyResult, setUpdateApplyResult] = useState<UpdateApplyResponse | null>(null)
  const [downloadingInstaller, setDownloadingInstaller] = useState(false)
  const [installerResult, setInstallerResult] = useState<UpdateInstallerDownloadResponse | null>(null)
  const didAutoCheckUpdateRef = useRef(false)

  const wsRef = useRef<{
    send: (action: string, payload?: any) => boolean
    isConnected: () => boolean
    close: () => void
  } | null>(null)
  const streamingMsgIdRef = useRef<string>('')
  const pendingDiffRef = useRef(pendingDiff)
  pendingDiffRef.current = pendingDiff
  const diffOverridesRef = useRef(diffOverrides)
  diffOverridesRef.current = diffOverrides
  const runningTurn = useRef("")
  const projectRef = useRef(project)
  projectRef.current = project
  const selectedProviderRef = useRef(selectedProvider)
  selectedProviderRef.current = selectedProvider
  const selectedModelRef = useRef(selectedModel)
  selectedModelRef.current = selectedModel
  const effortRef = useRef(effort)
  effortRef.current = effort
  const permissionModeRef = useRef(permissionMode)
  permissionModeRef.current = permissionMode
  const settingsRef = useRef(settings)
  settingsRef.current = settings
  const messagesRef = useRef(messages)
  messagesRef.current = messages
  const queuedMessagesRef = useRef(queuedMessages)
  queuedMessagesRef.current = queuedMessages
  const dequeueTimerRef = useRef<number | null>(null)
  const snapshotSeqRef = useRef(0)
  const activeWorkspaceIdRef = useRef('')
  const chatGeneration = useRef(0)
  const restoredWorkspace = useRef('')
  const unchangedHistory = useRef<ChatMessageItem[] | null>(null)
  const pendingSession = useRef('')
  const restoreAccess = useCallback((root: string, sid: string, pending = '') => {
    pendingSession.current = sid ? '' : pending
    const target = sid || pending
    setPermissionMode(target && window.paperDesktop?.access?.(root, target) ? 'full-access' : 'workspace-auto')
  }, [])
  const selectChat = useCallback((sid: string) => {
    const root = projectRef.current?.root_dir || ''
    if (pendingSession.current && sid !== pendingSession.current) {
      window.paperDesktop?.access?.(root, pendingSession.current, true)
    }
    if (!sid || sid !== pendingSession.current) restoreAccess(root, sid)
    pendingSession.current = ''
    chatGeneration.current++
    restoredWorkspace.current = activeWorkspaceIdRef.current
    saveState(readingKey('chat', projectRef.current?.root_dir), { session: sid })
    setRestoringChat(false)
    setSessionId(sid)
  }, [restoreAccess])
  const branchActionBusyRef = useRef(false)
  const awaitingAdmission = useRef<{
    id: string; sid: string; workspace: string; finish: (ok: boolean) => void
  } | null>(null)
  const lastLocalSteerRef = useRef<{ turnId: string; ts: number } | null>(null)
  const handleSendAgentRef = useRef<
    (
      prompt: string,
      markIds?: number[],
      modeOverride?: 'edit' | 'ask',
      contextOverride?: SelectionContext | null,
      attachmentsOverride?: ChatAttachment[],
      executionOverride?: SendOverride,
    ) => boolean
  >(() => false)

  const clearPendingDequeueTimer = useCallback(() => {
    if (dequeueTimerRef.current !== null) {
      window.clearTimeout(dequeueTimerRef.current)
      dequeueTimerRef.current = null
    }
  }, [])

  useEffect(() => () => clearPendingDequeueTimer(), [clearPendingDequeueTimer])
  const sessionIdRef = useRef(sessionId)
  sessionIdRef.current = sessionId
  const blocksRef = useRef(blocks)
  blocksRef.current = blocks
  const middleModeRef = useRef(middleMode)
  middleModeRef.current = middleMode
  const mcpModeRef = useRef(mcpMode)
  mcpModeRef.current = mcpMode
  const activeMarkIdRef = useRef(activeMarkId)
  activeMarkIdRef.current = activeMarkId
  const providersRef = useRef(providers)
  providersRef.current = providers

  const blocksWithPdfCoords = useMemo(
    () =>
      blocks
        .filter((b) => (b.pdf_page ?? 0) > 0)
        .map((b) => ({ block_id: b.block_id, page: b.pdf_page!, top: b.pdf_top ?? 0 }))
        .sort((a, b) => (a.page !== b.page ? a.page - b.page : a.top - b.top)),
    [blocks],
  )
  const blocksWithPdfCoordsRef = useRef(blocksWithPdfCoords)
  blocksWithPdfCoordsRef.current = blocksWithPdfCoords

  // Optimistic appearance persistence debounce refs
  const pendingAppearancePatchRef = useRef<Partial<AppearanceSettings>>({})
  const appearanceSaveTimerRef = useRef<number | null>(null)
  const appearanceSaveSeqRef = useRef(0)
  useEffect(() => {
    return () => {
      if (appearanceSaveTimerRef.current !== null) {
        window.clearTimeout(appearanceSaveTimerRef.current)
      }
    }
  }, [])

  const group3Ref = useGroupRef()
  const group2Ref = useGroupRef()
  const layout3 = useDefaultLayout({ id: 'pw-layout-v4-3pane', storage: localStorage })
  const layout2 = useDefaultLayout({ id: 'pw-layout-v4-2pane', storage: localStorage })

  const resetLayout = () => {
    if (mcpMode) {
      group2Ref.current?.setLayout({ pdf: 50, middle: 50 })
    } else {
      group3Ref.current?.setLayout({ pdf: 40, middle: 35, agent: 25 })
    }
  }

  const bibMap = useMemo(() => {
    const map: Record<string, BibEntry> = {}
    for (const e of bibEntries) {
      map[e.key] = e
    }
    return map
  }, [bibEntries])

  useEffect(() => {
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)')
    if (!mq) return
    const handler = (ev: MediaQueryListEvent) => setSystemTheme(ev.matches ? 'dark' : 'light')
    mq.addEventListener('change', handler)
    return () => mq.removeEventListener('change', handler)
  }, [])

  const themePref = settings?.appearance.theme ?? 'system'
  const effectiveTheme: 'light' | 'dark' = themePref === 'system' ? systemTheme : themePref
  const lang = settings?.general.ui_language ?? 'zh'
  const uiZoom = settings?.appearance.ui_zoom ?? 100

  useEffect(() => {
    document.documentElement.classList.toggle('dark', effectiveTheme === 'dark')
    window.paperDesktop?.setTitleBarTheme(effectiveTheme)
  }, [effectiveTheme])

  // Apply global UI zoom (90% - 130%) via Electron native webFrame or browser CSS zoom
  useEffect(() => {
    const clamped = Math.max(90, Math.min(130, uiZoom))
    if (window.paperDesktop?.setUiZoom) {
      window.paperDesktop.setUiZoom(clamped)
    } else {
      ;(document.documentElement.style as any).zoom = clamped === 100 ? '' : `${clamped}%`
    }
  }, [uiZoom])

  const showToast = useCallback((text: string) => {
    setToast(text)
    window.setTimeout(() => setToast((cur) => (cur === text ? '' : cur)), 3800)
  }, [])

  const handlePermissionMode = useCallback(async (mode: PermissionMode) => {
    const root = projectRef.current?.root_dir
    const desktop = window.paperDesktop
    if (!root || restoringChat || permissionModeRef.current === mode) return
    const previous = sessionIdRef.current || pendingSession.current
    const generation = chatGeneration.current
    try {
      if (mode === 'full-access') {
        const sid = previous || 'sess_' + crypto.randomUUID()
        if (!await desktop?.enableAccess?.(root, sid)) return
        if (generation !== chatGeneration.current || root !== projectRef.current?.root_dir) {
          desktop?.access?.(root, sid, true)
          return
        }
        if (!sessionIdRef.current) {
          pendingSession.current = sid
          saveState(readingKey('chat', root), { session: '', pending: sid })
        }
      } else if (previous && permissionModeRef.current === 'full-access') {
        if (desktop?.access?.(root, previous, true) !== '') throw Error('无法撤销授权')
      }
      permissionModeRef.current = mode
      setPermissionMode(mode)
      if (runningTurn.current) showToast('权限已更改，从下一轮生效。当前任务需要停止后重新发送才能应用新权限。')
    } catch (error) {
      showToast(`切换权限失败：${error}`)
    }
  }, [showToast, restoringChat])

  const confirmDrafts = useDraftRecovery(project?.root_dir ?? '', project?.workspace_id ?? '',
    sourceDrafts, setSourceDrafts, showToast)

  const refreshWorkspaces = useCallback(async () => {
    try {
      const list = await api.listProjects()
      setWorkspaces(list)
      return list
    } catch {
      return []
    }
  }, [])

  const refreshMarks = useCallback(async () => {
    try {
      const list = await api.listMarks('active')
      setMarks(list)
      return list
    } catch {
      return []
    }
  }, [])

  useEffect(() => {
    if (project?.recovery_reports?.length) {
      showToast('恢复时发现其他编辑，已保留现稿。请查看工程 .paper-workbench/recovery 下的恢复记录。')
    }
  }, [project?.workspace_id, showToast])

  const refreshSessionsAndUndo = useCallback(async () => {
    try {
      const [sessList, undoRes] = await Promise.all([api.listSessions(), api.getLastUndoableTurn()])
      setSessions(sessList)
      setUndoableTurn(undoRes.available ? undoRes.turn : null)
    } catch {
      // ignore
    }
  }, [])

  const quotaRequests = useRef(new Map<string, Promise<void>>())
  const refreshQuota = useCallback((providerId: string, force = false) => {
    const existing = quotaRequests.current.get(providerId)
    if (existing) return existing
    const task = api.getProviderQuota(providerId, force).then(q => {
      setQuotas(prev => ({ ...prev, [providerId]: q }))
    }).catch(() => {
      setQuotas(prev => ({ ...prev, [providerId]: {
        provider_id: providerId, supported: true, plan_type: '', unlimited: false,
        session_input_tokens: 0, session_output_tokens: 0, summary: '', fetched_at: '',
        error: '配额查询失败，请检查连接后刷新。',
      } }))
    }).finally(() => { quotaRequests.current.delete(providerId) })
    quotaRequests.current.set(providerId, task)
    return task
  }, [])
  const refreshSettingsQuota = useCallback((id: string) => refreshQuota(id, true), [refreshQuota])

  const refreshProviders = useCallback(async (force = false) => {
    const provs = force ? await api.refreshProviders() : await api.listProviders()
    setProviders(provs)
    writeCachedProviders(provs)
    return provs
  }, [])

  const translationQueue = useRef(new Map<string, DocumentBlockView>())
  const translationFrame = useRef(0)
  const translatingCount = useRef(0)
  const activeTranslations = useRef(new Set<string>())
  const enqueueTranslations = useCallback((updates: DocumentBlockView[]) => {
    for (const block of updates) translationQueue.current.set(block.block_id, block)
    if (translationFrame.current) return
    translationFrame.current = requestAnimationFrame(() => {
      translationFrame.current = 0
      const queue = translationQueue.current
      translationQueue.current = new Map()
      setBlocks(prev => {
        let changed = false
        const next = prev.map(b => {
          const update = queue.get(b.block_id)
          if (!update || update.cache_key !== b.cache_key || update.raw_tex !== b.raw_tex) return b
          if (update.translation_status === b.translation_status && update.translated_text === b.translated_text &&
              update.integrity_warnings.join() === b.integrity_warnings.join()) return b
          changed = true
          // Keep the current source location, including after a line-only edit.
          const preserve = b.translated_text && (update.translation_status === 'error' || !update.integrity_ok)
          return { ...b, translation_status: update.translation_status, integrity_ok: update.integrity_ok,
            integrity_warnings: update.integrity_warnings,
            translated_text: preserve ? b.translated_text : update.translated_text,
            translated_segments: preserve ? b.translated_segments : update.translated_segments }
        })
        return changed ? next : prev
      })
    })
  }, [])
  useEffect(() => () => {
    cancelAnimationFrame(translationFrame.current)
    translationFrame.current = 0
    translationQueue.current.clear()
  }, [project?.workspace_id])

  const applyWorkspaceSnapshot = useCallback((snap: WorkspaceSnapshot) => {
    if (snap.workspace_id) {
      if (activeWorkspaceIdRef.current && snap.workspace_id !== activeWorkspaceIdRef.current) {
        return false
      }
      if (!activeWorkspaceIdRef.current) {
        activeWorkspaceIdRef.current = snap.workspace_id
      }
    }
    setProject(snap.project)
    setBlocks(snap.blocks)
    setMarks(snap.marks)
    setPaperSummary(snap.summary || '')
    setBibEntries(snap.bib_entries || [])
    setProjectFigures(snap.figures || [])
    setSessions(snap.sessions || [])
    if (snap.workspace_id && restoredWorkspace.current !== snap.workspace_id) {
      restoredWorkspace.current = snap.workspace_id
      const key = readingKey('chat', snap.project.root_dir)
      const chatState = readState(key)
      const saved = chatState.session
      const history = (snap.sessions || []).filter(s => s.message_count > 0)
      // An explicitly opened blank session is distinct from a first launch after upgrade.
      const sid = saved === '' ? '' : history.find(s => s.session_id === saved)?.session_id || history[0]?.session_id
      setWanted(restoredChoice(snap.project.root_dir, history.find(s => s.session_id === sid)))
      restoreAccess(snap.project.root_dir, '', saved === '' ? chatState.pending : '')
      const generation = ++chatGeneration.current
      setRestoringChat(Boolean(sid))
      if (sid) {
        api.getSession(sid, snap.workspace_id).then(detail => {
          if (generation !== chatGeneration.current || activeWorkspaceIdRef.current !== snap.workspace_id ||
              detail.session_id !== sid || messagesRef.current.length || sessionIdRef.current) return
          unchangedHistory.current = detail.messages
          restoreAccess(snap.project.root_dir, sid)
          setSessionId(sid)
          setMessages(detail.messages)
        }).catch(() => {
          if (generation === chatGeneration.current) showToast('上次会话加载失败，可从历史会话重新打开。')
        }).finally(() => {
          if (activeWorkspaceIdRef.current === snap.workspace_id) setRestoringChat(false)
        })
      }
    }
    setUndoableTurn(snap.last_undoable?.available ? snap.last_undoable.turn : null)
    return true
  }, [showToast, restoreAccess])

  const refreshProjectAndBlocks = useCallback(async () => {
    const seq = ++snapshotSeqRef.current
    const expectedWsId = activeWorkspaceIdRef.current
    const snap = await api.getWorkspaceSnapshot()
    if (seq !== snapshotSeqRef.current) {
      return null
    }
    if (expectedWsId && snap.workspace_id && snap.workspace_id !== expectedWsId) {
      return null
    }
    if (!applyWorkspaceSnapshot(snap)) {
      return null
    }
    return { info: snap.project, blks: snap.blocks, mks: snap.marks }
  }, [applyWorkspaceSnapshot])

  const openDiffForTurn = useCallback(
    async (turnId: string, sourceLabel = '') => {
      try {
        const diff = await api.getTurnDiff(turnId)
        setPendingDiff(diff)
        setPendingDiffSource(sourceLabel)
        setDiffOverrides({})
        setDiffOverridesVerified(diff.build_status === 'ok')
        setMiddleMode('diff')
      } catch (err) {
        showToast(`无法加载 Diff: ${err}`)
      }
    },
    [showToast],
  )

  const syncActiveTurnState = useCallback(async (permissionsOnly = false) => {
    const workspace = activeWorkspaceIdRef.current
    const revision = ++approvalRevision.current
    try {
      const state = await api.getActiveTurn()
      if (workspace !== activeWorkspaceIdRef.current || revision !== approvalRevision.current) return
      const requests = state.has_running && Array.isArray(state.pending_permissions)
        ? state.pending_permissions : []
      setPendingPermissions(requests)
      if (requests.length) setMcpMode(false)
      if (permissionsOnly) return
      const action = reconcileActiveTurnState(state, pendingDiffRef.current)
      runningTurn.current = state.running_turn_id || ''
      setAgentRunning(action.running)
      if (!streamingMsgIdRef.current && state.running_chat && state.running_turn_id && workspace) {
        setInterruptedChat({ ...state.running_chat, workspace, turn: state.running_turn_id })
      }
      if (action.kind === 'open_diff') {
        await openDiffForTurn(action.turnId, action.sourceLabel)
      } else if (action.kind === 'clear_stale_pending_diff') {
        setPendingDiff(null)
        setDiffOverrides({})
        setDiffOverridesVerified(true)
        setMiddleMode((prev) => (prev === 'diff' ? 'translation' : prev))
      }
    } catch {
      // ignore transient reconnect probe failure
    }
  }, [openDiffForTurn])

  // Only reattach to the original conversation after its history has loaded.
  useEffect(() => {
    if (!interruptedChat || restoringChat || !agentRunning || streamingMsgIdRef.current) return
    const { workspace, turn, session_id: sid, prompt } = interruptedChat
    if (!sid || workspace !== project?.workspace_id || turn !== runningTurn.current) return
    if (sid !== sessionId) {
      if (sessionId || messagesRef.current.length || sessions.some((s) => s.session_id === sid && s.message_count)) return
      if (readState(readingKey('chat', project.root_dir)).session !== sid) return
      selectChat(sid)
    }
    const mid = `asst_recovered_${turn}`
    streamingMsgIdRef.current = mid
    setMessages((prev) => {
      const tail = prev.at(-1)
      const history = tail?.role === 'assistant' && tail.turnId === turn ? prev.slice(0, -1) : prev
      const last = history.at(-1)
      const next = [...history]
      if (last?.role !== 'user' || last.text !== prompt) {
        next.push({ id: `usr_recovered_${turn}`, role: 'user', text: prompt })
      }
      next.push({ id: mid, role: 'assistant', turnId: turn, text: '', status: 'streaming' })
      return next
    })
    setInterruptedChat(null)
  }, [interruptedChat, restoringChat, agentRunning, project, sessionId, sessions, selectChat])

  // A reconnect or a suspended tab can miss a request or resolution.
  useEffect(() => {
    if (!agentRunning) return
    const refresh = () => { if (!document.hidden) void syncActiveTurnState(true) }
    window.addEventListener('focus', refresh)
    const timer = window.setInterval(refresh, 10000)
    return () => {
      window.removeEventListener('focus', refresh)
      window.clearInterval(timer)
    }
  }, [agentRunning, syncActiveTurnState])

  const persistCurrentSession = useCallback(
    async (msgs: ChatMessageItem[], sid: string) => {
      if (!msgs.length || !sid || msgs === unchangedHistory.current) return
      const workspace = activeWorkspaceIdRef.current
      if (!workspace || workspace !== projectRef.current?.workspace_id) return
      const firstUser = msgs.find((m) => m.role === 'user')?.text || '短会话记录'
      try {
        await api.saveSession({
          workspace_id: workspace,
          session_id: sid,
          title: firstUser.slice(0, 60),
          provider: selectedProviderRef.current,
          model: selectedModelRef.current,
          messages: msgs,
        })
        if (workspace !== activeWorkspaceIdRef.current) return
        const list = await api.listSessions()
        if (workspace === activeWorkspaceIdRef.current) setSessions(list)
      } catch {
        // ignore persistence hiccups
      }
    },
    [],
  )

  // Live events and reconnect snapshots share a single, privacy-safe notification path.
  const notifiedApprovals = useRef(new Set<string>())
  useEffect(() => {
    if (!project?.workspace_id) return
    const seen = notifiedApprovals.current
    for (const request of pendingPermissions) {
      if (request.workspace_id !== project.workspace_id || seen.has(request.request_id)) continue
      if (request.expires_at && Date.parse(request.expires_at) <= Date.now()) continue
      // Keep only opaque IDs in this tab so a reload cannot alert twice.
      const key = 'pw:approval-notices:' + project.workspace_id
      try {
        const ids = JSON.parse(sessionStorage.getItem(key) || '[]')
        if (Array.isArray(ids)) {
          if (ids.includes(request.request_id)) {
            seen.add(request.request_id)
            continue
          }
          sessionStorage.setItem(key, JSON.stringify([...ids.slice(-127), request.request_id]))
        }
      } catch { /* the in-memory guard still applies */ }
      seen.add(request.request_id)
      if (seen.size > 512) seen.delete(seen.values().next().value!)
      void dispatchTaskNotification({
        settings: settings?.notifications, event: 'permission', action: 'agent',
        title: 'Paper Workbench · 等待授权',
        body: 'Agent 正在等待你审批一项操作，点击查看详情。',
        turnId: request.turn_id, onBrowserClick: () => setMcpMode(false),
      }).catch(() => {})
    }
  }, [pendingPermissions, project?.workspace_id, settings])

  // Handle native Electron notification click -> restore window & focus Diff or Agent
  useEffect(() => {
    if (!window.paperDesktop?.onNotificationClick) return
    return window.paperDesktop.onNotificationClick((data) => {
      if (data.action === 'diff' && data.turnId) {
        openDiffForTurn(data.turnId)
      } else if (data.action === 'agent') {
        setMcpMode(false)
      }
    })
  }, [openDiffForTurn])

  const reloadTranslations = useCallback(async () => {
    const next = await api.getBlocks()
    setBlocks(next)
  }, [])

  const handleSaveSettings = useCallback(
    async (patch: Record<string, any>): Promise<GlobalSettings> => {
      const updated = await api.updateSettings(patch)
      setSettings(updated)
      if (patch.translation?.provider || patch.general?.translation_target_language) {
        await reloadTranslations().catch(() => showToast('设置已保存，译文状态刷新失败。'))
      }
      api
        .getProject()
        .then((info) => setProject(info))
        .catch(() => {})
      if (patch.providers) {
        refreshProviders(true).catch(() => {})
      }
      return updated
    },
    [refreshProviders, reloadTranslations, showToast],
  )

  const handleCheckUpdates = useCallback(
    async (silent = false): Promise<UpdateCheckResponse | null> => {
      setCheckingUpdates(true)
      try {
        const res = await api.checkUpdates()
        setInstallerResult(null)
        setUpdateInfo(res)
        if (!silent) {
          if (!res.ok) {
            showToast(res.error || '检查更新失败，请检查网络连接')
          } else if (res.has_update) {
            setUpdateApplyResult(null)
            setUpdateModalOpen(true)
          } else {
            showToast(res.message || `当前已是最新版本 v${res.current_version}`)
          }
        } else if (res.ok && res.has_update) {
          const skipped = (res.skipped_version || '').trim().replace(/^v/i, '')
          const latest = (res.latest_version || '').trim().replace(/^v/i, '')
          if (!skipped || skipped !== latest) {
            setUpdateApplyResult(null)
            setUpdateModalOpen(true)
          }
        }
        return res
      } catch (err) {
        if (!silent) showToast(`检查更新失败: ${err}`)
        return null
      } finally {
        setCheckingUpdates(false)
      }
    },
    [showToast],
  )

  const handleApplyUpdate = useCallback(async () => {
    if (!updateInfo) return
    if (!confirmDrafts()) return
    setApplyingUpdate(true)
    setUpdateApplyResult(null)
    try {
      const res = await api.applyUpdate(updateInfo.tag_name)
      setUpdateApplyResult(res)
      if (res.ok) {
        showToast(
          res.already_up_to_date
            ? `本地代码已处于 v${res.updated_to}`
            : `已更新至 v${res.updated_to}，重启应用即可生效`,
        )
      } else {
        showToast(res.error || '自动更新失败')
      }
    } catch (err) {
      const msg = String(err)
      setUpdateApplyResult({
        ok: false,
        previous_version: updateInfo.current_version,
        updated_to: updateInfo.current_version,
        needs_restart: false,
        steps: [],
        error: msg,
      })
      showToast(`更新异常: ${msg}`)
    } finally {
      setApplyingUpdate(false)
    }
  }, [showToast, updateInfo, confirmDrafts])

  const handleDownloadInstaller = useCallback(async () => {
    if (!updateInfo) return
    setDownloadingInstaller(true)
    setInstallerResult(null)
    try {
      const res = await api.downloadInstaller(updateInfo)
      setInstallerResult(res)
      if (res.ok && res.verified) {
        showToast(`安装包 ${res.file_name} 下载完成且 SHA-256 校验通过`)
      } else {
        showToast(res.error || '安装包下载或校验失败')
      }
    } catch (err) {
      const msg = String(err)
      setInstallerResult({
        ok: false,
        verified: false,
        current_version: updateInfo.current_version,
        latest_version: updateInfo.latest_version,
        error: msg,
      })
      showToast(`下载安装包异常: ${msg}`)
    } finally {
      setDownloadingInstaller(false)
    }
  }, [showToast, updateInfo])

  const handleSkipUpdateVersion = useCallback(
    async (version: string) => {
      try {
        await api.skipUpdate(version)
        setSettings((prev) =>
          prev
            ? {
                ...prev,
                updates: {
                  auto_check_on_startup: prev.updates?.auto_check_on_startup ?? true,
                  github_repo: prev.updates?.github_repo || 'Gaviniar/PaperWorkbench',
                  skipped_version: version,
                },
              }
            : prev,
        )
        setUpdateModalOpen(false)
        showToast(`已跳过 v${version} 的启动提醒，仍可在设置中随时手动检查更新`)
      } catch (err) {
        showToast(`保存跳过状态失败: ${err}`)
      }
    },
    [showToast],
  )

  // Automatically check GitHub Releases once on startup (non-blocking) when enabled in settings
  useEffect(() => {
    if (!settings || didAutoCheckUpdateRef.current) return
    didAutoCheckUpdateRef.current = true
    if (settings.updates?.auto_check_on_startup === false) return
    const timer = window.setTimeout(() => {
      handleCheckUpdates(true).catch(() => {})
    }, 1500)
    return () => window.clearTimeout(timer)
  }, [settings, handleCheckUpdates])

  useEffect(() => {
    if (providers.find(p => p.id === selectedProvider)?.supports_quota) {
      void refreshQuota(selectedProvider, false).catch(() => {})
    }
  }, [providers, selectedProvider, refreshQuota])

  // 2-Stage Progressive Boot:
  // Stage 1 loads settings + aggregated workspace snapshot + projects + selection for instant first paint;
  // Stage 2 refreshes external CLI providers & live quota in the background without blocking PDF/text rendering.
  useEffect(() => {
    let cancelled = false
    const boot = async () => {
      try {
        const [gs, snap, wsList, selRes] = await Promise.all([
          api.getSettings().catch(() => null),
          api.getWorkspaceSnapshot(),
          api.listProjects().catch(() => []),
          api.getSelection().catch(() => null),
        ])
        if (cancelled || !applyWorkspaceSnapshot(snap)) return
        if (gs) setSettings(gs)
        if (snap.restore_failed) showToast('上次工程暂时无法打开，已保留记录。请检查目录和主文件，下次启动会重试。')
        else if (!gs) showToast('设置读取失败，请稍后重试。')
        setWorkspaces(wsList)
        if (selRes?.selection?.locked) {
          setLockedSelection(selRes.selection)
        }

        // Stage 2: non-blocking background refresh of external Agent CLIs & live quotas
        api
          .listProviders()
          .then((provs) => {
            if (cancelled) return
            setProviders(provs)
            writeCachedProviders(provs)
          })
          .catch(() => {})

        await syncActiveTurnState()
        // Security gate: only auto-compile on boot when the workspace is explicitly trusted
        if (!cancelled && snap.workspace_id === activeWorkspaceIdRef.current && !snap.project.pdf_ready && snap.project.trusted_workspace) {
          setCompiling(true)
          try {
            const res = await api.compile(undefined, true)
            setLastCompile(res)
            await refreshProjectAndBlocks()
          } finally {
            setCompiling(false)
          }
        }
      } catch (err) {
        if (!cancelled) showToast(`初始化失败: ${err}`)
      }
    }
    boot()
    return () => {
      cancelled = true
    }
  }, [applyWorkspaceSnapshot, refreshProjectAndBlocks, refreshQuota, showToast, syncActiveTurnState])

  const appendSteerBubble = useCallback(
    (
      turnId: string,
      text: string,
      chip: SelectionContext | null,
      extraHasContent = false,
      attachments: ChatAttachment[] = [],
    ) => {
      const userSteerMsg: ChatMessageItem = {
        id: `usr_steer_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`,
        role: 'user',
        text,
        steered: true,
        contextChip: chip,
        attachments: attachments.length > 0 ? attachments : undefined,
      }
      const curMid = streamingMsgIdRef.current
      const curMsg = curMid ? messagesRef.current.find((m) => m.id === curMid) : undefined
      const hasContent =
        extraHasContent ||
        Boolean(
          curMsg &&
            ((curMsg.text && curMsg.text.trim()) ||
              (curMsg.thoughts && curMsg.thoughts.trim()) ||
              (curMsg.tools && curMsg.tools.length > 0) ||
              (curMsg.checkFindings && curMsg.checkFindings.length > 0)),
        )
      const nextMid = hasContent
        ? `asst_steer_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`
        : ''
      if (nextMid) {
        streamingMsgIdRef.current = nextMid
      }
      setMessages((prev) => {
        if (!curMid) return [...prev, userSteerMsg]
        const idx = prev.findIndex((m) => m.id === curMid)
        if (idx < 0) return [...prev, userSteerMsg]
        if (!nextMid) {
          return [...prev.slice(0, idx), userSteerMsg, ...prev.slice(idx)]
        }
        const nextAsst: ChatMessageItem = {
          id: nextMid,
          role: 'assistant',
          text: '',
          thoughts: '',
          tools: [],
          checkFindings: [],
          turnId,
          status: 'streaming',
        }
        return [
          ...prev.slice(0, idx),
          { ...prev[idx], status: 'done' },
          userSteerMsg,
          nextAsst,
          ...prev.slice(idx + 1),
        ]
      })
    },
    [],
  )

  // WebSocket real-time hub (with rAF coalescing for message_delta & thought fragments)
  useEffect(() => {
    let pendingText = ''
    let pendingThoughts = ''
    let streamRafId: number | null = null
    let streamTimerId: number | null = null

    const cancelPendingStreamFlush = () => {
      if (streamRafId !== null) {
        cancelAnimationFrame(streamRafId)
        streamRafId = null
      }
      if (streamTimerId !== null) {
        window.clearTimeout(streamTimerId)
        streamTimerId = null
      }
    }

    const flushStreamBuffer = (): boolean => {
      cancelPendingStreamFlush()
      const textChunk = pendingText
      const thoughtChunk = pendingThoughts
      pendingText = ''
      pendingThoughts = ''
      const mid = streamingMsgIdRef.current
      if (!mid || (!textChunk && !thoughtChunk)) return false
      const now = Date.now()
      setMessages((prev) =>
        prev.map((m) => {
          if (m.id !== mid) return m
          const startedAt =
            m.thoughtStartedAt ?? (thoughtChunk ? now : undefined)
          const finishThinking = Boolean(
            textChunk && startedAt && !m.thoughtDone,
          )
          return {
            ...m,
            text: textChunk ? m.text + textChunk : m.text,
            thoughts: thoughtChunk ? (m.thoughts || '') + thoughtChunk : m.thoughts,
            thoughtStartedAt: startedAt,
            thoughtDone: finishThinking ? true : m.thoughtDone,
            thoughtDurationMs: finishThinking
              ? Math.max(100, now - startedAt!)
              : m.thoughtDurationMs,
          }
        }),
      )
      return true
    }

    const scheduleStreamFlush = () => {
      if (streamRafId !== null || streamTimerId !== null) return
      if (typeof document !== 'undefined' && document.hidden) {
        streamTimerId = window.setTimeout(flushStreamBuffer, 32)
      } else {
        streamRafId = requestAnimationFrame(flushStreamBuffer)
      }
    }

    const sock = createEventsSocket(
      (type, payload) => {
      if (type === 'turn_admitted' || (type === 'error' && payload.request_id)) {
        const pending = awaitingAdmission.current
        if (!pending || pending.id !== payload.request_id) return
        awaitingAdmission.current = null
        const ok = type === 'turn_admitted' && !!payload.turn_id &&
          pending.workspace === projectRef.current?.workspace_id && pending.sid === sessionIdRef.current
        pending.finish(ok)
        if (!ok) showToast(payload.message || '未确认接收，已保留原消息，请检查后重试。')
        return
      }
      // Ignore project-scoped broadcast events belonging to another workspace
      if (payload?.workspace_id && projectRef.current && payload.workspace_id !== projectRef.current.workspace_id) return
      if (payload?.project_root && projectRef.current?.root_dir) {
        const evRoot = String(payload.project_root).toLowerCase()
        const curRoot = String(projectRef.current.root_dir).toLowerCase()
        if (evRoot !== curRoot) return
      }
      if (type === 'settings_updated') {
        setSettings(payload as GlobalSettings)
        return
      }
      if (type === 'quota_updated' && payload?.provider_id) {
        setQuotas((prev) => ({ ...prev, [payload.provider_id]: payload as ProviderQuota }))
        return
      }
      if (type === 'usage_updated' && payload?.provider_id) {
        const incoming = payload as ProviderUsageSnapshot
        setProviderUsage((prev) =>
          prev && prev.provider_id === incoming.provider_id
            ? {
                ...prev,
                ...incoming,
                context_used_tokens:
                  incoming.context_used_tokens !== undefined
                    ? incoming.context_used_tokens
                    : prev.context_used_tokens,
                context_window: incoming.context_window || prev.context_window,
              }
            : incoming,
        )
        return
      }
      if (type === 'translation_block_done') {
        const updated = payload as DocumentBlockView
        enqueueTranslations([updated])
        return
      }
      if (type === 'compile_done') {
        const compRes = payload as CompileResult
        setLastCompile(compRes)
        refreshProjectAndBlocks().catch(() => {})
        if (!compRes.ok) {
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'error',
            title: 'Paper Workbench · LaTeX 编译报错',
            body: compRes.errors[0]?.message || '编译失败，点击查看编译与排版检查器。',
            action: 'agent',
          }).catch(() => {})
        }
        return
      }
      if (type === 'marks_updated') {
        refreshMarks().catch(() => {})
        refreshWorkspaces().catch(() => {})
        return
      }
      if (type === 'project_files_changed') {
        const changedFiles = Array.isArray(payload?.files) ? (payload.files as string[]) : []
        refreshProjectAndBlocks().catch(() => {})
        if (changedFiles.length > 0) {
          const preview = changedFiles.slice(0, 2).join(', ')
          const suffix = changedFiles.length > 2 ? ` (+${changedFiles.length - 2})` : ''
          const uiLang = settingsRef.current?.general.ui_language ?? 'zh'
          if (payload?.direct_root_edit) {
            showToast(
              uiLang === 'en'
                ? `Full access wrote directly to project (${preview}${suffix}, bypassed Diff) — synced`
                : `Full access 已直接写入工程文件（${preview}${suffix}，未经过 Diff 审阅），已自动同步`,
            )
          } else {
            showToast(
              uiLang === 'en'
                ? `External change detected (${preview}${suffix}) — outline & blocks synced`
                : `检测到外部文件更新（${preview}${suffix}），已自动同步大纲与译文块`,
            )
          }
        }
        return
      }
      if (type === 'selection_updated') {
        if (payload.cleared) {
          setLockedSelection(null)
        } else if (payload.locked) {
          setLockedSelection(payload as ActiveSelectionState)
        }
        return
      }
      if (type === 'turn_resolved') {
        if (pendingDiffRef.current && payload.turn_id === pendingDiffRef.current.turn_id) {
          setPendingDiff(null)
          setDiffOverrides({})
          setDiffOverridesVerified(true)
          setMiddleMode('translation')
        }
        refreshSessionsAndUndo().catch(() => {})
        return
      }
      if (type === 'turn_started') {
        approvalRevision.current++
        flushStreamBuffer()
        runningTurn.current = payload.turn_id
        setAgentRunning(true)
        const mid = `asst_${Date.now()}`
        streamingMsgIdRef.current = mid
        setMessages((prev) => [
          ...prev,
          {
            id: mid,
            role: 'assistant',
            text: '',
            thoughts: '',
            tools: [],
            checkFindings: [],
            turnId: payload.turn_id,
            status: 'streaming',
          },
        ])
        return
      }
      if (type === 'check_findings') {
        flushStreamBuffer()
        const mid = streamingMsgIdRef.current
        if (!mid) return
        const findings = (payload.findings || []) as CheckFinding[]
        setMessages((prev) =>
          prev.map((m) => (m.id === mid ? { ...m, checkFindings: findings } : m)),
        )
        return
      }
      if (type === 'message_delta') {
        if (!streamingMsgIdRef.current) return
        pendingText += payload.delta || ''
        scheduleStreamFlush()
        return
      }
      if (type === 'thought') {
        if (!streamingMsgIdRef.current) return
        pendingThoughts += payload.delta || ''
        scheduleStreamFlush()
        return
      }
      if (type === 'permission_requested' && payload?.request_id) {
        approvalRevision.current++
        setMcpMode(false)
        const reqItem: PendingPermissionRequest = {
          request_id: String(payload.request_id),
          turn_id: String(payload.turn_id || ''),
          workspace_id: payload.workspace_id ? String(payload.workspace_id) : undefined,
          provider: String(payload.provider || ''),
          tool_name: String(payload.tool_name || 'permission'),
          kind: String(payload.kind || 'other'),
          detail: String(payload.detail || ''),
          file: payload.file ? String(payload.file) : undefined,
          cwd: payload.cwd ? String(payload.cwd) : undefined,
          command: payload.command ? String(payload.command) : undefined,
          args: Array.isArray(payload.args) ? payload.args.map(String) : undefined,
          target_paths: Array.isArray(payload.target_paths)
            ? payload.target_paths.map(String)
            : undefined,
          reason: payload.reason ? String(payload.reason) : undefined,
          expires_at: typeof payload.expires_at === 'string' ? payload.expires_at : undefined,
          sensitive_redacted: Boolean(payload.sensitive_redacted),
          options: Array.isArray(payload.options)
            ? (payload.options as PermissionDecision[])
            : ['reject'],
        }
        setPendingPermissions((prev) =>
          prev.some((p) => p.request_id === reqItem.request_id) ? prev : [...prev, reqItem],
        )
        return
      }
      if (type === 'permission_resolved' && payload?.request_id) {
        approvalRevision.current++
        const resolvedId = String(payload.request_id)
        setPendingPermissions((prev) => prev.filter((p) => p.request_id !== resolvedId))
        return
      }
      if (type === 'tool_call') {
        flushStreamBuffer()
        const mid = streamingMsgIdRef.current
        if (!mid) return
        const now = Date.now()
        const incomingCallId = payload.call_id ? String(payload.call_id) : undefined
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== mid) return m
            const finishThinking = Boolean(m.thoughtStartedAt && !m.thoughtDone)
            const prevTools = m.tools || []
            const nextItem = {
              call_id: incomingCallId,
              name: String(payload.name || 'tool'),
              kind: payload.kind || undefined,
              detail: payload.detail ? String(payload.detail) : undefined,
              file: payload.file ? String(payload.file) : undefined,
              startedAt: now,
            }
            const existingIdx = incomingCallId
              ? prevTools.findIndex((t) => t.call_id === incomingCallId)
              : -1
            let nextTools = prevTools
            if (existingIdx >= 0) {
              nextTools = [...prevTools]
              nextTools[existingIdx] = {
                ...prevTools[existingIdx],
                ...nextItem,
                startedAt: prevTools[existingIdx].startedAt ?? now,
              }
            } else {
              nextTools = [...prevTools, nextItem]
            }
            return {
              ...m,
              thoughtDone: finishThinking ? true : m.thoughtDone,
              thoughtDurationMs: finishThinking
                ? Math.max(100, now - m.thoughtStartedAt!)
                : m.thoughtDurationMs,
              tools: nextTools,
            }
          }),
        )
        return
      }
      if (type === 'tool_result') {
        flushStreamBuffer()
        const mid = streamingMsgIdRef.current
        if (!mid) return
        const now = Date.now()
        const targetCallId = payload.call_id ? String(payload.call_id) : ''
        const targetName = payload.name ? String(payload.name) : ''
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== mid) return m
            const tools = [...(m.tools || [])]
            if (tools.length === 0) return m

            let matchIdx = -1
            // 1. Exact call_id match (handles concurrent parallel tool calls accurately)
            if (targetCallId) {
              for (let i = tools.length - 1; i >= 0; i--) {
                if (tools[i].call_id === targetCallId) {
                  matchIdx = i
                  break
                }
              }
            }
            // 2. Fallback: last unfinished item with same name
            if (matchIdx < 0 && targetName) {
              for (let i = tools.length - 1; i >= 0; i--) {
                if (!tools[i].status && tools[i].name === targetName) {
                  matchIdx = i
                  break
                }
              }
            }
            // 3. Fallback: last unfinished item
            if (matchIdx < 0) {
              for (let i = tools.length - 1; i >= 0; i--) {
                if (!tools[i].status) {
                  matchIdx = i
                  break
                }
              }
            }
            if (matchIdx < 0) matchIdx = tools.length - 1

            const cur = tools[matchIdx]
            const computedDuration =
              typeof payload.duration_ms === 'number'
                ? payload.duration_ms
                : cur.startedAt
                  ? Math.max(0, now - cur.startedAt)
                  : cur.duration_ms
            tools[matchIdx] = {
              ...cur,
              status: payload.status || 'done',
              detail: payload.detail || cur.detail,
              file: payload.file || cur.file,
              kind: payload.kind || cur.kind,
              duration_ms: computedDuration,
            }
            return { ...m, tools }
          }),
        )
        return
      }
      if (type === 'turn_steered') {
        const flushed = flushStreamBuffer()
        const tid = String(payload.turn_id || runningTurn.current || '')
        const local = lastLocalSteerRef.current
        if (local && local.turnId === tid && Date.now() - local.ts < 6000) {
          lastLocalSteerRef.current = null
          return
        }
        const steerText = String(payload.prompt || '实时引导指令')
        appendSteerBubble(tid, steerText, null, flushed)
        showToast('已向当前运行轮次注入实时引导')
        return
      }
      if (type === 'diff_ready') {
        flushStreamBuffer()
        const isExternal = payload.source === 'external-mcp'
        const label = isExternal ? '外部 MCP' : '内嵌 Agent'
        if (streamingMsgIdRef.current && !isExternal) {
          const mid = streamingMsgIdRef.current
          setMessages((prev) =>
            prev.map((m) => (m.id === mid ? { ...m, diffSummary: payload } : m)),
          )
        } else if (isExternal) {
          showToast(`收到来自外部 MCP 的改稿提案（${payload.file_count} 文件），已切入 Diff 审阅`)
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'mcp_diff',
            title: 'Paper Workbench · 外部 MCP 推送新 Diff',
            body: `共修改 ${payload.file_count} 个文件（+${payload.added_lines ?? 0}/-${payload.removed_lines ?? 0}），点击进入 Diff 审阅。`,
            action: 'diff',
            turnId: payload.turn_id,
            onBrowserClick: () => openDiffForTurn(payload.turn_id, label),
          }).catch(() => {})
        }
        if (payload.partial_aborted) {
          showToast('已中止当前轮次，保留已完成局部修改进入 Diff 审阅')
        }
        openDiffForTurn(payload.turn_id, label)
        return
      }
      if (type === 'error') {
        flushStreamBuffer()
        const mid = streamingMsgIdRef.current
        if (mid) {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === mid
                ? {
                    ...m,
                    text: m.text + `\n\n> 错误：${payload.message || '执行失败'}`,
                    status: 'error',
                  }
                : m,
            ),
          )
        } else {
          showToast(`错误: ${payload.message}`)
        }
        return
      }
      if (type === 'turn_done') {
        approvalRevision.current++
        flushStreamBuffer()
        if (runningTurn.current && runningTurn.current !== payload.turn_id) return
        runningTurn.current = ''
        setAgentRunning(false)
        setInterruptedChat(null)
        const doneTid = String(payload.turn_id || '')
        if (doneTid) {
          const fixTid = `${doneTid}_fix`
          setPendingPermissions((prev) =>
            prev.filter((p) => p.turn_id !== doneTid && p.turn_id !== fixTid),
          )
        } else {
          setPendingPermissions([])
        }
        const mid = streamingMsgIdRef.current
        const nowDone = Date.now()
        let updatedMsgs: ChatMessageItem[] = messagesRef.current
        if (mid) {
          setMessages((prev) => {
            updatedMsgs = prev.map((m) => {
              if (m.id !== mid) return m
              const finishThinking = Boolean(m.thoughtStartedAt && !m.thoughtDone)
              return {
                ...m,
                text: mid.startsWith('asst_recovered_') && payload.final_message
                  ? payload.final_message : m.text.trim() ? m.text : payload.final_message ||
                  (payload.status === 'cancelled' ? '已取消本轮操作。'
                    : payload.has_diff ? '已保留修改，请审阅差异。' : '本轮未收到有效回复。'),
                thoughtDone: finishThinking ? true : m.thoughtDone,
                thoughtDurationMs: finishThinking
                  ? Math.max(100, nowDone - m.thoughtStartedAt!)
                  : m.thoughtDurationMs,
                status: payload.status === 'failed' || m.status === 'error' ? 'error' : 'done',
              }
            })
            return updatedMsgs
          })
        }
        streamingMsgIdRef.current = ''
        refreshQuota(selectedProviderRef.current, true).catch(() => {})
        // Auto-save current session snapshot into SQLite
        window.setTimeout(() => {
          if (!branchActionBusyRef.current && sessionIdRef.current && messagesRef.current.length > 0) {
            persistCurrentSession(messagesRef.current, sessionIdRef.current)
          }
        }, 120)

        if (payload.status === 'failed') {
          if (queuedMessagesRef.current.length > 0) {
            showToast('上一轮执行失败，待发队列已暂停，请确认后再继续')
          }
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'error',
            title: 'Paper Workbench · Agent 任务失败',
            body: '当前改稿或核查任务执行失败，请切回查看详情。',
            action: 'agent',
          }).catch(() => {})
        } else if (payload.status !== 'cancelled') {
          const hasDiff = Boolean(payload.has_diff)
          const partialAborted = Boolean(payload.partial_aborted)
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'agent_done',
            title: hasDiff
              ? partialAborted
                ? 'Paper Workbench · 已保留局部修改 Diff'
                : 'Paper Workbench · 改稿完成，待审阅 Diff'
              : 'Paper Workbench · Agent 审校/回复完成',
            body: hasDiff
              ? partialAborted
                ? '局部修改已保留为待审阅 Diff（尚未验证编译），点击审阅。'
                : 'Staging 编译校验已完成，点击切回 Diff 审阅视图。'
              : '回复已生成，点击返回查看结果。',
            action: hasDiff ? 'diff' : 'agent',
            turnId: payload.turn_id,
            onBrowserClick: () => {
              if (hasDiff && payload.turn_id) openDiffForTurn(payload.turn_id, '内嵌 Agent')
            },
          }).catch(() => {})

          if (!partialAborted && queuedMessagesRef.current.length > 0 && dequeueTimerRef.current === null) {
            dequeueTimerRef.current = window.setTimeout(() => {
              dequeueTimerRef.current = null
              dispatchQueueHead(
                queuedMessagesRef.current, projectRef.current?.workspace_id || '', sessionIdRef.current || '',
                !!runningTurn.current || !!awaitingAdmission.current || branchActionBusyRef.current,
                (next) => handleSendAgentRef.current(
                  next.prompt, next.markIds, next.mode, next.contextChip, next.attachments || [],
                  { ...next, queueId: next.id },
                ),
              )
            }, 120)
          }
        }
      }
    },
      {
        onStatusChange: (connected) => setWsConnected(connected),
        onOpen: () => {
          const pending = awaitingAdmission.current
          if (pending) wsRef.current?.send('turn_receipt', { request_id: pending.id, session_id: pending.sid })
          syncActiveTurnState().catch(() => {})
        },
      },
    )
    wsRef.current = sock
    return () => {
      cancelPendingStreamFlush()
      sock.close()
    }
  }, [
    appendSteerBubble,
    clearPendingDequeueTimer,
    enqueueTranslations,
    openDiffForTurn,
    persistCurrentSession,
    refreshMarks,
    refreshProjectAndBlocks,
    refreshQuota,
    refreshSessionsAndUndo,
    refreshWorkspaces,
    showToast,
    syncActiveTurnState,
  ])

  const handleOpenProject = useCallback(async (dir: string) => {
    if (awaitingAdmission.current) return showToast("请等待本次发送确认后再切换工程。")
    if (!confirmDrafts()) return

    try {
      clearPendingDequeueTimer()
      snapshotSeqRef.current++
      if (sessionIdRef.current && messagesRef.current.length > 0) {
        await persistCurrentSession(messagesRef.current, sessionIdRef.current)
      }
      const openedInfo = await api.openProject(dir)
      chatGeneration.current++
      unchangedHistory.current = null
      activeWorkspaceIdRef.current = openedInfo.workspace_id
      setSessions([])
      setActiveBlockId('')
      setActiveMarkId(null)
      snapshotSeqRef.current++
      clearPendingDequeueTimer()
      setBlocks([])
      setProject(openedInfo)
      setUndoableTurn(null)
      setSourceJumpTarget(null)
      runningTurn.current = ''
      setAgentRunning(false)
      refreshWorkspaces().catch(() => {})
      setPendingDiff(null)
      setDiffOverrides({})
      setDiffOverridesVerified(true)
      setSourceDrafts({})
      setMiddleMode('translation')
      setHighlightBoxes([])
      setPdfScrollTarget(null)
      setContextChip(null)
      setLockedSelection(null)
      setMessages([])
      queuedMessagesRef.current = []
      setQueuedMessages([])
      setSessionId('')
      setWanted(undefined)
      restoreAccess(openedInfo.root_dir, '')
      setRestoringChat(true)
      setProviderUsage(null)
      setLastCompile(null)

      if (openedInfo.trusted_workspace) {
        setCompiling(true)
        const res = await api.compile(undefined, true)
        setLastCompile(res)
      } else {
        showToast('首次打开该论文目录，当前仅启用静态解析；点击上方「信任并编译」启用自动 LaTeX 编译')
      }
      await refreshProjectAndBlocks()
      await syncActiveTurnState()
    } catch (err) {
      if (restoredWorkspace.current !== activeWorkspaceIdRef.current) setRestoringChat(false)
      showToast(`打开工程失败: ${err}`)
    } finally {
      setCompiling(false)
    }
  }, [clearPendingDequeueTimer, confirmDrafts, persistCurrentSession, refreshProjectAndBlocks, refreshWorkspaces, showToast, syncActiveTurnState])

  const handleTrustWorkspace = async () => {
    if (trustBusy) return
    setTrustBusy(true)
    setCompiling(true)
    try {
      const res = await api.trustProject(true, true)
      if (res.compile_result) {
        setLastCompile(res.compile_result)
      }
      await Promise.all([refreshProjectAndBlocks(), refreshWorkspaces()])
      showToast('已信任该论文工程并完成编译')
    } catch (err) {
      showToast(`信任并编译失败: ${err}`)
    } finally {
      setTrustBusy(false)
      setCompiling(false)
    }
  }

  const handlePatchWorkspace = useCallback(
    async (path: string, patch: { alias?: string; pinned?: boolean }) => {
      const res = await api.patchProject({ path, ...patch })
      setWorkspaces(res.projects)
    },
    [],
  )

  const handleRemoveWorkspace = useCallback(async (path: string) => {
    const res = await api.removeProject(path)
    setWorkspaces(res.projects)
  }, [])

  const handleCompile = useCallback(
    async (compiler?: string) => {
      setCompiling(true)
      try {
        const res = await api.compile(compiler)
        setLastCompile(res)
        await refreshProjectAndBlocks()
        if (!res.ok) {
          showToast(`编译失败：${res.errors[0]?.message || '请点击顶部状态胶囊查看检查器'}`)
        }
      } catch (err) {
        showToast(`编译异常: ${err}`)
      } finally {
        setCompiling(false)
      }
    },
    [refreshProjectAndBlocks, showToast],
  )

  const handleTranslateBlocks = useCallback(
    async (blockIds: string[], force = false) => {
      const prefix = projectRef.current?.workspace_id + '/'
      const ids = blockIds.filter(id => !activeTranslations.current.has(prefix + id))
      if (!ids.length) return
      ids.forEach(id => activeTranslations.current.add(prefix + id))
      translatingCount.current++
      setTranslating(true)
      try {
        const result = await api.translateViewport(ids, force)
        enqueueTranslations(result.blocks)
        const error = result.blocks.find(b => b.translation_status === 'error')
        if (error) showToast(error.integrity_warnings[0] || '翻译失败')
      } catch (err) {
        showToast(`翻译失败: ${err}`)
      } finally {
        ids.forEach(id => activeTranslations.current.delete(prefix + id))
        if (--translatingCount.current === 0) setTranslating(false)
      }
    },
    [enqueueTranslations, showToast],
  )

  const handleTranslateAllPending = useCallback(async () => {
    const pending = blocksRef.current
      .filter((b) => b.translatable && (['pending', 'stale', 'error'].includes(b.translation_status)))
      .map((b) => b.block_id)
    if (!pending.length) {
      showToast('所有段落均已命中内容寻址缓存，无需重复翻译。')
      return
    }
    await handleTranslateBlocks(pending, false)
  }, [handleTranslateBlocks, showToast])

  const locatePdf = useCallback(async (file: string, line: number, endLine?: number) => {
    locationRequest.current?.abort()
    const request = new AbortController()
    locationRequest.current = request
    try {
      const res = await api.syncForward(file, line, endLine, request.signal)
      if (!request.signal.aborted) setHighlightBoxes(res.found ? res.boxes : [])
    } catch {
      // Keep the current highlight during a pending lookup, clear it on a genuine miss.
      if (!request.signal.aborted) setHighlightBoxes([])
    }
  }, [])

  const handleBlockClick = useCallback(
    (blk: DocumentBlockView) => {
      setActiveBlockId(blk.block_id)
      if (middleModeRef.current === 'source') setMiddleMode('translation')
      if ((blk.pdf_page ?? 0) > 0) {
        setPdfScrollTarget((prev) => ({
          page: blk.pdf_page!,
          top: blk.pdf_top ?? 0,
          seq: (prev?.seq ?? 0) + 1,
        }))
      }
      return locatePdf(blk.file, blk.start_line, blk.end_line)
    },
    [locatePdf],
  )

  const handleJumpToLocation = useCallback(
    async (file: string, line: number) => {
      if (!file) return
      setMiddleMode('source')
      setSourceJumpTarget((prev) => ({ file, line, seq: (prev?.seq ?? 0) + 1 }))
      await locatePdf(file, line)
    },
    [locatePdf],
  )

  // Bidirectional Scroll Sync (0 RTT): PDF viewport (page, topPt) -> binary-search pre-bound block coordinates
  const handlePdfPageScroll = useCallback((page: number, totalPages: number, topPt?: number) => {
    const coords = blocksWithPdfCoordsRef.current
    if (coords.length > 0) {
      const targetTop = (topPt ?? 0) + 18
      let lo = 0
      let hi = coords.length
      while (lo < hi) {
        const mid = (lo + hi) >>> 1
        const c = coords[mid]
        if (c.page < page || (c.page === page && c.top <= targetTop)) {
          lo = mid + 1
        } else {
          hi = mid
        }
      }
      const idx = Math.max(0, Math.min(coords.length - 1, lo - 1))
      setActiveBlockId(coords[idx].block_id)
      return
    }
    const list = blocksRef.current
    if (!list.length || totalPages <= 0) return
    const ratio = (page - 1) / Math.max(1, totalPages)
    const idx = Math.min(list.length - 1, Math.max(0, Math.floor(ratio * list.length)))
    setActiveBlockId(list[idx].block_id)
  }, [])

  // Bidirectional Scroll Sync (0 RTT): Translation visible block -> direct pre-bound PDF coordinates
  const handleTranslationScroll = useCallback(
    (blk: DocumentBlockView) => {
      if ((blk.pdf_page ?? 0) > 0) {
        setPdfScrollTarget((prev) => ({
          page: blk.pdf_page!,
          top: blk.pdf_top ?? 0,
          seq: (prev?.seq ?? 0) + 1,
        }))
        return
      }
      void locatePdf(blk.file, blk.start_line, blk.end_line)
    },
    [locatePdf],
  )

  const handleSelectForAgent = useCallback((ctx: SelectionContext, mode: 'edit' | 'ask') => {
    setContextChip(ctx)
    setAgentMode(mode)
    if (mcpModeRef.current) {
      setMcpMode(false)
    }
    api
      .setSelection({
        ...ctx,
        locked: false,
        doc_revision: projectRef.current?.doc_revision || 1,
      })
      .catch(() => {})
  }, [])

  const handleLockMcpSelection = useCallback(
    async (ctx: SelectionContext) => {
      try {
        const res = await api.setSelection({
          ...ctx,
          locked: true,
          doc_revision: projectRef.current?.doc_revision || 1,
        })
        setLockedSelection(res.selection)
        showToast(
          `已锁定 MCP 选区：${ctx.file}:${ctx.start_line}-${ctx.end_line} (r${res.selection.doc_revision})`,
        )
      } catch (err) {
        showToast(`锁定 MCP 选区失败: ${err}`)
      }
    },
    [showToast],
  )

  const handleUnlockSelection = useCallback(async () => {
    await api.clearSelection()
    setLockedSelection(null)
  }, [])

  const handleCreateMark = async (draft: MarkDraft, instruction: string) => {
    try {
      const created = await api.createMark({
        source: draft.source,
        file: draft.file,
        start_line: draft.start_line,
        end_line: draft.end_line,
        block_id: draft.block_id || '',
        selected_text: draft.selected_text || '',
        raw_tex: draft.raw_tex || '',
        instruction,
        pdf_boxes: draft.pdf_boxes || [],
        thumbnail_data_url: draft.thumbnail_data_url,
        confidence: draft.confidence || 'exact',
      })
      setActiveMarkId(created.id)
      await Promise.all([refreshMarks(), refreshWorkspaces()])
      showToast(`已添加批注 #${created.mark_no}（${created.file}:${created.start_line}-${created.end_line}）`)
    } catch (err) {
      showToast(`保存批注失败: ${err}`)
    }
  }

  const handleConvertFindingToMark = useCallback(
    async (finding: CheckFinding) => {
      const file = finding.file || projectRef.current?.main_tex || 'main.tex'
      const created = await api.createMark({
        source: 'source',
        file,
        start_line: finding.start_line || 1,
        end_line: finding.end_line || finding.start_line || 1,
        selected_text: finding.title,
        instruction: finding.suggested_instruction || `${finding.title}：${finding.detail}`,
        confidence: finding.file ? 'exact' : 'ambiguous',
      })
      setActiveMarkId(created.id)
      await Promise.all([refreshMarks(), refreshWorkspaces()])
      showToast(`已将核查问题转为批注 #${created.mark_no}`)
    },
    [refreshMarks, refreshWorkspaces, showToast],
  )

  const handleToggleMark = useCallback(
    async (markId: number, selected: boolean) => {
      await api.updateMark(markId, { selected })
      await refreshMarks()
    },
    [refreshMarks],
  )

  const handleToggleAllMarks = useCallback(
    async (selected: boolean) => {
      await api.selectAllMarks(selected)
      await refreshMarks()
    },
    [refreshMarks],
  )

  const handleEditMarkInstruction = useCallback(
    async (markId: number, instruction: string) => {
      await api.updateMark(markId, { instruction })
      await refreshMarks()
    },
    [refreshMarks],
  )

  const handleDeleteMark = useCallback(
    async (markId: number) => {
      await api.deleteMark(markId)
      if (activeMarkIdRef.current === markId) setActiveMarkId(null)
      await Promise.all([refreshMarks(), refreshWorkspaces()])
    },
    [refreshMarks, refreshWorkspaces],
  )

  const handleJumpToMark = useCallback(
    async (mark: MarkItem) => {
      setActiveMarkId(mark.id)
      if (mark.block_id) {
        setActiveBlockId(mark.block_id)
        if (middleModeRef.current === 'source') setMiddleMode('translation')
      }
      if (mark.pdf_boxes && mark.pdf_boxes.length > 0) {
        locationRequest.current?.abort()
        setHighlightBoxes(mark.pdf_boxes)
      } else {
        await locatePdf(mark.file, mark.start_line)
      }
    },
    [locatePdf],
  )

  const handleSendAgent = useCallback(
    (
      prompt: string,
      markIds: number[] = [],
      modeOverride?: 'edit' | 'ask',
      contextOverride?: SelectionContext | null,
      attachmentsOverride: ChatAttachment[] = [],
      executionOverride?: SendOverride,
    ): boolean => {
      if (
        executionOverride?.workspaceId &&
        projectRef.current?.workspace_id &&
        executionOverride.workspaceId !== projectRef.current.workspace_id
      ) {
        showToast('工程已切换，已阻止向错误工程发送旧队列消息。')
        return false
      }
      if (awaitingAdmission.current) {
        showToast('上一条消息正在等待后端确认。')
        return false
      }
      if (restoringChat) {
        showToast('正在恢复对话和权限，请稍后再发送。')
        return false
      }
      const effectiveMode = modeOverride || agentMode
      const effectiveContext = contextOverride !== undefined ? contextOverride : contextChip
      const effectiveProvider = executionOverride?.provider || selectedProviderRef.current
      const effectiveModel =
        executionOverride?.model !== undefined ? executionOverride.model : selectedModelRef.current
      const modelInfo = providersRef.current.find((p) => p.id === effectiveProvider)
        ?.models.find((m) => m.id === effectiveModel)
      const effectiveEffort = effectiveProvider === 'agy' && !modelInfo?.supported_efforts?.length
        ? '' : executionOverride?.effort ?? effort
      const queuedMode = executionOverride?.permissionMode
      // A queued send may not restore a revoked grant, or inherit a later upgrade.
      const effectivePermissionMode = queuedMode === 'full-access'
        ? permissionModeRef.current : queuedMode || permissionModeRef.current
      const selectedMarks = marks.filter((m) => markIds.includes(m.id))
      const displayText =
        prompt ||
        (selectedMarks.length > 0
          ? `批量处理 ${selectedMarks.length} 条批注：${selectedMarks.map((m) => `#${m.mark_no}`).join(' ')}`
          : attachmentsOverride.length > 0
            ? `附带 ${attachmentsOverride.length} 张图片`
            : '')
      const curSid =
        executionOverride?.sessionId !== undefined
          ? executionOverride.sessionId || sessionIdRef.current
          : sessionIdRef.current
      const sid = curSid || pendingSession.current || 'sess_' + crypto.randomUUID()
      const root = projectRef.current?.root_dir || ''
      const accessToken = effectivePermissionMode === 'full-access'
        ? window.paperDesktop?.access?.(root, sid) : undefined
      if (effectivePermissionMode === 'full-access' && !accessToken) {
        setPermissionMode('workspace-auto')
        showToast('此对话的授权已失效，已恢复智能审批。请重新发送。')
        return false
      }
      const carryOverrides =
        pendingDiffRef.current?.status === 'pending_review' ? diffOverridesRef.current : {}
      const requestId = executionOverride?.queueId || (executionOverride?.branch ? `branch_${Date.now()}_${Math.random().toString(36).slice(2)}` : '')
      const sent = wsRef.current?.send('agent_turn', {
        request_id: requestId,
        branch: executionOverride?.branch,
        discard_id: executionOverride?.discardId,
        provider: effectiveProvider,
        model: effectiveModel,
        effort: effectiveEffort,
        mode: effectiveMode,
        permission_mode: effectivePermissionMode,
        access_token: accessToken,
        prompt,
        context: effectiveContext,
        mark_ids: markIds,
        attachments: attachmentsOverride.map((a) => a.id),
        carry_overrides: carryOverrides,
        session_id: sid,
        new_session: !curSid,
      })
      if (!sent) {
        showToast('WebSocket 尚未连接（正在重连后端服务），消息未发送，请稍候重试。')
        setAgentRunning(false)
        return false
      }
      clearPendingDequeueTimer()
      if (!curSid) {
        rememberChoice(root, sid, { provider: effectiveProvider, model: effectiveModel, effort: effectiveEffort })
        const originalMode = permissionModeRef.current
        selectChat(sid)
        setPermissionMode(originalMode)
      }
      else chatGeneration.current++
      const userMsg: ChatMessageItem = {
        id: `usr_${Date.now()}`,
        role: 'user',
        text: displayText,
        rawPrompt: prompt,
        mode: effectiveMode,
        markIds: markIds.length > 0 ? [...markIds] : undefined,
        contextChip: effectiveContext,
        attachments: attachmentsOverride.length > 0 ? attachmentsOverride : undefined,
      }
      if (requestId) {
        const { branch, discardId, queueId, onReceipt } = executionOverride!
        awaitingAdmission.current = {
          id: requestId, sid, workspace: projectRef.current?.workspace_id || '',
          finish: (ok) => {
            if (ok) {
              if (queueId) {
                queuedMessagesRef.current = acknowledgeQueueHead(queuedMessagesRef.current, queueId)
                setQueuedMessages((prev) => acknowledgeQueueHead(prev, queueId))
              }
              if (branch) {
                if (discardId && pendingDiffRef.current?.turn_id === discardId) {
                  pendingDiffRef.current = null
                  diffOverridesRef.current = {}
                  setPendingDiff(null)
                  setDiffOverrides({})
                  setDiffOverridesVerified(true)
                  setMiddleMode('translation')
                }
                queuedMessagesRef.current = []
                setQueuedMessages([])
                void refreshMarks()
                void refreshSessionsAndUndo()
              }
              setMessages((prev) => [...(branch?.messages ?? prev), userMsg])
            }
            onReceipt?.(ok)
          },
        }
      } else {
        setMessages((prev) => [...prev, userMsg])
      }
      return true
    },
    [agentMode, restoringChat, contextChip, effort, marks, showToast, refreshMarks, refreshSessionsAndUndo, clearPendingDequeueTimer, selectChat],
  )
  handleSendAgentRef.current = handleSendAgent

  const handleEnqueueMessage = useCallback(
    (prompt: string, markIds: number[], attachments: ChatAttachment[] = []) => {
      const trimmed = prompt.trim()
      if (!trimmed && markIds.length === 0 && attachments.length === 0) return
      const markNos = marks.filter((m) => markIds.includes(m.id)).map((m) => m.mark_no)
      const item: QueuedAgentMessage = {
        id: `q_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        workspaceId: projectRef.current?.workspace_id || '',
        sessionId: sessionIdRef.current || '',
        provider: selectedProviderRef.current,
        model: selectedModelRef.current,
        effort: effortRef.current,
        permissionMode: permissionModeRef.current,
        prompt: trimmed,
        mode: agentMode,
        contextChip,
        markIds: [...markIds],
        markNos,
        attachments: attachments.length > 0 ? [...attachments] : undefined,
        createdAt: Date.now(),
      }
      setQueuedMessages((prev) => [...prev, item])
      showToast('已加入待发队列（已冻结当前模型与权限配置），本轮结束后自动发送')
    },
    [agentMode, contextChip, marks, showToast],
  )

  const handleEditQueuedMessage = useCallback((id: string, prompt: string) => {
    if (awaitingAdmission.current?.id === id) return
    setQueuedMessages((prev) => prev.map((m) => (m.id === id ? { ...m, prompt } : m)))
  }, [])

  const handleRemoveQueuedMessage = useCallback((id: string) => {
    if (awaitingAdmission.current?.id === id) return
    setQueuedMessages((prev) => prev.filter((m) => m.id !== id))
  }, [])

  const handleSteerAgent = useCallback(
    async (
      prompt: string,
      markIds: number[] = [],
      attachments: ChatAttachment[] = [],
      contextOverride?: SelectionContext | null,
    ): Promise<boolean> => {
      const tid = runningTurn.current
      if (!tid) {
        showToast('当前没有运行中的轮次可引导')
        return false
      }
      const trimmed = prompt.trim()
      const effectiveContext = contextOverride !== undefined ? contextOverride : contextChip
      const selectedMarks = marks.filter((m) => markIds.includes(m.id))
      const displayText =
        trimmed ||
        (selectedMarks.length > 0
          ? `补充批注引导：${selectedMarks.map((m) => `#${m.mark_no}`).join(' ')}`
          : attachments.length > 0
            ? `附带 ${attachments.length} 张图片进行引导`
            : '')
      if (!displayText) return false
      lastLocalSteerRef.current = { turnId: tid, ts: Date.now() }
      try {
        const res = await api.steerActiveTurn({
          turn_id: tid,
          prompt: trimmed,
          context: effectiveContext,
          mark_ids: markIds,
          attachments: attachments.map((a) => a.id),
        })
        if (!res.ok || !res.steered) {
          lastLocalSteerRef.current = null
          showToast(res.error || '当前轮次暂无法注入引导，可改为加入待发队列')
          return false
        }
        appendSteerBubble(tid, displayText, effectiveContext, false, attachments)
        showToast('已向当前运行轮次发送实时引导')
        return true
      } catch (err) {
        lastLocalSteerRef.current = null
        showToast(`引导失败：${err}`)
        return false
      }
    },
    [appendSteerBubble, contextChip, marks, showToast],
  )

  const handleSteerQueuedMessage = useCallback(
    async (id: string) => {
      if (awaitingAdmission.current?.id === id) return
      const target = queuedMessagesRef.current.find((m) => m.id === id)
      if (!target) return
      const curWs = projectRef.current?.workspace_id || ''
      const curSid = sessionIdRef.current || ''
      if (!canDispatchQueuedMessage(target, curWs, curSid)) {
        setQueuedMessages((prev) => prev.filter((m) => m.id !== id))
        showToast('工程或会话已切换，已移除过期队列消息')
        return
      }
      const ok = await handleSteerAgent(
        target.prompt,
        target.markIds,
        target.attachments || [],
        target.contextChip,
      )
      if (ok) {
        setQueuedMessages((prev) => prev.filter((m) => m.id !== id))
      }
    },
    [handleSteerAgent, showToast],
  )

  const handleReplyPermission = useCallback(
    async (requestId: string, decision: PermissionDecision, turnId?: string) => {
      try {
        const res = await api.replyTurnPermission({
          request_id: requestId,
          turn_id: turnId || '',
          decision,
        })
        approvalRevision.current++
        if (res.ok) {
          setPendingPermissions((prev) => prev.filter((p) => p.request_id !== requestId))
        } else {
          showToast(res.error || '权限请求已过期')
          await syncActiveTurnState(true)
        }
      } catch (err) {
        showToast(`发送权限审批失败：${err}`)
        await syncActiveTurnState(true)
      }
    },
    [showToast, syncActiveTurnState],
  )

  const resendBranch = useCallback(
    async (messageId: string, editedPrompt?: string) => {
      if (branchActionBusyRef.current || awaitingAdmission.current) return
      if (runningTurn.current) {
        showToast('请等待当前轮次完成或先停止后再重发。')
        return
      }
      const list = messagesRef.current
      const index = list.findIndex((m) => m.id === messageId)
      if (index < 0) return
      const idx = editedPrompt === undefined ? findRetryUserMessageIndex(list, index) : index
      const target = list[idx]
      const sid = sessionIdRef.current
      if (!target || !sid) {
        showToast('未找到对应的会话或用户指令。')
        return
      }
      const prompt = editedPrompt ?? target.rawPrompt ?? target.text
      const discardId = findTruncatedPendingTurnId(list.slice(idx), pendingDiffRef.current) || undefined
      branchActionBusyRef.current = true
      clearPendingDequeueTimer()
      try {
        // One socket request. The backend commits reset + discard only if
        // it can also reserve the replacement turn.
        const outcome = await resetBranchBeforeResend({
          sessionId: sid, truncatedMessages: list.slice(0, idx), fallbackTitle: prompt,
          provider: selectedProviderRef.current, model: selectedModelRef.current,
          resetFn: (sessionId, branch) => new Promise((resolve) => {
            const sent = handleSendAgentRef.current(
              prompt, target.markIds || [], target.mode || agentMode, target.contextChip ?? null,
              target.attachments || [], {
                sessionId, workspaceId: projectRef.current?.workspace_id,
                provider: branch.provider, model: branch.model, branch, discardId,
                onReceipt: (ok) => resolve({ ok }),
              },
            )
            if (!sent) resolve({ ok: false })
          }),
        })
        if (!outcome.ok) showToast(outcome.error || '重发失败，已保留原对话。')
      } finally {
        branchActionBusyRef.current = false
      }
    },
    [agentMode, clearPendingDequeueTimer, showToast],
  )
  const handleEditAndResend = resendBranch
  const handleRetryMessage = useCallback((messageId: string) => resendBranch(messageId), [resendBranch])

  const handleInterruptAgent = useCallback(async () => {
    clearPendingDequeueTimer()
    try {
      if (!runningTurn.current) {
        await syncActiveTurnState()
        return
      }
      const res = await api.cancelActiveTurn(runningTurn.current)
      if (res.preserved_partial_diff) {
        showToast('已停止执行并保留已完成局部修改进入 Diff 审阅')
        return
      }
      if (res.already_finished) {
        await syncActiveTurnState()
        showToast('该轮次已完成生成，已同步最新待审 Diff')
        return
      }
      if (res.cancelling) {
        showToast('正在终止后台任务，请稍候...')
        return
      }
      if (!res.cancelled) await syncActiveTurnState()
    } catch (err) {
      showToast("停止任务失败 " + String(err))
      await syncActiveTurnState()
    }
  }, [clearPendingDequeueTimer, showToast, syncActiveTurnState])

  const handleNewSession = useCallback(async () => {
    if (awaitingAdmission.current) return showToast("请等待本次发送确认后再切换会话。")
    clearPendingDequeueTimer()
    if (sessionIdRef.current && messagesRef.current.length > 0) {
      await persistCurrentSession(messagesRef.current, sessionIdRef.current)
    }
    selectChat('')
    setMessages([])
    queuedMessagesRef.current = []
    setQueuedMessages([])
    setProviderUsage(null)
    showToast('旧会话已归档保存，已开启新的短会话')
  }, [clearPendingDequeueTimer, persistCurrentSession, selectChat, showToast])

  const handleLoadSession = useCallback(
    async (sid: string) => {
      if (awaitingAdmission.current) return showToast("请等待本次发送确认后再操作会话。")
      clearPendingDequeueTimer()
      const generation = ++chatGeneration.current
      const workspace = activeWorkspaceIdRef.current
      try {
        if (sessionIdRef.current && sessionIdRef.current !== sid && messagesRef.current.length > 0) {
          await persistCurrentSession(messagesRef.current, sessionIdRef.current)
        }
        const detail = await api.getSession(sid, workspace)
        if (generation !== chatGeneration.current || workspace !== activeWorkspaceIdRef.current) return
        clearPendingDequeueTimer()
        setWanted(restoredChoice(projectRef.current?.root_dir || '', detail))
        selectChat(detail.session_id)
        unchangedHistory.current = detail.messages
        setMessages(detail.messages || [])
        queuedMessagesRef.current = []
        setQueuedMessages([])
        setProviderUsage(null)
        if (mcpModeRef.current) setMcpMode(false)
        showToast(`已载入历史会话：${detail.title}`)
      } catch (err) {
        showToast(`载入会话失败: ${err}`)
      }
    },
    [clearPendingDequeueTimer, persistCurrentSession, selectChat, showToast],
  )

  const handleDeleteSession = useCallback(
    async (sid: string) => {
      if (awaitingAdmission.current) return showToast("请等待本次发送确认后再操作会话。")
      const workspace = activeWorkspaceIdRef.current
      chatGeneration.current++
      const root = projectRef.current?.root_dir || ''
      const key = chatDraftKey(root, sid)
      const result = await api.deleteSession(sid, workspace)
      if (!result.ok) return showToast('删除会话失败，已保留草稿。')
      discardChatDraft(readingKey('model', root, sid))
      if (!discardChatDraft(key)) showToast('会话已删除，本机聊天草稿清除失败。')
      if (workspace !== activeWorkspaceIdRef.current) return
      if (sessionIdRef.current === sid) {
        clearPendingDequeueTimer()
        selectChat('')
        setMessages([])
        queuedMessagesRef.current = []
        setQueuedMessages([])
        setProviderUsage(null)
      }
      await refreshSessionsAndUndo()
    },
    [clearPendingDequeueTimer, refreshSessionsAndUndo, selectChat],
  )

  const handleUndoLastTurn = useCallback(async () => {
    if (!undoableTurn || undoBusy) return
    setUndoBusy(true)
    try {
      let res = await api.undoLastTurn(undoableTurn, false)
      if (!res.ok && res.conflicts && res.conflicts.length > 0) {
        const promptBody = res.missing_post_hashes
          ? `该历史记录缺少写回后文件哈希快照，为防止覆盖后续手工修改已默认阻止自动恢复。\n涉及文件：\n${res.conflicts.join('\n')}\n\n确认无误并强制撤回吗？`
          : `检测到以下文件在 Accept 后被手工或外部修改，默认拒绝覆盖：\n\n${res.conflicts.join('\n')}\n\n确定要强制回滚并覆盖这些后续修改吗？`
        const confirmed = window.confirm(promptBody)
        if (!confirmed) {
          showToast(`已取消撤回（保留后续修改）：${res.conflicts.join(', ')}`)
          return
        }
        res = await api.undoLastTurn(undoableTurn, true)
      }
      if (!res.ok) {
        showToast(`撤回失败: ${res.error || '未知错误'}`)
        return
      }
      if (res.compile_result) setLastCompile(res.compile_result)
      await refreshProjectAndBlocks()
      showToast(`已撤回上一轮修改并恢复 ${(res.restored_files || []).length} 个文件`)
    } catch (err) {
      showToast(`撤回失败: ${err}`)
    } finally {
      setUndoBusy(false)
    }
  }, [refreshProjectAndBlocks, showToast, undoBusy, undoableTurn])

  const handleAcceptDiff = useCallback(
    async (
      acceptedFiles?: string[],
      fileOverrides?: Record<string, string>,
      force = false,
    ) => {
      const curDiff = pendingDiffRef.current
      if (!curDiff || curDiff.status !== 'pending_review') return
      const effectiveOverrides = fileOverrides ?? diffOverridesRef.current
      setDiffBusy(true)
      try {
        const res = await api.acceptTurn(curDiff.turn_id, acceptedFiles, effectiveOverrides, force)
        if (!res.ok) {
          if (res.conflicts && res.conflicts.length > 0) {
            showToast(`写回冲突（外部已修改或同名文件已存在）：${res.conflicts.join(', ')}`)
            return
          }
          if (res.build_error) {
            setPendingDiff((prev) =>
              prev
                ? {
                    ...prev,
                    build_status: 'error',
                    build_summary: res.build_error || prev.build_summary,
                  }
                : prev,
            )
            setDiffOverridesVerified(false)
            const confirmForce = window.confirm(
              `Staging 编译未通过，已阻止写回真实源码：\n\n${res.build_error.slice(0, 500)}\n\n建议先修复右侧代码再验证编译。若确认忽略编译报错强制写回，点击「确定」。`,
            )
            if (confirmForce) {
              setDiffBusy(false)
              await handleAcceptDiff(acceptedFiles, effectiveOverrides, true)
            } else {
              showToast('Staging 编译未通过，已阻止写回原稿')
            }
            return
          }
          showToast('写回未完成，请检查当前状态')
          return
        }
        if (res.compile_result) {
          setLastCompile(res.compile_result)
        }
        if (res.partial && res.remaining_diff) {
          // Stay in Diff view with remaining unaccepted files & strip accepted files from overrides
          const nextOverrides = { ...effectiveOverrides }
          for (const f of res.written_files) {
            delete nextOverrides[f]
          }
          setDiffOverrides(nextOverrides)
          setDiffOverridesVerified(res.remaining_diff.build_status === 'ok')
          setPendingDiff(res.remaining_diff)
          setMiddleMode('diff')
          await refreshProjectAndBlocks()
          refreshWorkspaces().catch(() => {})
          showToast(
            `已部分写回 ${res.written_files.join(', ')}，剩余 ${res.remaining_diff.files.length} 个文件待审阅`,
          )
          return
        }

        setPendingDiff(null)
        setDiffOverrides({})
        setDiffOverridesVerified(true)
        setMiddleMode('translation')
        const refreshed = await refreshProjectAndBlocks()
        const blks = refreshed?.blks || []
        refreshWorkspaces().catch(() => {})
        if (res.compile_result && !res.compile_result.ok) {
          showToast('文件已写回，但 LaTeX 编译存在报错，PDF 未更新（请点击顶部状态胶囊查看错误）')
        } else {
          showToast(`已原子写回 ${res.written_files.length} 个文件并更新 PDF（支持在左侧栏一键撤回）`)
        }

        const allowAutoTranslate =
          Boolean(project?.trusted_workspace) &&
          (settings?.general.auto_translate_on_accept ?? true) &&
          (settings?.translation.auto_cloud_translation ?? true)
        if (allowAutoTranslate && project?.translation_configured) {
          const newlyPending = blks
            .filter((b) => b.translatable && b.translation_status === 'pending')
            .map((b) => b.block_id)
          if (newlyPending.length > 0) {
            handleTranslateBlocks(newlyPending, false).catch(() => {})
          }
        }
      } catch (err) {
        showToast(`接受修改失败: ${err}`)
      } finally {
        setDiffBusy(false)
      }
    },
    [
      project?.trusted_workspace,
      project?.translation_configured,
      refreshProjectAndBlocks,
      refreshWorkspaces,
      settings?.general.auto_translate_on_accept,
      settings?.translation.auto_cloud_translation,
      handleTranslateBlocks,
      showToast,
    ],
  )

  const handleRejectDiff = useCallback(async () => {
    const curDiff = pendingDiffRef.current
    if (!curDiff || curDiff.status !== 'pending_review') return
    setDiffBusy(true)
    try {
      const res = await api.rejectTurn(curDiff.turn_id)
      setPendingDiff(null)
      setDiffOverrides({})
      setDiffOverridesVerified(true)
      setMiddleMode('translation')
      await refreshSessionsAndUndo()
      if (res.has_accepted_files || res.status === 'partially_accepted') {
        showToast('已放弃剩余待审文件（此前已接受的文件仍可在左侧栏一键撤回）')
      } else {
        showToast('已放弃本次修改并清理 Staging 副本（真实源码未改动）')
      }
    } catch (err) {
      showToast(`放弃失败: ${err}`)
    } finally {
      setDiffBusy(false)
    }
  }, [refreshSessionsAndUndo, showToast])

  // Global Customizable Keyboard Shortcuts (including Ctrl+K and Ctrl+Shift+E)
  useEffect(() => {
    const sc = settings?.shortcuts || {
      open_settings: 'Ctrl+,',
      command_palette: 'Ctrl+K',
      toggle_sidebar: 'Ctrl+Shift+E',
      compile: 'Ctrl+B',
      add_mark: 'Ctrl+M',
      send_agent: 'Ctrl+Enter',
      accept_diff: 'Ctrl+Shift+Enter',
      reject_diff: 'Ctrl+Shift+Backspace',
      toggle_mcp: 'Ctrl+\\',
    }
    const onKeyDown = (e: KeyboardEvent) => {
      // Global UI Zoom shortcuts: Ctrl+= / Ctrl++ / Ctrl+- / Ctrl+0
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        if (e.key === '=' || e.key === '+') {
          e.preventDefault()
          const next = Math.min(130, (settingsRef.current?.appearance.ui_zoom ?? 100) + 5)
          handleSaveSettings({ appearance: { ui_zoom: next } }).catch(() => {})
          showToast(`界面缩放：${next}%`)
          return
        }
        if (e.key === '-') {
          e.preventDefault()
          const next = Math.max(90, (settingsRef.current?.appearance.ui_zoom ?? 100) - 5)
          handleSaveSettings({ appearance: { ui_zoom: next } }).catch(() => {})
          showToast(`界面缩放：${next}%`)
          return
        }
        if (e.key === '0') {
          e.preventDefault()
          handleSaveSettings({ appearance: { ui_zoom: 100 } }).catch(() => {})
          showToast('界面缩放已复位：100%')
          return
        }
      }

      if (matchesShortcut(e, sc.open_settings)) {
        e.preventDefault()
        e.stopPropagation()
        setSettingsInitialTab('general')
        setSettingsOpen((v) => !v)
        return
      }
      if (matchesShortcut(e, sc.command_palette || 'Ctrl+K')) {
        e.preventDefault()
        e.stopPropagation()
        setCommandPaletteOpen((v) => !v)
        return
      }
      if (settingsOpen || projectSettingsOpen || commandPaletteOpen) return

      if (matchesShortcut(e, sc.toggle_sidebar || 'Ctrl+Shift+E')) {
        e.preventDefault()
        e.stopPropagation()
        setSidebarOpen((v) => !v)
        return
      }
      if (matchesShortcut(e, sc.compile)) {
        e.preventDefault()
        e.stopPropagation()
        if (!compiling) handleCompile()
        return
      }
      if (matchesShortcut(e, sc.toggle_mcp)) {
        e.preventDefault()
        e.stopPropagation()
        setMcpMode((v) => !v)
        return
      }
      if (
        matchesShortcut(e, sc.accept_diff) &&
        middleMode === 'diff' &&
        pendingDiff &&
        pendingDiff.status === 'pending_review' &&
        !diffBusy
      ) {
        e.preventDefault()
        e.stopPropagation()
        handleAcceptDiff(undefined, diffOverridesRef.current, false)
        return
      }
      if (
        matchesShortcut(e, sc.reject_diff) &&
        middleMode === 'diff' &&
        pendingDiff &&
        pendingDiff.status === 'pending_review' &&
        !diffBusy
      ) {
        e.preventDefault()
        e.stopPropagation()
        handleRejectDiff()
        return
      }
      if (matchesShortcut(e, sc.send_agent)) {
        e.preventDefault()
        setSendSignal((s) => s + 1)
        return
      }
      if (matchesShortcut(e, sc.add_mark)) {
        e.preventDefault()
        if (contextChip) {
          setMarkDraft({
            source: contextChip.source === 'pdf' ? 'pdf' : 'translation',
            file: contextChip.file,
            start_line: contextChip.start_line,
            end_line: contextChip.end_line,
            block_id: contextChip.block_id,
            selected_text: contextChip.selected_text,
            raw_tex: contextChip.raw_tex,
            confidence: contextChip.confidence,
            confidence_reason: contextChip.confidence_reason,
            anchorX: Math.round(window.innerWidth / 2 - 175),
            anchorY: Math.round(window.innerHeight / 3),
          })
        } else if (activeBlockId) {
          const blk = blocks.find((b) => b.block_id === activeBlockId)
          if (blk) {
            setMarkDraft({
              source: 'block',
              file: blk.file,
              start_line: blk.start_line,
              end_line: blk.end_line,
              block_id: blk.block_id,
              selected_text: (blk.translated_text || blk.skeleton_text).slice(0, 80),
              raw_tex: blk.raw_tex,
              confidence: 'block',
              anchorX: Math.round(window.innerWidth / 2 - 175),
              anchorY: Math.round(window.innerHeight / 3),
            })
          }
        }
      }
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [
    settings?.shortcuts,
    settingsOpen,
    projectSettingsOpen,
    commandPaletteOpen,
    compiling,
    middleMode,
    pendingDiff,
    diffBusy,
    contextChip,
    activeBlockId,
    blocks,
    handleCompile,
    handleAcceptDiff,
    handleRejectDiff,
  ])

  const patchAppearanceOptimistic = useCallback((patch: Partial<AppearanceSettings>) => {
    setSettings((prev) =>
      prev
        ? {
            ...prev,
            appearance: {
              ...prev.appearance,
              ...patch,
            },
          }
        : prev,
    )
    pendingAppearancePatchRef.current = { ...pendingAppearancePatchRef.current, ...patch }
    const seq = ++appearanceSaveSeqRef.current
    if (appearanceSaveTimerRef.current !== null) {
      window.clearTimeout(appearanceSaveTimerRef.current)
    }
    appearanceSaveTimerRef.current = window.setTimeout(() => {
      appearanceSaveTimerRef.current = null
      const payload = pendingAppearancePatchRef.current
      pendingAppearancePatchRef.current = {}
      api
        .updateSettings({ appearance: payload })
        .then((updated) => {
          if (seq === appearanceSaveSeqRef.current) {
            setSettings(updated)
          }
        })
        .catch(() => {})
    }, 250)
  }, [])

  const handleToggleTheme = useCallback(() => {
    const curPref = settingsRef.current?.appearance.theme ?? 'system'
    const curEffective = curPref === 'system' ? resolveSystemTheme() : curPref
    const next = curEffective === 'dark' ? 'light' : 'dark'
    handleSaveSettings({ appearance: { theme: next } }).catch(() => {})
  }, [handleSaveSettings])

  const handleChangePdfColorMode = useCallback(
    (mode: PdfColorMode) => {
      patchAppearanceOptimistic({ pdf_color_mode: mode, pdf_dark_filter: mode !== 'original' })
    },
    [patchAppearanceOptimistic],
  )

  const handleChangeReadingFontSize = useCallback(
    (size: number) => {
      patchAppearanceOptimistic({ translation_font_size: size })
    },
    [patchAppearanceOptimistic],
  )

  const handleRevealPdf = useCallback(async () => {
    const p = projectRef.current?.root_pdf_path
    if (p && window.paperDesktop?.showItemInFolder) {
      const ok = await window.paperDesktop.showItemInFolder(p)
      if (ok) return
    }
    try {
      const res = await api.revealPdf()
      if (!res.ok) showToast(res.error || '无法打开文件夹')
    } catch (err) {
      showToast(`无法定位 PDF: ${err}`)
    }
  }, [showToast])

  const handleToggleViewportLazy = useCallback(
    (next: boolean) => {
      handleSaveSettings({ translation: { auto_viewport_lazy_translate: next } }).catch(() => {})
    },
    [handleSaveSettings],
  )

  const handleRequestMark = useCallback((draft: MarkDraft) => setMarkDraft(draft), [])
  const handleJumpToBlockFromPdf = useCallback((bid: string) => {
    setActiveBlockId(bid)
    setMiddleMode('translation')
  }, [])
  const handleToggleScrollSync = useCallback(() => setScrollSyncLocked((v) => !v), [])
  const handleToggleSidebar = useCallback(() => setSidebarOpen((v) => !v), [])
  const handleOpenSourceFile = useCallback(
    (f: string) => {
      void handleJumpToLocation(f, 1)
    },
    [handleJumpToLocation],
  )
  const handleOpenUpdateModal = useCallback(() => {
    setUpdateApplyResult(null)
    setUpdateModalOpen(true)
  }, [])
  const handleOpenProjectSettings = useCallback(() => setProjectSettingsOpen(true), [])
  const handleOpenGlobalSettings = useCallback(() => {
    setSettingsInitialTab('general')
    setSettingsOpen(true)
  }, [])
  const handleToggleBuildInspector = useCallback(() => setBuildInspectorOpen((v) => !v), [])
  const handleOpenCommandPalette = useCallback(() => setCommandPaletteOpen(true), [])
  const handleOpenGlossary = useCallback(() => setGlossaryOpen(true), [])
  const handleToggleMcpMode = useCallback(() => setMcpMode((v) => !v), [])
  const chooseModel = useCallback((selection: Partial<AgentChoice>) => {
    const choice = resolveChoice(providersRef.current, selection)
    setWanted(choice)
    rememberChoice(projectRef.current?.root_dir || '', sessionIdRef.current, choice)
  }, [])
  const handleChangeProvider = useCallback((provider: string) => chooseModel({ provider }), [chooseModel])
  const handleChangeModel = useCallback((model: string) => chooseModel({
    provider: selectedProviderRef.current, model, effort: effortRef.current,
  }), [chooseModel])
  const handleChangeEffort = useCallback((next: string) => chooseModel({
    provider: selectedProviderRef.current, model: selectedModelRef.current, effort: next,
  }), [chooseModel])
  const handleClearContext = useCallback(() => setContextChip(null), [])
  const handleOpenDiffFromAgent = useCallback(
    (tid: string) => {
      void openDiffForTurn(tid, '内嵌 Agent')
    },
    [openDiffForTurn],
  )
  const handleRefreshQuotaFromAgent = useCallback(
    (pid: string) => refreshQuota(pid, true),
    [refreshQuota],
  )
  const handleOpenProviderSettings = useCallback(() => {
    setSettingsInitialTab('providers')
    setSettingsOpen(true)
  }, [])
  const handleSummarySaved = useCallback((content: string) => setPaperSummary(content), [])
  const handleSendAgentFromPane = useCallback(
    (p: string, mids: number[], atts: ChatAttachment[] = []) =>
      handleSendAgent(p, mids, undefined, undefined, atts),
    [handleSendAgent],
  )
  const handleSteerFromPane = useCallback(
    (p: string, mids: number[], atts: ChatAttachment[] = []) => handleSteerAgent(p, mids, atts),
    [handleSteerAgent],
  )

  const pdfNode = (
    <PdfPane
      key={JSON.stringify([project?.workspace_id, project?.main_tex])}
      mainTex={project?.main_tex}
      projectRoot={project?.root_dir || ''}
      pdfVersion={project?.pdf_version || 0}
      pdfReady={Boolean(project?.pdf_ready)}
      compiling={compiling}
      theme={effectiveTheme}
      pdfColorMode={settings?.appearance.pdf_color_mode ?? 'auto'}
      darkFilter={settings?.appearance.pdf_dark_filter ?? true}
      highlightBoxes={highlightBoxes}
      scrollTarget={pdfScrollTarget}
      marks={marks}
      activeMarkId={activeMarkId}
      lang={lang}
      scrollSyncLocked={scrollSyncLocked}
      onChangePdfColorMode={handleChangePdfColorMode}
      onActivePageChange={handlePdfPageScroll}
      onSelectForAgent={handleSelectForAgent}
      onLockMcpSelection={handleLockMcpSelection}
      onRequestMark={handleRequestMark}
      onClickMarkBadge={handleJumpToMark}
      onJumpToBlock={handleJumpToBlockFromPdf}
    />
  )

  const middleNode =
    middleMode === 'diff' && pendingDiff ? (
      <DiffPane
        diff={pendingDiff}
        sourceLabel={pendingDiffSource}
        theme={effectiveTheme}
        fontSize={settings?.appearance.diff_font_size ?? 13}
        busy={diffBusy}
        overrides={diffOverrides}
        overridesVerified={diffOverridesVerified}
        onOverridesChange={setDiffOverrides}
        onOverridesVerifiedChange={setDiffOverridesVerified}
        onAccept={handleAcceptDiff}
        onReject={handleRejectDiff}
        onToast={showToast}
      />
    ) : middleMode === 'source' ? (
      <SourcePane
        key={project?.workspace_id}
        workspaceId={project?.workspace_id || ''}
        projectRoot={project?.root_dir || ''}
        files={project?.files || EMPTY_FILES}
        defaultFile={project?.main_tex || 'main.tex'}
        jumpTarget={sourceJumpTarget}
        fontSize={settings?.appearance.diff_font_size ?? 13}
        theme={effectiveTheme}
        lockedReadOnly={Boolean(pendingDiff && pendingDiff.status === 'pending_review')}
        drafts={sourceDrafts}
        onDraftsChange={setSourceDrafts}
        onSaved={async () => {
          await refreshProjectAndBlocks()
        }}
        onRequestMark={handleRequestMark}
      />
    ) : (
      <TranslationPane
        key={JSON.stringify([project?.workspace_id, project?.main_tex])}
        positionKey={readingKey('translation', project?.root_dir, project?.main_tex)}
        blocks={blocks}
        macros={project?.macros || EMPTY_MACROS}
        bibMap={bibMap}
        activeBlockId={activeBlockId}
        marks={marks}
        activeMarkId={activeMarkId}
        translating={translating}
        translationConfigured={Boolean(project?.translation_configured)}
        appearance={settings?.appearance}
        autoViewportLazy={
          Boolean(project?.trusted_workspace) && Boolean(settings?.translation.auto_viewport_lazy_translate)
        }
        autoCloudEnabled={
          Boolean(project?.trusted_workspace) && (settings?.translation.auto_cloud_translation ?? true)
        }
        scrollSyncLocked={scrollSyncLocked}
        lang={lang}
        onToggleAutoViewportLazy={handleToggleViewportLazy}
        onChangeFontSize={handleChangeReadingFontSize}
        onToggleScrollSync={handleToggleScrollSync}
        onVisibleBlockScroll={handleTranslationScroll}
        onBlockClick={handleBlockClick}
        onTranslateBlocks={handleTranslateBlocks}
        onSelectForAgent={handleSelectForAgent}
        onLockMcpSelection={handleLockMcpSelection}
        onRequestMark={handleRequestMark}
        onClickMarkBadge={handleJumpToMark}
      />
    )

  return (
    <div className="h-screen w-screen flex flex-col bg-[var(--pw-bg-app)] text-[var(--pw-text-primary)] overflow-hidden">
      <TopBar
        project={project}
        workspaces={workspaces}
        compiling={compiling}
        translating={translating}
        lastCompile={lastCompile}
        middleMode={middleMode}
        hasPendingDiff={Boolean(pendingDiff)}
        mcpMode={mcpMode}
        lockedSelection={lockedSelection}
        marks={marks}
        activeMarkId={activeMarkId}
        theme={effectiveTheme}
        lang={lang}
        settingsShortcut={settings?.shortcuts.open_settings || 'Ctrl+,'}
        availableUpdate={updateInfo}
        onOpenUpdateModal={handleOpenUpdateModal}
        onOpenProject={handleOpenProject}
        onPatchWorkspace={handlePatchWorkspace}
        onRemoveWorkspace={handleRemoveWorkspace}
        onOpenProjectSettings={handleOpenProjectSettings}
        onOpenGlobalSettings={handleOpenGlobalSettings}
        onOpenBuildInspector={handleToggleBuildInspector}
        onRevealPdf={handleRevealPdf}
        onOpenCommandPalette={handleOpenCommandPalette}
        onCompile={handleCompile}
        onTranslateAll={handleTranslateAllPending}
        onChangeMiddleMode={setMiddleMode}
        onOpenGlossary={handleOpenGlossary}
        onToggleMcpMode={handleToggleMcpMode}
        onUnlockSelection={handleUnlockSelection}
        onToggleTheme={handleToggleTheme}
        onToggleMark={handleToggleMark}
        onToggleAllMarks={handleToggleAllMarks}
        onEditMarkInstruction={handleEditMarkInstruction}
        onDeleteMark={handleDeleteMark}
        onJumpToMark={handleJumpToMark}
      />

      {/* Untrusted Workspace First-Open Banner & WS Disconnected Notice */}
      {project && project.trusted_workspace === false && (
        <div className="shrink-0 px-4 py-2 bg-amber-500/10 border-b border-amber-500/30 flex items-center justify-between gap-3 text-sm text-amber-800 dark:text-amber-200">
          <div className="flex items-center gap-2 min-w-0">
            <ShieldAlert className="w-4 h-4 shrink-0" />
            <span className="truncate">
              首次打开该论文目录（{project.root_dir}），当前仅启用纯静态解析。是否信任并启用自动 LaTeX 编译？
            </span>
          </div>
          <button
            type="button"
            disabled={trustBusy}
            onClick={handleTrustWorkspace}
            className="shrink-0 h-8 px-3 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium text-[13px] disabled:opacity-50"
          >
            {trustBusy ? '信任并编译中...' : '信任并启用自动编译'}
          </button>
        </div>
      )}

      {!wsConnected && (
        <div className="shrink-0 px-4 py-1.5 bg-[var(--pw-bg-subtle)] border-b border-[var(--pw-border)] flex items-center gap-2 text-xs text-[var(--pw-text-muted)]">
          <WifiOff className="w-3.5 h-3.5 text-amber-500" />
          <span>实时事件通道正在重连本地服务，重连后将自动恢复待审阅 Diff 状态…</span>
        </div>
      )}

      {/* IDE Shell: Left Collapsible Activity Rail + Resizable Split Workspace */}
      <main className="flex-1 min-h-0 flex">
        <LeftSidebar
          open={sidebarOpen}
          activeTab={sidebarTab}
          blocks={blocks}
          marks={marks}
          activeBlockId={activeBlockId}
          workspaces={workspaces}
          currentProjectRoot={project?.root_dir || ''}
          sessions={sessions}
          activeSessionId={sessionId}
          undoableTurn={undoableTurn}
          undoBusy={undoBusy}
          sourceFiles={project?.files || EMPTY_FILES}
          figures={projectFigures}
          lang={lang}
          onToggleOpen={handleToggleSidebar}
          onChangeTab={setSidebarTab}
          onJumpToBlock={handleBlockClick}
          onOpenProject={handleOpenProject}
          onLoadSession={handleLoadSession}
          onDeleteSession={handleDeleteSession}
          onNewSession={handleNewSession}
          onUndoLastTurn={handleUndoLastTurn}
          onOpenSourceFile={handleOpenSourceFile}
        />

        <div className="flex-1 min-w-0 h-full">
          {mcpMode ? (
            <Group
              key="layout-2pane"
              orientation="horizontal"
              groupRef={group2Ref}
              defaultLayout={layout2.defaultLayout}
              onLayoutChanged={layout2.onLayoutChanged}
              className="h-full w-full"
            >
              <Panel id="pdf" defaultSize="50%" minSize="22%">
                {pdfNode}
              </Panel>
              <Separator className="pw-resize-handle" onDoubleClick={resetLayout} title="拖拽调整宽度 · 双击复位" />
              <Panel id="middle" defaultSize="50%" minSize="22%">
                <Suspense fallback={<div className="p-4 text-sm">正在载入本地编辑器…</div>}>{middleNode}</Suspense>
              </Panel>
            </Group>
          ) : (
            <Group
              key="layout-3pane"
              orientation="horizontal"
              groupRef={group3Ref}
              defaultLayout={layout3.defaultLayout}
              onLayoutChanged={layout3.onLayoutChanged}
              className="h-full w-full"
            >
              <Panel id="pdf" defaultSize="40%" minSize="20%">
                {pdfNode}
              </Panel>
              <Separator className="pw-resize-handle" onDoubleClick={resetLayout} title="拖拽调整宽度 · 双击复位" />
              <Panel id="middle" defaultSize="35%" minSize="20%">
                <Suspense fallback={<div className="p-4 text-sm">正在载入本地编辑器…</div>}>{middleNode}</Suspense>
              </Panel>
              <Separator className="pw-resize-handle" onDoubleClick={resetLayout} title="拖拽调整宽度 · 双击复位" />
              <Panel id="agent" defaultSize="25%" minSize="18%">
                <AgentPane
                  draftKey={restoringChat ? '' : chatDraftKey(project?.root_dir || '', sessionId)}
                  providers={providers}
                  selectedProvider={selectedProvider}
                  selectedModel={selectedModel}
                  effort={effort}
                  mode={agentMode}
                  permissionMode={permissionMode}
                  pendingPermissions={pendingPermissions}
                  running={agentRunning}
                  messages={messages}
                  queuedMessages={queuedMessages}
                  contextChip={contextChip}
                  marks={marks}
                  activeMarkId={activeMarkId}
                  quota={quotas[selectedProvider]}
                  providerUsage={providerUsage}
                  slashCommands={settings?.commands.slash_commands || EMPTY_SLASH_COMMANDS}
                  globalRules={settings?.commands.global_rules || ''}
                  paperSummary={paperSummary}
                  sourceFiles={project?.files || EMPTY_FILES}
                  blocks={blocks}
                  bibEntries={bibEntries}
                  lang={lang}
                  sendSignal={sendSignal}
                  onChangeProvider={handleChangeProvider}
                  onChangeModel={handleChangeModel}
                  onChangeEffort={handleChangeEffort}
                  onChangeMode={setAgentMode}
                  onChangePermissionMode={handlePermissionMode}
                  onReplyPermission={handleReplyPermission}
                  onClearContext={handleClearContext}
                  onNewSession={handleNewSession}
                  onSend={handleSendAgentFromPane}
                  onSteer={handleSteerFromPane}
                  onEnqueue={handleEnqueueMessage}
                  onEditQueued={handleEditQueuedMessage}
                  onRemoveQueued={handleRemoveQueuedMessage}
                  onSteerQueued={handleSteerQueuedMessage}
                  onEditAndResend={handleEditAndResend}
                  onRetryMessage={handleRetryMessage}
                  onToast={showToast}
                  onInterrupt={handleInterruptAgent}
                  onOpenDiff={handleOpenDiffFromAgent}
                  onRefreshQuota={handleRefreshQuotaFromAgent}
                  onOpenProviderSettings={handleOpenProviderSettings}
                  onSummarySaved={handleSummarySaved}
                  onConvertFindingToMark={handleConvertFindingToMark}
                  onJumpToLocation={handleJumpToLocation}
                  onToggleMark={handleToggleMark}
                  onToggleAllMarks={handleToggleAllMarks}
                  onEditMarkInstruction={handleEditMarkInstruction}
                  onDeleteMark={handleDeleteMark}
                  onJumpToMark={handleJumpToMark}
                />
              </Panel>
            </Group>
          )}
        </div>
      </main>

      <BuildInspector
        open={buildInspectorOpen}
        project={project}
        lastCompile={lastCompile}
        lang={lang}
        onClose={() => setBuildInspectorOpen(false)}
        onRevealPdf={handleRevealPdf}
        onJumpToLocation={handleJumpToLocation}
        onAgentFix={(diagPrompt) => {
          setMcpMode(false)
          setAgentMode('edit')
          handleSendAgent(diagPrompt, [], 'edit')
        }}
      />

      <CommandPalette
        open={commandPaletteOpen}
        project={project}
        blocks={blocks}
        workspaces={workspaces}
        canUndo={Boolean(undoableTurn)}
        lang={lang}
        onClose={() => setCommandPaletteOpen(false)}
        onJumpToBlock={handleBlockClick}
        onOpenProject={handleOpenProject}
        onSwitchMainTex={async (texFile) => {
          const updated = await api.updateProjectSettings({ main_tex: texFile })
          setProject(updated)
          await handleCompile()
        }}
        onCompile={() => handleCompile()}
        onRunCheck={() => {
          setMcpMode(false)
          setAgentMode('ask')
          handleSendAgent('/check', [], 'ask')
        }}
        onUndoLastTurn={handleUndoLastTurn}
        onOpenSettings={() => {
          setSettingsInitialTab('general')
          setSettingsOpen(true)
        }}
        onOpenProjectSettings={() => setProjectSettingsOpen(true)}
        onToggleTheme={handleToggleTheme}
        onToggleSidebar={() => setSidebarOpen((v) => !v)}
        onToggleMcp={() => setMcpMode((v) => !v)}
      />

      <MarkPopover
        draft={markDraft}
        quickTags={settings?.commands.quick_mark_tags}
        onClose={() => setMarkDraft(null)}
        onSubmit={handleCreateMark}
      />

      <GlossaryModal
        onChanged={reloadTranslations}
        open={glossaryOpen}
        onClose={() => setGlossaryOpen(false)}
        onRetranslateBlocks={async (ids) => {
          await handleTranslateBlocks(ids, true)
        }}
      />

      <SettingsModal
        onCacheCleared={reloadTranslations}
        open={settingsOpen}
        initialTab={settingsInitialTab}
        settings={settings}
        providers={providers}
        quotas={quotas}
        lang={lang}
        updateInfo={updateInfo}
        checkingUpdates={checkingUpdates}
        onCheckUpdates={() => handleCheckUpdates(false)}
        onOpenUpdateModal={() => {
          setSettingsOpen(false)
          setUpdateApplyResult(null)
          setUpdateModalOpen(true)
        }}
        onClose={() => setSettingsOpen(false)}
        onSaveSettings={handleSaveSettings}
        onRefreshProviders={async () => {
          await refreshProviders(true)
        }}
        onRefreshQuota={refreshSettingsQuota}
        onToast={showToast}
      />

      <UpdateModal
        confirmDrafts={confirmDrafts}
        open={updateModalOpen}
        info={updateInfo}
        applying={applyingUpdate}
        applyResult={updateApplyResult}
        downloadingInstaller={downloadingInstaller}
        installerResult={installerResult}
        onClose={() => setUpdateModalOpen(false)}
        onApplyUpdate={handleApplyUpdate}
        onDownloadInstaller={handleDownloadInstaller}
        onSkipVersion={handleSkipUpdateVersion}
      />

      <ProjectSettingsModal
        open={projectSettingsOpen}
        project={project}
        lang={lang}
        onClose={() => setProjectSettingsOpen(false)}
        onUpdated={(updated) => {
          setProject(updated)
          refreshProjectAndBlocks().catch(() => {})
        }}
        onCleanRebuildDone={async (res) => {
          setLastCompile(res)
          await refreshProjectAndBlocks()
        }}
        onSummarySaved={(content) => setPaperSummary(content)}
        onToast={showToast}
      />

      {toast && (
        <div className="fixed bottom-4 left-1/2 -translate-x-1/2 z-50 px-3.5 py-2 rounded-full bg-zinc-900 dark:bg-zinc-100 text-zinc-100 dark:text-zinc-900 text-xs shadow-xl border border-zinc-700/60 dark:border-zinc-300">
          {toast}
        </div>
      )}
    </div>
  )
}
