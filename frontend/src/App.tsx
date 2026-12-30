import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
  BibEntry,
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
  ProjectFigureAsset,
  ProjectInfo,
  ProviderInfo,
  ProviderQuota,
  ProviderUsageSnapshot,
  SelectionContext,
  TurnDiffResponse,
  UndoableTurnInfo,
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateInstallerDownloadResponse,
  WorkspaceProjectItem,
} from './types'
import { dispatchTaskNotification } from './utils/notifications'
import { matchesShortcut } from './utils/shortcuts'
import { reconcileActiveTurnState } from './utils/turnSync'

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

  const [providers, setProviders] = useState<ProviderInfo[]>([])
  const [quotas, setQuotas] = useState<Record<string, ProviderQuota>>({})
  const [providerUsage, setProviderUsage] = useState<ProviderUsageSnapshot | null>(null)

  const [selectedProvider, setSelectedProvider] = useState('codex')
  const [selectedModel, setSelectedModel] = useState('')
  const [effort, setEffort] = useState('medium')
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
  const locationRequest = useRef<AbortController | null>(null)
  useEffect(() => {
    setHighlightBoxes([])
    return () => locationRequest.current?.abort()
  }, [project?.workspace_id, project?.main_tex, project?.pdf_version, project?.pdf_ready])
  const [activeBlockId, setActiveBlockId] = useState('')
  const [contextChip, setContextChip] = useState<SelectionContext | null>(null)
  const [lockedSelection, setLockedSelection] = useState<ActiveSelectionState | null>(null)
  const [marks, setMarks] = useState<MarkItem[]>([])
  const [activeMarkId, setActiveMarkId] = useState<number | null>(null)
  const [markDraft, setMarkDraft] = useState<MarkDraft | null>(null)

  const [messages, setMessages] = useState<ChatMessageItem[]>([])
  const [agentRunning, setAgentRunning] = useState(false)
  const [sessionId, setSessionId] = useState<string>('')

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
  const settingsRef = useRef(settings)
  settingsRef.current = settings
  const messagesRef = useRef(messages)
  messagesRef.current = messages
  const sessionIdRef = useRef(sessionId)
  sessionIdRef.current = sessionId
  const blocksRef = useRef(blocks)
  blocksRef.current = blocks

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

  const refreshProjectAndBlocks = useCallback(async () => {
    const [info, blks, mks, sum, bibs, assets] = await Promise.all([
      api.getProject(),
      api.getBlocks(),
      api.listMarks('active'),
      api.getSummary().catch(() => ({ content: '' })),
      api.listBib().catch(() => [] as BibEntry[]),
      api.listProjectAssets().catch(() => ({ sources: [] as string[], figures: [] as ProjectFigureAsset[] })),
    ])
    setProject(info)
    setBlocks(blks)
    setMarks(mks)
    setPaperSummary(sum.content || '')
    setBibEntries(bibs)
    setProjectFigures(assets.figures || [])
    refreshSessionsAndUndo().catch(() => {})
    return { info, blks, mks }
  }, [refreshSessionsAndUndo])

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

  const syncActiveTurnState = useCallback(async () => {
    try {
      const state = await api.getActiveTurn()
      const action = reconcileActiveTurnState(state, pendingDiffRef.current)
      runningTurn.current = state.running_turn_id || ''
      setAgentRunning(action.running)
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

  const persistCurrentSession = useCallback(
    async (msgs: ChatMessageItem[], sid: string) => {
      if (!msgs.length || !sid) return
      const firstUser = msgs.find((m) => m.role === 'user')?.text || '短会话记录'
      try {
        await api.saveSession({
          session_id: sid,
          title: firstUser.slice(0, 60),
          provider: selectedProviderRef.current,
          model: selectedModelRef.current,
          messages: msgs,
        })
        const list = await api.listSessions()
        setSessions(list)
      } catch {
        // ignore persistence hiccups
      }
    },
    [],
  )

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

  // Initial boot
  useEffect(() => {
    const boot = async () => {
      try {
        const [gs, { info }, wsList, provs, selRes] = await Promise.all([
          api.getSettings(),
          refreshProjectAndBlocks(),
          api.listProjects(),
          api.listProviders(),
          api.getSelection(),
        ])
        setSettings(gs)
        setWorkspaces(wsList)
        setProviders(provs)

        const preferred =
          provs.find((p) => p.authenticated) || provs.find((p) => p.available) || provs[0]
        if (preferred) {
          setSelectedProvider(preferred.id)
          const defModel =
            preferred.models.find((m) => m.id === preferred.default_model) || preferred.models[0]
          setSelectedModel(defModel?.id || preferred.default_model || '')
          if (defModel?.default_effort) {
            setEffort(defModel.default_effort)
          }
          if (preferred.supports_quota) {
            refreshQuota(preferred.id, false).catch(() => {})
          }
        }
        if (selRes.selection && selRes.selection.locked) {
          setLockedSelection(selRes.selection)
        }
        await syncActiveTurnState()
        // Security gate: only auto-compile on boot when the workspace is explicitly trusted
        if (!info.pdf_ready && info.trusted_workspace) {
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
        showToast(`初始化失败: ${err}`)
      }
    }
    boot()
  }, [refreshProjectAndBlocks, refreshQuota, showToast, syncActiveTurnState])

  // WebSocket real-time hub
  useEffect(() => {
    const sock = createEventsSocket(
      (type, payload) => {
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
        setProviderUsage(payload as ProviderUsageSnapshot)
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
          showToast(
            uiLang === 'en'
              ? `External change detected (${preview}${suffix}) — outline & blocks synced`
              : `检测到外部文件更新（${preview}${suffix}），已自动同步大纲与译文块`,
          )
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
        const mid = streamingMsgIdRef.current
        if (!mid) return
        const findings = (payload.findings || []) as CheckFinding[]
        setMessages((prev) =>
          prev.map((m) => (m.id === mid ? { ...m, checkFindings: findings } : m)),
        )
        return
      }
      if (type === 'message_delta') {
        const mid = streamingMsgIdRef.current
        if (!mid) return
        setMessages((prev) =>
          prev.map((m) => (m.id === mid ? { ...m, text: m.text + (payload.delta || '') } : m)),
        )
        return
      }
      if (type === 'thought') {
        const mid = streamingMsgIdRef.current
        if (!mid) return
        setMessages((prev) =>
          prev.map((m) =>
            m.id === mid ? { ...m, thoughts: (m.thoughts || '') + (payload.delta || '') } : m,
          ),
        )
        return
      }
      if (type === 'tool_call') {
        const mid = streamingMsgIdRef.current
        if (!mid) return
        setMessages((prev) =>
          prev.map((m) =>
            m.id === mid
              ? { ...m, tools: [...(m.tools || []), { name: payload.name, detail: payload.detail }] }
              : m,
          ),
        )
        return
      }
      if (type === 'tool_result') {
        const mid = streamingMsgIdRef.current
        if (!mid) return
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== mid) return m
            const tools = [...(m.tools || [])]
            if (tools.length > 0) {
              tools[tools.length - 1] = {
                ...tools[tools.length - 1],
                status: payload.status || 'done',
                detail: payload.detail || tools[tools.length - 1].detail,
              }
            }
            return { ...m, tools }
          }),
        )
        return
      }
      if (type === 'diff_ready') {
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
        openDiffForTurn(payload.turn_id, label)
        return
      }
      if (type === 'error') {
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
        if (runningTurn.current && runningTurn.current !== payload.turn_id) return
        runningTurn.current = ''
        setAgentRunning(false)
        const mid = streamingMsgIdRef.current
        let updatedMsgs: ChatMessageItem[] = messagesRef.current
        if (mid) {
          setMessages((prev) => {
            updatedMsgs = prev.map((m) =>
              m.id === mid
                ? {
                    ...m,
                    text: m.text || payload.final_message || '已完成。',
                    status: payload.status === 'failed' ? 'error' : 'done',
                  }
                : m,
            )
            return updatedMsgs
          })
        }
        streamingMsgIdRef.current = ''
        refreshQuota(selectedProviderRef.current, true).catch(() => {})
        // Auto-save current session snapshot into SQLite
        window.setTimeout(() => {
          if (sessionIdRef.current && messagesRef.current.length > 0) {
            persistCurrentSession(messagesRef.current, sessionIdRef.current)
          }
        }, 120)

        if (payload.status === 'failed') {
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'error',
            title: 'Paper Workbench · Agent 任务失败',
            body: '当前改稿或核查任务执行失败，请切回查看详情。',
            action: 'agent',
          }).catch(() => {})
        } else if (payload.status !== 'cancelled') {
          const hasDiff = Boolean(payload.has_diff)
          dispatchTaskNotification({
            settings: settingsRef.current?.notifications,
            event: 'agent_done',
            title: hasDiff ? 'Paper Workbench · 改稿完成，待审阅 Diff' : 'Paper Workbench · Agent 审校/回复完成',
            body: hasDiff
              ? 'Staging 编译校验已完成，点击切回 Diff 审阅视图。'
              : '回复已生成，点击返回查看结果。',
            action: hasDiff ? 'diff' : 'agent',
            turnId: payload.turn_id,
            onBrowserClick: () => {
              if (hasDiff && payload.turn_id) openDiffForTurn(payload.turn_id, '内嵌 Agent')
            },
          }).catch(() => {})
        }
      }
    },
      {
        onStatusChange: (connected) => setWsConnected(connected),
        onOpen: () => {
          syncActiveTurnState().catch(() => {})
        },
      },
    )
    wsRef.current = sock
    return () => sock.close()
  }, [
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

  const handleOpenProject = async (dir: string) => {
    if (!confirmDrafts()) return

    try {
      if (sessionId && messages.length > 0) {
        await persistCurrentSession(messages, sessionId)
      }
      const openedInfo = await api.openProject(dir)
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
      setContextChip(null)
      setLockedSelection(null)
      setMessages([])
      setSessionId('')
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
      showToast(`打开工程失败: ${err}`)
    } finally {
      setCompiling(false)
    }
  }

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

  const handlePatchWorkspace = async (path: string, patch: { alias?: string; pinned?: boolean }) => {
    const res = await api.patchProject({ path, ...patch })
    setWorkspaces(res.projects)
  }

  const handleRemoveWorkspace = async (path: string) => {
    const res = await api.removeProject(path)
    setWorkspaces(res.projects)
  }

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

  const handleTranslateAllPending = async () => {
    const pending = blocks
      .filter((b) => b.translatable && (['pending', 'stale', 'error'].includes(b.translation_status)))
      .map((b) => b.block_id)
    if (!pending.length) {
      showToast('所有段落均已命中内容寻址缓存，无需重复翻译。')
      return
    }
    await handleTranslateBlocks(pending, false)
  }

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

  const handleBlockClick = useCallback((blk: DocumentBlockView) => {
    setActiveBlockId(blk.block_id)
    if (middleMode === 'source') setMiddleMode('translation')
    return locatePdf(blk.file, blk.start_line, blk.end_line)
  }, [middleMode, locatePdf])

  const handleJumpToLocation = useCallback(
    async (file: string, line: number) => {
      if (!file) return
      setMiddleMode('source')
      setSourceJumpTarget((prev) => ({ file, line, seq: (prev?.seq ?? 0) + 1 }))
      await locatePdf(file, line)
    },
    [locatePdf],
  )

  // Bidirectional Scroll Sync: PDF page scroll -> Translation block
  const handlePdfPageScroll = useCallback((page: number, totalPages: number) => {
    const list = blocksRef.current
    if (!list.length || totalPages <= 0) return
    const ratio = (page - 1) / Math.max(1, totalPages)
    const idx = Math.min(list.length - 1, Math.max(0, Math.floor(ratio * list.length)))
    setActiveBlockId(list[idx].block_id)
  }, [])

  // Bidirectional Scroll Sync: Translation visible block -> PDF page
  const handleTranslationScroll = useCallback((blk: DocumentBlockView) =>
    locatePdf(blk.file, blk.start_line, blk.end_line), [locatePdf])

  const handleSelectForAgent = (ctx: SelectionContext, mode: 'edit' | 'ask') => {
    setContextChip(ctx)
    setAgentMode(mode)
    if (mcpMode) {
      setMcpMode(false)
    }
    api
      .setSelection({
        ...ctx,
        locked: false,
        doc_revision: project?.doc_revision || 1,
      })
      .catch(() => {})
  }

  const handleLockMcpSelection = async (ctx: SelectionContext) => {
    try {
      const res = await api.setSelection({
        ...ctx,
        locked: true,
        doc_revision: project?.doc_revision || 1,
      })
      setLockedSelection(res.selection)
      showToast(`已锁定 MCP 选区：${ctx.file}:${ctx.start_line}-${ctx.end_line} (r${res.selection.doc_revision})`)
    } catch (err) {
      showToast(`锁定 MCP 选区失败: ${err}`)
    }
  }

  const handleUnlockSelection = async () => {
    await api.clearSelection()
    setLockedSelection(null)
  }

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

  const handleConvertFindingToMark = async (finding: CheckFinding) => {
    const file = finding.file || project?.main_tex || 'main.tex'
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
  }

  const handleToggleMark = async (markId: number, selected: boolean) => {
    await api.updateMark(markId, { selected })
    await refreshMarks()
  }

  const handleToggleAllMarks = async (selected: boolean) => {
    await api.selectAllMarks(selected)
    await refreshMarks()
  }

  const handleEditMarkInstruction = async (markId: number, instruction: string) => {
    await api.updateMark(markId, { instruction })
    await refreshMarks()
  }

  const handleDeleteMark = async (markId: number) => {
    await api.deleteMark(markId)
    if (activeMarkId === markId) setActiveMarkId(null)
    await Promise.all([refreshMarks(), refreshWorkspaces()])
  }

  const handleJumpToMark = async (mark: MarkItem) => {
    setActiveMarkId(mark.id)
    if (mark.block_id) {
      setActiveBlockId(mark.block_id)
      if (middleMode === 'source') setMiddleMode('translation')
    }
    if (mark.pdf_boxes && mark.pdf_boxes.length > 0) {
      locationRequest.current?.abort()
      setHighlightBoxes(mark.pdf_boxes)
    } else {
      await locatePdf(mark.file, mark.start_line)
    }
  }

  const handleSendAgent = useCallback(
    (prompt: string, markIds: number[] = [], modeOverride?: 'edit' | 'ask'): boolean => {
      const effectiveMode = modeOverride || agentMode
      const selectedMarks = marks.filter((m) => markIds.includes(m.id))
      const displayText =
        prompt ||
        (selectedMarks.length > 0
          ? `批量处理 ${selectedMarks.length} 条批注：${selectedMarks.map((m) => `#${m.mark_no}`).join(' ')}`
          : '')
      const sid = sessionId || `sess_${Date.now()}`
      const sent = wsRef.current?.send('agent_turn', {
        provider: selectedProvider,
        model: selectedModel,
        effort,
        mode: effectiveMode,
        prompt,
        context: contextChip,
        mark_ids: markIds,
        session_id: sid,
        new_session: !sessionId,
      })
      if (!sent) {
        showToast('WebSocket 尚未连接（正在重连后端服务），消息未发送，请稍候重试。')
        setAgentRunning(false)
        return false
      }
      if (!sessionId) setSessionId(sid)
      const userMsg: ChatMessageItem = {
        id: `usr_${Date.now()}`,
        role: 'user',
        text: displayText,
        contextChip,
      }
      setMessages((prev) => [...prev, userMsg])
      return true
    },
    [agentMode, contextChip, effort, marks, selectedModel, selectedProvider, sessionId, showToast],
  )

  const handleInterruptAgent = useCallback(async () => {
    try {
      if (!runningTurn.current) {
        await syncActiveTurnState()
        return
      }
      const res = await api.cancelActiveTurn(runningTurn.current)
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
  }, [showToast, syncActiveTurnState])

  const handleNewSession = useCallback(async () => {
    if (sessionId && messages.length > 0) {
      await persistCurrentSession(messages, sessionId)
    }
    setSessionId('')
    setMessages([])
    setProviderUsage(null)
    showToast('旧会话已归档保存，已开启新的短会话')
  }, [messages, persistCurrentSession, sessionId, showToast])

  const handleLoadSession = async (sid: string) => {
    try {
      if (sessionId && sessionId !== sid && messages.length > 0) {
        await persistCurrentSession(messages, sessionId)
      }
      const detail = await api.getSession(sid)
      setSessionId(detail.session_id)
      setMessages(detail.messages || [])
      if (mcpMode) setMcpMode(false)
      showToast(`已载入历史会话：${detail.title}`)
    } catch (err) {
      showToast(`载入会话失败: ${err}`)
    }
  }

  const handleDeleteSession = async (sid: string) => {
    await api.deleteSession(sid)
    if (sessionId === sid) {
      setSessionId('')
      setMessages([])
    }
    await refreshSessionsAndUndo()
  }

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
        const { blks } = await refreshProjectAndBlocks()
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

  const handleToggleTheme = () => {
    const next = effectiveTheme === 'dark' ? 'light' : 'dark'
    handleSaveSettings({ appearance: { theme: next } }).catch(() => {})
  }

  const handleChangePdfColorMode = (mode: PdfColorMode) => {
    handleSaveSettings({
      appearance: { pdf_color_mode: mode, pdf_dark_filter: mode !== 'original' },
    }).catch(() => {})
  }

  const handleChangeReadingFontSize = (size: number) => {
    handleSaveSettings({ appearance: { translation_font_size: size } }).catch(() => {})
  }

  const handleRevealPdf = async () => {
    const p = project?.root_pdf_path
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
  }

  const handleToggleViewportLazy = (next: boolean) => {
    handleSaveSettings({ translation: { auto_viewport_lazy_translate: next } }).catch(() => {})
  }

  const pdfNode = (
    <PdfPane
      projectRoot={project?.root_dir || ''}
      pdfVersion={project?.pdf_version || 0}
      pdfReady={Boolean(project?.pdf_ready)}
      compiling={compiling}
      theme={effectiveTheme}
      pdfColorMode={settings?.appearance.pdf_color_mode ?? 'auto'}
      darkFilter={settings?.appearance.pdf_dark_filter ?? true}
      highlightBoxes={highlightBoxes}
      marks={marks}
      activeMarkId={activeMarkId}
      lang={lang}
      scrollSyncLocked={scrollSyncLocked}
      onChangePdfColorMode={handleChangePdfColorMode}
      onActivePageChange={handlePdfPageScroll}
      onSelectForAgent={handleSelectForAgent}
      onLockMcpSelection={handleLockMcpSelection}
      onRequestMark={(draft) => setMarkDraft(draft)}
      onClickMarkBadge={handleJumpToMark}
      onJumpToBlock={(bid) => {
        setActiveBlockId(bid)
        setMiddleMode('translation')
      }}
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
        files={project?.files || []}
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
        onRequestMark={(draft) => setMarkDraft(draft)}
      />
    ) : (
      <TranslationPane
        key={project?.workspace_id}
        blocks={blocks}
        macros={project?.macros || {}}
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
        onToggleScrollSync={() => setScrollSyncLocked((v) => !v)}
        onVisibleBlockScroll={handleTranslationScroll}
        onBlockClick={handleBlockClick}
        onTranslateBlocks={handleTranslateBlocks}
        onSelectForAgent={handleSelectForAgent}
        onLockMcpSelection={handleLockMcpSelection}
        onRequestMark={(draft) => setMarkDraft(draft)}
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
        onOpenUpdateModal={() => {
          setUpdateApplyResult(null)
          setUpdateModalOpen(true)
        }}
        onOpenProject={handleOpenProject}
        onPatchWorkspace={handlePatchWorkspace}
        onRemoveWorkspace={handleRemoveWorkspace}
        onOpenProjectSettings={() => setProjectSettingsOpen(true)}
        onOpenGlobalSettings={() => {
          setSettingsInitialTab('general')
          setSettingsOpen(true)
        }}
        onOpenBuildInspector={() => setBuildInspectorOpen((v) => !v)}
        onRevealPdf={handleRevealPdf}
        onOpenCommandPalette={() => setCommandPaletteOpen(true)}
        onCompile={handleCompile}
        onTranslateAll={handleTranslateAllPending}
        onChangeMiddleMode={setMiddleMode}
        onOpenGlossary={() => setGlossaryOpen(true)}
        onToggleMcpMode={() => setMcpMode((v) => !v)}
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
          sourceFiles={project?.files || []}
          figures={projectFigures}
          lang={lang}
          onToggleOpen={() => setSidebarOpen((v) => !v)}
          onChangeTab={setSidebarTab}
          onJumpToBlock={handleBlockClick}
          onOpenProject={handleOpenProject}
          onLoadSession={handleLoadSession}
          onDeleteSession={handleDeleteSession}
          onNewSession={handleNewSession}
          onUndoLastTurn={handleUndoLastTurn}
          onOpenSourceFile={(f) => handleJumpToLocation(f, 1)}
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
                  providers={providers}
                  selectedProvider={selectedProvider}
                  selectedModel={selectedModel}
                  effort={effort}
                  mode={agentMode}
                  running={agentRunning}
                  messages={messages}
                  contextChip={contextChip}
                  marks={marks}
                  activeMarkId={activeMarkId}
                  quota={quotas[selectedProvider]}
                  providerUsage={providerUsage}
                  slashCommands={settings?.commands.slash_commands || []}
                  globalRules={settings?.commands.global_rules || ''}
                  paperSummary={paperSummary}
                  sourceFiles={project?.files || []}
                  blocks={blocks}
                  bibEntries={bibEntries}
                  lang={lang}
                  sendSignal={sendSignal}
                  onChangeProvider={(id) => {
                    setSelectedProvider(id)
                    const found = providers.find((p) => p.id === id)
                    const defModel =
                      found?.models.find((m) => m.id === found.default_model) || found?.models[0]
                    setSelectedModel(defModel?.id || found?.default_model || '')
                    if (defModel?.default_effort) {
                      setEffort(defModel.default_effort)
                    }
                    if (found?.supports_quota) {
                      refreshQuota(id, false).catch(() => {})
                    }
                  }}
                  onChangeModel={setSelectedModel}
                  onChangeEffort={setEffort}
                  onChangeMode={setAgentMode}
                  onClearContext={() => setContextChip(null)}
                  onNewSession={handleNewSession}
                  onSend={(p, mids) => handleSendAgent(p, mids)}
                  onInterrupt={handleInterruptAgent}
                  onOpenDiff={(tid) => openDiffForTurn(tid, '内嵌 Agent')}
                  onRefreshQuota={(pid) => refreshQuota(pid, true)}
                  onOpenProviderSettings={() => {
                    setSettingsInitialTab('providers')
                    setSettingsOpen(true)
                  }}
                  onSummarySaved={(content) => setPaperSummary(content)}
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
