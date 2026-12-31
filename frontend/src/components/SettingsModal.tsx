import { AgyQuotaDetails } from './AgyQuota'
import packageInfo from '../../package.json'
import { useEffect, useState } from 'react'
import {
  Bell,
  Check,
  CheckCircle2,
  Copy,
  Cpu,
  FolderOpen,
  Globe,
  Keyboard,
  Languages,
  Loader2,
  LogIn,
  Palette,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Shield,
  Sliders,
  Terminal,
  Trash2,
  Volume2,
  Wrench,
  X,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import {
  MASK_SENTINEL,
  type GlobalSettings,
  type ProviderInfo,
  type ProviderQuota,
  type QuickMarkTag,
  type RuntimeMcpConfig,
  type SlashCommandTemplate,
  type ToolchainStatus,
  type UpdateCheckResponse,
} from '../types'
import { dispatchTaskNotification, playNotificationSound } from '../utils/notifications'
import { formatKeyEventToShortcut } from '../utils/shortcuts'
import { formatResetCountdown } from '../utils/tokens'
import { SelectMenu } from './ui/SelectMenu'

export type SettingsTab =
  | 'general'
  | 'appearance'
  | 'providers'
  | 'translation'
  | 'latex'
  | 'commands'
  | 'notifications'
  | 'shortcuts'

interface SettingsModalProps {
  onCacheCleared: () => Promise<void>
  open: boolean
  initialTab?: SettingsTab
  settings: GlobalSettings | null
  providers: ProviderInfo[]
  quotas: Record<string, ProviderQuota>
  lang?: UiLanguage
  updateInfo?: UpdateCheckResponse | null
  checkingUpdates?: boolean
  onCheckUpdates?: () => Promise<UpdateCheckResponse | null>
  onOpenUpdateModal?: () => void
  onClose: () => void
  onSaveSettings: (patch: Record<string, any>) => Promise<GlobalSettings>
  onRefreshProviders: () => Promise<void>
  onRefreshQuota: (providerId: string) => Promise<void>
  onToast: (msg: string) => void
}

const DEFAULT_SHORTCUTS: Record<string, string> = {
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

const SHORTCUT_META: { key: string; label: string; desc: string }[] = [
  { key: 'open_settings', label: '打开设置中心', desc: '全局任意位置唤出或关闭设置弹窗' },
  { key: 'command_palette', label: '全局命令面板', desc: '快速搜索章节、切工程、切主 .tex 或执行命令' },
  { key: 'toggle_sidebar', label: '切换左侧导航栏', desc: '展开或折叠章节大纲、历史会话与文件插图抽屉' },
  { key: 'compile', label: '编译当前 LaTeX 工程', desc: '触发 latexmk 编译并刷新 PDF 与 SyncTeX' },
  { key: 'add_mark', label: '添加批注 Mark', desc: '对当前选区快速呼出批注输入浮窗' },
  { key: 'send_agent', label: '发送 / 合并执行批注', desc: '提交当前输入框与已勾选 Marks 队列' },
  { key: 'accept_diff', label: '接受 Diff 并写回源码', desc: 'Diff 审阅视图中整轮原子写回' },
  { key: 'reject_diff', label: '放弃当前 Diff', desc: '丢弃 Staging 副本并退回批注状态' },
  { key: 'toggle_mcp', label: '切换外部 MCP 双屏模式', desc: '折叠/展开右侧对话框配合 T3 Code 联动' },
]

const DEFAULT_SLASH_COMMANDS: SlashCommandTemplate[] = [
  {
    id: 'check',
    command: '/check',
    label: '论文全面核查',
    description: '零 Token 静态扫描 + Agent 只读一致性核查，输出问题卡片可一键转为 Mark',
    prompt: '/check ',
    mode: 'ask',
  },
  {
    id: 'fix',
    command: '/fix',
    label: '修复编译与排版',
    description: '专修当前编译报错、未定义引用/断链或 Overfull \\hbox 排版出界',
    prompt:
      '请根据最新编译诊断与静态检查结果，专修当前 LaTeX 编译报错、未定义 \\cite/\\ref 断链或 Overfull \\hbox 排版出界问题，不改变原技术口径与公式含义。',
    mode: 'edit',
  },
  {
    id: 'concise',
    command: '/concise',
    label: '精简压行',
    description: '不改变技术口径、实验数据与术语的前提下消除冗余词句压行',
    prompt:
      '请在严格保留全部技术口径、数学公式、实验数值、\\label 与专业术语的前提下，消除冗余表达与重复修饰以压缩篇幅、控制页数。',
    mode: 'edit',
  },
]

function ToggleRow({
  label,
  description,
  checked,
  onChange,
}: {
  label: string
  description?: string
  checked: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className="flex items-start justify-between gap-4 py-3 border-b border-[var(--pw-border)]/70 last:border-b-0">
      <div className="min-w-0">
        <div className="text-sm font-medium text-[var(--pw-text-primary)]">{label}</div>
        {description && (
          <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5 leading-5">{description}</div>
        )}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={`relative inline-flex h-5 w-9 shrink-0 rounded-full border transition-colors ${
          checked
            ? 'bg-[var(--pw-accent)] border-transparent'
            : 'bg-[var(--pw-bg-subtle)] border-[var(--pw-border-strong)]'
        }`}
      >
        <span
          className={`inline-block h-4 w-4 rounded-full shadow-xs transform transition-transform mt-[1px] ${
            checked
              ? 'translate-x-[17px] bg-[var(--pw-accent-fg)]'
              : 'translate-x-[1px] bg-[var(--pw-text-muted)]'
          }`}
        />
      </button>
    </div>
  )
}

function QuotaProgressBar({ label, percent, resetsAt }: { label: string; percent: number; resetsAt?: number | null }) {
  const clamped = Math.max(0, Math.min(100, percent))
  const barColor =
    clamped >= 95 ? 'bg-rose-500' : clamped >= 80 ? 'bg-amber-500' : 'bg-emerald-500'
  const countdown = formatResetCountdown(resetsAt)
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-[12.5px]">
        <span className="text-[var(--pw-text-secondary)] font-medium">{label}</span>
        <span className="font-mono text-[var(--pw-text-primary)]">
          {clamped.toFixed(0)}%{countdown ? ` · ${countdown}后重置` : ''}
        </span>
      </div>
      <div className="h-1.5 w-full rounded-full bg-[var(--pw-bg-subtle)] overflow-hidden">
        <div className={`h-full rounded-full transition-all ${barColor}`} style={{ width: `${clamped}%` }} />
      </div>
    </div>
  )
}

export function SettingsModal({
  onCacheCleared,
  open,
  initialTab = 'general',
  settings,
  providers,
  quotas,
  lang = 'zh',
  updateInfo = null,
  checkingUpdates = false,
  onCheckUpdates,
  onOpenUpdateModal,
  onClose,
  onSaveSettings,
  onRefreshProviders,
  onRefreshQuota,
  onToast,
}: SettingsModalProps) {
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const [draft, setDraft] = useState<GlobalSettings | null>(settings)
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)

  // Local input state for unmasked new API keys (kept separate so masked sentinel is never overwritten accidentally)
  const [transKeyInput, setTransKeyInput] = useState('')
  const [transKeyCleared, setTransKeyCleared] = useState(false)
  const [customKeyInput, setCustomKeyInput] = useState('')
  const [customKeyCleared, setCustomKeyCleared] = useState(false)

  const [toolchain, setToolchain] = useState<ToolchainStatus | null>(null)
  const [probingToolchain, setProbingToolchain] = useState(false)
  const [mcpConfig, setMcpConfig] = useState<RuntimeMcpConfig | null>(null)
  const [loadingMcpConfig, setLoadingMcpConfig] = useState(false)
  const [copiedMcpJson, setCopiedMcpJson] = useState(false)
  const [refreshingProviders, setRefreshingProviders] = useState(false)
  const agySignedIn = providers.some(p => p.id === 'agy' && p.authenticated)
  useEffect(() => {
    if (open && tab === 'providers' && agySignedIn && !quotas.agy) {
      void onRefreshQuota('agy').catch(() => {})
    }
  }, [open, tab, agySignedIn, quotas.agy, onRefreshQuota])
  const [testingTrans, setTestingTrans] = useState(false)
  const [transTestResult, setTransTestResult] = useState<string>('')
  const [clearingCache, setClearingCache] = useState(false)
  const [recordingShortcutKey, setRecordingShortcutKey] = useState<string | null>(null)

  useEffect(() => {
    if (open) {
      setTab(initialTab)
    }
  }, [open, initialTab])

  useEffect(() => {
    if (open && settings) {
      const cloned: GlobalSettings = JSON.parse(JSON.stringify(settings))
      if (!cloned.updates) {
        cloned.updates = {
          auto_check_on_startup: true,
          skipped_version: '',
          github_repo: 'Gaviniar/PaperWorkbench',
        }
      }
      setDraft(cloned)
      setDirty(false)
      setTransKeyInput('')
      setTransKeyCleared(false)
      setCustomKeyInput('')
      setCustomKeyCleared(false)
      setTransTestResult('')
    }
  }, [open, settings])

  const loadToolchain = async () => {
    setProbingToolchain(true)
    try {
      const tc = await api.getToolchain()
      setToolchain(tc)
    } catch {
      // ignore
    } finally {
      setProbingToolchain(false)
    }
  }

  useEffect(() => {
    if (open && tab === 'latex' && !toolchain) {
      loadToolchain()
    }
  }, [open, tab, toolchain])

  const loadMcpConfig = async () => {
    setLoadingMcpConfig(true)
    try {
      const cfg = await api.getRuntimeMcpConfig()
      setMcpConfig(cfg)
    } catch {
      // ignore transient failure
    } finally {
      setLoadingMcpConfig(false)
    }
  }

  useEffect(() => {
    if (open && tab === 'general') {
      void loadMcpConfig()
    }
  }, [open, tab])

  // Keyboard listener for Esc close or interactive shortcut recording
  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (recordingShortcutKey) {
        e.preventDefault()
        e.stopPropagation()
        if (e.key === 'Escape') {
          setRecordingShortcutKey(null)
          return
        }
        const chord = formatKeyEventToShortcut(e)
        if (chord) {
          setDraft((prev) =>
            prev
              ? {
                  ...prev,
                  shortcuts: { ...prev.shortcuts, [recordingShortcutKey]: chord },
                }
              : prev,
          )
          setDirty(true)
          setRecordingShortcutKey(null)
        }
        return
      }
      if (e.key === 'Escape') {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [open, recordingShortcutKey, onClose])

  if (!open || !draft) return null

  const updateSection = <K extends keyof GlobalSettings>(
    section: K,
    patch: Partial<GlobalSettings[K]>,
  ) => {
    setDraft((prev) => {
      if (!prev) return prev
      return {
        ...prev,
        [section]: {
          ...(prev[section] as Record<string, any>),
          ...(patch as Record<string, any>),
        },
      }
    })
    setDirty(true)
  }

  const handleSave = async () => {
    if (!draft) return
    setSaving(true)
    try {
      const payload: Record<string, any> = JSON.parse(JSON.stringify(draft))
      if (transKeyInput.trim()) {
        payload.translation.api_key = transKeyInput.trim()
      } else if (transKeyCleared) {
        payload.translation.api_key = ''
        payload.translation.clear_api_key = true
      } else {
        payload.translation.api_key = draft.translation.has_stored_api_key ? MASK_SENTINEL : ''
      }

      if (customKeyInput.trim()) {
        payload.providers.custom_api_key = customKeyInput.trim()
      } else if (customKeyCleared) {
        payload.providers.custom_api_key = ''
        payload.providers.clear_custom_api_key = true
      } else {
        payload.providers.custom_api_key = draft.providers.has_stored_api_key ? MASK_SENTINEL : ''
      }

      const saved = await onSaveSettings(payload)
      setDraft(JSON.parse(JSON.stringify(saved)))
      setTransKeyInput('')
      setTransKeyCleared(false)
      setCustomKeyInput('')
      setCustomKeyCleared(false)
      setDirty(false)
      onToast('全局设置已保存并立即生效')
      if (tab === 'latex') {
        loadToolchain()
      }
      return true
    } catch (err) {
      onToast(`保存设置失败: ${err}`)
    } finally {
      setSaving(false)
    }
  }

  const pickFile = async (title: string, onPicked: (path: string) => void) => {
    if (window.paperDesktop?.openFileDialog) {
      const p = await window.paperDesktop.openFileDialog(title)
      if (p) onPicked(p)
    }
  }

  const pickFolder = async (onPicked: (path: string) => void) => {
    if (window.paperDesktop?.openFolderDialog) {
      const p = await window.paperDesktop.openFolderDialog()
      if (p) onPicked(p)
    }
  }

  const handleTriggerLogin = async (providerId: string) => {
    try {
      const res = await api.triggerProviderLogin(providerId)
      onToast(res.message || (res.ok ? '已拉起浏览器登录' : '拉起登录失败'))
    } catch (err) {
      onToast(`登录触发失败: ${err}`)
    }
  }

  const handleRefreshAllProviders = async () => {
    setRefreshingProviders(true)
    try {
      await onRefreshProviders()
      await Promise.all(providers.filter(p => p.supports_quota).map(p => onRefreshQuota(p.id)))
      onToast('模型与配额查询完成')
    } catch {
      onToast('部分查询失败，请稍后重试')
    } finally {
      setRefreshingProviders(false)
    }
  }

  const handleTestTranslation = async () => {
    if (dirty && !(await handleSave())) return
    setTestingTrans(true)
    setTransTestResult('')
    try {
      const res = await api.testTranslation()
      if (res.ok) {
        setTransTestResult(`连接成功 · ${res.model} · ${res.latency_ms}ms`)
      } else {
        setTransTestResult(`连接失败：${res.error || '未知错误'}`)
      }
    } catch (err) {
      setTransTestResult(`连接异常：${err}`)
    } finally {
      setTestingTrans(false)
    }
  }

  const handleClearTransCache = async () => {
    if (!window.confirm('清空后需要重新翻译。已开启自动翻译时可能发生新的 API 费用。确定清空吗？')) return
    setClearingCache(true)
    try {
      const res = await api.clearTranslationCache()
      await onCacheCleared()
      onToast(`已清空当前论文的 ${res.deleted_entries} 条翻译缓存`)
    } catch (err) {
      onToast(`清空缓存失败: ${err}`)
    } finally {
      setClearingCache(false)
    }
  }

  const navItems: { id: SettingsTab; label: string; icon: any }[] = [
    { id: 'general', label: t(lang, 'tabGeneral'), icon: Sliders },
    { id: 'appearance', label: t(lang, 'tabAppearance'), icon: Palette },
    { id: 'providers', label: t(lang, 'tabProviders'), icon: Cpu },
    { id: 'translation', label: t(lang, 'tabTranslation'), icon: Languages },
    { id: 'latex', label: t(lang, 'tabLatex'), icon: Wrench },
    { id: 'commands', label: t(lang, 'tabCommands'), icon: Terminal },
    { id: 'notifications', label: t(lang, 'tabNotifications'), icon: Bell },
    { id: 'shortcuts', label: t(lang, 'tabShortcuts'), icon: Keyboard },
  ]

  const addQuickTag = () => {
    const next: QuickMarkTag = {
      id: `tag_${Date.now()}`,
      label: '新标签',
      text: '输入点击后自动填充的批注指令',
    }
    updateSection('commands', {
      quick_mark_tags: [...draft.commands.quick_mark_tags, next],
    })
  }

  const updateQuickTag = (id: string, patch: Partial<QuickMarkTag>) => {
    updateSection('commands', {
      quick_mark_tags: draft.commands.quick_mark_tags.map((t) =>
        t.id === id ? { ...t, ...patch } : t,
      ),
    })
  }

  const deleteQuickTag = (id: string) => {
    updateSection('commands', {
      quick_mark_tags: draft.commands.quick_mark_tags.filter((t) => t.id !== id),
    })
  }

  const addSlashCommand = () => {
    const next: SlashCommandTemplate = {
      id: `cmd_${Date.now()}`,
      command: '/custom',
      label: '自定义指令',
      description: '一句话说明用途',
      prompt: '请按以下要求修订选中 LaTeX 段落：',
      mode: 'edit',
    }
    updateSection('commands', {
      slash_commands: [...draft.commands.slash_commands, next],
    })
  }

  const updateSlashCommand = (id: string, patch: Partial<SlashCommandTemplate>) => {
    updateSection('commands', {
      slash_commands: draft.commands.slash_commands.map((c) =>
        c.id === id ? { ...c, ...patch } : c,
      ),
    })
  }

  const deleteSlashCommand = (id: string) => {
    updateSection('commands', {
      slash_commands: draft.commands.slash_commands.filter((c) => c.id !== id),
    })
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        className="w-[940px] max-w-[95vw] h-[680px] max-h-[88vh] rounded-2xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] shadow-2xl flex flex-col overflow-hidden text-sm text-[var(--pw-text-primary)]"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Top Modal Header */}
        <div className="h-12 shrink-0 px-5 border-b border-[var(--pw-border)] flex items-center justify-between bg-[var(--pw-bg-surface)]">
          <div className="flex items-center gap-2.5">
            <span className="font-semibold text-[15px] tracking-tight">{t(lang, 'settingsTitle')}</span>
            <span className="text-xs font-mono text-[var(--pw-text-muted)] px-2 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]">
              ~/.paper-workbench/settings.json
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
            title="关闭 (Esc)"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* 2-Column Body */}
        <div className="flex-1 min-h-0 flex">
          {/* Left Navigation Rail */}
          <nav className="w-[228px] shrink-0 border-r border-[var(--pw-border)] bg-[var(--pw-bg-subtle)]/50 p-2.5 space-y-1 overflow-y-auto">
            {navItems.map((item) => {
              const Icon = item.icon
              const active = tab === item.id
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setTab(item.id)}
                  className={`w-full flex items-center gap-2.5 px-3 py-2.5 rounded-lg text-left text-sm transition-colors ${
                    active
                      ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] font-medium shadow-2xs border border-[var(--pw-border)]'
                      : 'text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)] hover:text-[var(--pw-text-primary)] border border-transparent'
                  }`}
                >
                  <Icon className="w-4 h-4 shrink-0 text-[var(--pw-text-muted)]" />
                  <span className="truncate">{item.label}</span>
                </button>
              )
            })}
          </nav>

          {/* Right Scrollable Settings Content */}
          <div className="flex-1 min-w-0 overflow-y-auto p-5 space-y-5">
            {tab === 'general' && (
              <div className="space-y-4">
                <div>
                  <h3 className="text-sm font-semibold">{t(lang, 'settingsGeneralTitle')}</h3>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                    {t(lang, 'settingsGeneralDesc')}
                  </p>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-1 divide-y divide-[var(--pw-border)]/70">
                  <div className="flex items-center justify-between py-3">
                    <div>
                      <div className="font-medium flex items-center gap-1.5">
                        <Globe className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                        <span>界面语言 (UI Language)</span>
                      </div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        切换工具栏与核心面板的界面文案语言
                      </div>
                    </div>
                    <SelectMenu
                      value={draft.general.ui_language}
                      options={[
                        { value: 'zh', label: '简体中文' },
                        { value: 'en', label: 'English' },
                      ]}
                      onChange={(v) => updateSection('general', { ui_language: v as 'zh' | 'en' })}
                    />
                  </div>

                  <div className="flex items-center justify-between py-3">
                    <div>
                      <div className="font-medium">Agent 默认回复语言</div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        控制内嵌 Agent 解释修改与回答提问时使用的语言（不影响英文论文正文）
                      </div>
                    </div>
                    <SelectMenu
                      value={draft.general.agent_reply_language}
                      options={[
                        { value: 'zh', label: '简体中文' },
                        { value: 'en', label: 'English' },
                        { value: 'auto', label: '跟随用户输入' },
                      ]}
                      onChange={(v) =>
                        updateSection('general', { agent_reply_language: v as 'zh' | 'en' | 'auto' })
                      }
                    />
                  </div>

                  <div className="flex items-center justify-between py-3">
                    <div>
                      <div className="font-medium">同步翻译目标语言</div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        中间译文栏的默认目标译语（内容寻址缓存键与译语无关，切换后可清空缓存重译）
                      </div>
                    </div>
                    <SelectMenu
                      value={draft.general.translation_target_language}
                      options={[
                        { value: 'zh', label: '简体中文' },
                        { value: 'en', label: 'English' },
                        { value: 'ja', label: '日本語' },
                      ]}
                      onChange={(v) =>
                        updateSection('general', {
                          translation_target_language: v as 'zh' | 'en' | 'ja',
                        })
                      }
                    />
                  </div>

                  <ToggleRow
                    label="启动时自动恢复上次打开的论文工程"
                    description="重启桌面客户端后直接载入上次活跃的工作区目录"
                    checked={draft.general.restore_last_project}
                    onChange={(v) => updateSection('general', { restore_last_project: v })}
                  />

                  <ToggleRow
                    label="Accept Diff 后自动触发增量翻译"
                    description="接受 Agent 修改写回源码并重编译后，仅对内容哈希发生变化的段落自动补译"
                    checked={draft.general.auto_translate_on_accept}
                    onChange={(v) => updateSection('general', { auto_translate_on_accept: v })}
                  />
                </div>

                {/* App Version & GitHub Release Auto-Update */}
                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-3 space-y-2.5">
                  <div className="flex items-center justify-between gap-3 flex-wrap">
                    <div>
                      <div className="font-medium flex items-center gap-2">
                        <span>版本与自动更新</span>
                        <span className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] font-mono text-xs text-[var(--pw-text-secondary)]">
                          v{updateInfo?.current_version || packageInfo.version}
                        </span>
                      </div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        更新源：github.com/{draft.updates?.github_repo || 'Gaviniar/PaperWorkbench'}
                      </div>
                    </div>

                    <div className="flex items-center gap-2">
                      {updateInfo?.has_update && onOpenUpdateModal && (
                        <button
                          type="button"
                          onClick={onOpenUpdateModal}
                          className="h-8 px-3 rounded-full bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-medium"
                        >
                          查看新版 v{updateInfo.latest_version}
                        </button>
                      )}
                      {onCheckUpdates && (
                        <button
                          type="button"
                          disabled={checkingUpdates}
                          onClick={() => onCheckUpdates()}
                          className="inline-flex items-center gap-1.5 h-8 px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-xs font-medium text-[var(--pw-text-primary)] disabled:opacity-50"
                        >
                          {checkingUpdates ? (
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          ) : (
                            <RefreshCw className="w-3.5 h-3.5" />
                          )}
                          <span>立即检查更新</span>
                        </button>
                      )}
                    </div>
                  </div>

                  {updateInfo && (
                    <div className="text-xs text-[var(--pw-text-secondary)]">
                      {!updateInfo.ok
                        ? `检查失败：${updateInfo.error || '无法连接 GitHub'}`
                        : updateInfo.has_update
                          ? `检测到新版本 v${updateInfo.latest_version}（当前 v${updateInfo.current_version}）`
                          : updateInfo.message || `当前已是最新版本 v${updateInfo.current_version}`}
                    </div>
                  )}

                  <div className="pt-1 border-t border-[var(--pw-border)]/70">
                    <ToggleRow
                      label="启动软件时自动检查 GitHub Release 新版本"
                      description="开启后每次打开软件自动读取最新 Release 版本，如有更新则弹窗询问是否升级"
                      checked={draft.updates?.auto_check_on_startup ?? true}
                      onChange={(v) =>
                        updateSection('updates', {
                          auto_check_on_startup: v,
                          skipped_version: draft.updates?.skipped_version ?? '',
                          github_repo: draft.updates?.github_repo || 'Gaviniar/PaperWorkbench',
                        })
                      }
                    />
                  </div>
                </div>

                {/* External MCP Server Integration (T3 Code / IDE zero-dependency config) */}
                <div
                  data-testid="settings-mcp-config-card"
                  className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-3 space-y-2.5"
                >
                  <div className="flex items-center justify-between gap-3 flex-wrap">
                    <div>
                      <div className="font-medium flex items-center gap-2 flex-wrap">
                        <Plug className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                        <span>外部 MCP 接入（T3 Code / 外部 IDE 联动）</span>
                        {mcpConfig && (
                          <span className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] font-mono text-[11px] text-[var(--pw-text-secondary)]">
                            {mcpConfig.packaged ? '打包版零依赖 (.exe --mcp)' : '源码开发版 (.venv)'}
                          </span>
                        )}
                      </div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        端口通过 <span className="font-mono">runtime.json</span> 自动发现，无需在外部配置中写死动态端口
                      </div>
                    </div>

                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => void loadMcpConfig()}
                        disabled={loadingMcpConfig}
                        className="inline-flex items-center gap-1 h-8 px-2.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-xs text-[var(--pw-text-secondary)]"
                        title="刷新当前运行后端地址"
                      >
                        <RefreshCw className={`w-3.5 h-3.5 ${loadingMcpConfig ? 'animate-spin' : ''}`} />
                        <span>刷新</span>
                      </button>
                      <button
                        type="button"
                        disabled={!mcpConfig?.mcp_config_json}
                        onClick={async () => {
                          if (!mcpConfig?.mcp_config_json) return
                          try {
                            await navigator.clipboard.writeText(mcpConfig.mcp_config_json)
                            setCopiedMcpJson(true)
                            onToast('已复制 MCP 配置 JSON 到剪贴板')
                            window.setTimeout(() => setCopiedMcpJson(false), 1800)
                          } catch {
                            onToast('复制失败，请手动选中下方 JSON 复制')
                          }
                        }}
                        className="inline-flex items-center gap-1.5 h-8 px-3 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 text-xs font-medium disabled:opacity-45"
                      >
                        {copiedMcpJson ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                        <span>{copiedMcpJson ? '已复制 JSON' : '一键复制 MCP 配置'}</span>
                      </button>
                    </div>
                  </div>

                  {mcpConfig ? (
                    <div className="space-y-2">
                      <div className="flex items-center justify-between gap-2 text-xs text-[var(--pw-text-secondary)] flex-wrap">
                        <span>
                          当前运行后端：
                          <span className="ml-1 font-mono text-[var(--pw-text-primary)]">
                            {mcpConfig.backend_url}
                          </span>
                        </span>
                        <span className="font-mono text-[11px] text-[var(--pw-text-muted)] truncate max-w-[340px]" title={mcpConfig.runtime_json_path}>
                          {mcpConfig.runtime_json_path}
                        </span>
                      </div>
                      <pre className="p-3 rounded-lg bg-[var(--pw-bg-app)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-secondary)] overflow-x-auto leading-5">
                        {mcpConfig.mcp_config_json}
                      </pre>
                    </div>
                  ) : (
                    <div className="text-xs text-[var(--pw-text-muted)] py-2">
                      {loadingMcpConfig ? '正在获取当前运行后端配置...' : '未能读取当前后端 MCP 配置，点击刷新重试。'}
                    </div>
                  )}
                </div>
              </div>
            )}

            {tab === 'appearance' && (
              <div className="space-y-4">
                <div>
                  <h3 className="text-sm font-semibold">{t(lang, 'settingsAppearanceTitle')}</h3>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                    {t(lang, 'settingsAppearanceDesc')}
                  </p>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-1 divide-y divide-[var(--pw-border)]/70">
                  <div className="flex items-center justify-between py-3">
                    <div>
                      <div className="font-medium">颜色主题</div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        基于 Zinc 极简灰阶体系，同步适配 Electron 原生窗口标题栏
                      </div>
                    </div>
                    <div className="inline-flex bg-[var(--pw-bg-subtle)] p-0.5 rounded-full border border-[var(--pw-border)]">
                      {(['light', 'dark', 'system'] as const).map((mode) => (
                        <button
                          key={mode}
                          type="button"
                          onClick={() => updateSection('appearance', { theme: mode })}
                          className={`px-3 py-1 rounded-full text-[12.5px] font-medium transition-colors ${
                            draft.appearance.theme === mode
                              ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                              : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                          }`}
                        >
                          {mode === 'light' ? '浅色' : mode === 'dark' ? '深色' : '跟随系统'}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="flex items-center justify-between py-3">
                    <div>
                      <div className="font-medium">中文译文排版字体</div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        无衬线适合屏幕速读，学术衬线（宋体/思源宋体）贴近期刊纸面质感
                      </div>
                    </div>
                    <div className="inline-flex bg-[var(--pw-bg-subtle)] p-0.5 rounded-full border border-[var(--pw-border)]">
                      {(['sans', 'serif'] as const).map((font) => (
                        <button
                          key={font}
                          type="button"
                          onClick={() => updateSection('appearance', { translation_font: font })}
                          className={`px-3 py-1 rounded-full text-[12.5px] font-medium transition-colors ${
                            draft.appearance.translation_font === font
                              ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                              : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                          }`}
                        >
                          {font === 'sans' ? '无衬线 Sans' : '学术衬线 Serif'}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="py-3 space-y-2">
                    <div className="flex items-center justify-between">
                      <div>
                        <span className="font-medium">全局界面缩放 (UI Zoom)</span>
                        <span className="ml-2 text-xs text-[var(--pw-text-muted)]">
                          Ctrl+= 放大 · Ctrl+- 缩小 · Ctrl+0 复位
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs text-[var(--pw-text-secondary)]">
                          {draft.appearance.ui_zoom ?? 100}%
                        </span>
                        {(draft.appearance.ui_zoom ?? 100) !== 100 && (
                          <button
                            type="button"
                            onClick={() => updateSection('appearance', { ui_zoom: 100 })}
                            className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] text-xs text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]"
                          >
                            复位
                          </button>
                        )}
                      </div>
                    </div>
                    <input
                      type="range"
                      min={90}
                      max={130}
                      step={5}
                      value={draft.appearance.ui_zoom ?? 100}
                      onChange={(e) =>
                        updateSection('appearance', { ui_zoom: Number(e.target.value) })
                      }
                      className="w-full accent-[var(--pw-accent)]"
                    />
                  </div>

                  <div className="py-3 space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="font-medium">译文阅读字号</span>
                      <span className="font-mono text-[13px] text-[var(--pw-text-secondary)]">
                        {draft.appearance.translation_font_size} px
                      </span>
                    </div>
                    <input
                      type="range"
                      min={14}
                      max={22}
                      step={1}
                      value={draft.appearance.translation_font_size}
                      onChange={(e) =>
                        updateSection('appearance', { translation_font_size: Number(e.target.value) })
                      }
                      className="w-full accent-[var(--pw-accent)]"
                    />
                  </div>

                  <div className="py-3 space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="font-medium">译文行高</span>
                      <span className="font-mono text-[12.5px] text-[var(--pw-text-secondary)]">
                        {draft.appearance.translation_line_height.toFixed(2)}
                      </span>
                    </div>
                    <input
                      type="range"
                      min={1.5}
                      max={2.2}
                      step={0.05}
                      value={draft.appearance.translation_line_height}
                      onChange={(e) =>
                        updateSection('appearance', { translation_line_height: Number(e.target.value) })
                      }
                      className="w-full accent-[var(--pw-accent)]"
                    />
                  </div>

                  <div className="py-3 space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="font-medium">源码 / Diff 编辑器字号</span>
                      <span className="font-mono text-[12.5px] text-[var(--pw-text-secondary)]">
                        {draft.appearance.diff_font_size} px
                      </span>
                    </div>
                    <input
                      type="range"
                      min={11}
                      max={16}
                      step={1}
                      value={draft.appearance.diff_font_size}
                      onChange={(e) =>
                        updateSection('appearance', { diff_font_size: Number(e.target.value) })
                      }
                      className="w-full accent-[var(--pw-accent)]"
                    />
                  </div>

                  <div className="flex items-center justify-between py-3 gap-4">
                    <div>
                      <div className="font-medium">PDF 阅读底色模式（参考 Zotero 7）</div>
                      <div className="text-xs text-[var(--pw-text-muted)] mt-0.5">
                        默认跟随深色主题自动切换 Zotero 柔和深炭灰 (#1a1b1e)，查看彩图时可在 PDF 栏一键切回原色白纸
                      </div>
                    </div>
                    <div className="inline-flex bg-[var(--pw-bg-subtle)] p-0.5 rounded-full border border-[var(--pw-border)] shrink-0">
                      {(
                        [
                          { id: 'auto', label: '跟随深色' },
                          { id: 'sepia', label: '暖棕护眼' },
                          { id: 'original', label: '原色白纸' },
                        ] as const
                      ).map((mode) => (
                        <button
                          key={mode.id}
                          type="button"
                          onClick={() =>
                            updateSection('appearance', {
                              pdf_color_mode: mode.id,
                              pdf_dark_filter: mode.id !== 'original',
                            })
                          }
                          className={`px-2.5 py-1 rounded-full text-xs font-medium transition-colors ${
                            (draft.appearance.pdf_color_mode ?? 'auto') === mode.id
                              ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                              : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                          }`}
                        >
                          {mode.label}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {tab === 'providers' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-2">
                  <div>
                    <h3 className="text-sm font-semibold">{t(lang, 'settingsProvidersTitle')}</h3>
                    <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                      {t(lang, 'settingsProvidersDesc')}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={handleRefreshAllProviders}
                    disabled={refreshingProviders}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] font-medium shrink-0"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${refreshingProviders ? 'animate-spin' : ''}`} />
                    <span>{t(lang, 'refreshModelsQuota')}</span>
                  </button>
                </div>

                {/* Codex Card */}
                {(() => {
                  const p = providers.find((x) => x.id === 'codex')
                  const q = quotas['codex']
                  return (
                    <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-3">
                      <div className="flex items-start justify-between gap-2">
                        <div className="space-y-0.5">
                          <div className="flex items-center gap-2">
                            <span
                              className={`w-2 h-2 rounded-full ${
                                p?.authenticated
                                  ? 'bg-emerald-500'
                                  : p?.available
                                    ? 'bg-amber-500'
                                    : 'bg-rose-500'
                              }`}
                            />
                            <span className="font-semibold text-xs">Codex (ChatGPT Subscription)</span>
                            {q?.plan_type && (
                              <span className="px-1.5 py-0.2 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] font-mono text-xs uppercase text-[var(--pw-text-secondary)]">
                                {q.plan_type}
                              </span>
                            )}
                          </div>
                          <div className="text-[12.5px] text-[var(--pw-text-muted)]">
                            {p?.status_message || '点击右上角刷新探测状态'}
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => handleTriggerLogin('codex')}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] font-medium shrink-0"
                        >
                          <LogIn className="w-3.5 h-3.5" />
                          <span>浏览器登录</span>
                        </button>
                      </div>

                      <div className="flex items-center gap-2">
                        <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                          codex 命令路径
                        </label>
                        <input
                          type="text"
                          value={draft.providers.codex_bin}
                          onChange={(e) => updateSection('providers', { codex_bin: e.target.value })}
                          placeholder="codex"
                          className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                        />
                        {window.paperDesktop?.openFileDialog && (
                          <button
                            type="button"
                            onClick={() =>
                              pickFile('选择 codex 可执行文件', (path) =>
                                updateSection('providers', { codex_bin: path }),
                              )
                            }
                            className="p-1.5 rounded-lg border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]"
                            title="选择文件"
                          >
                            <FolderOpen className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                          </button>
                        )}
                      </div>

                      {p && p.models.length > 0 && (
                        <div className="flex items-center gap-1.5 flex-wrap pt-1">
                          <span className="text-xs text-[var(--pw-text-muted)]">已探测模型：</span>
                          {p.models.slice(0, 6).map((m) => (
                            <span
                              key={m.id}
                              className="px-2 py-0.5 rounded-full bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-secondary)]"
                            >
                              {m.label}
                              {m.is_default ? ' ★' : ''}
                            </span>
                          ))}
                        </div>
                      )}

                      {q && (q.primary || q.secondary) && (
                        <div className="pt-2 border-t border-[var(--pw-border)]/70 grid grid-cols-2 gap-4">
                          {q.primary && (
                            <QuotaProgressBar
                              label={`主窗口 (${q.primary.label})`}
                              percent={q.primary.used_percent}
                              resetsAt={q.primary.resets_at}
                            />
                          )}
                          {q.secondary && (
                            <QuotaProgressBar
                              label={`周期窗口 (${q.secondary.label})`}
                              percent={q.secondary.used_percent}
                              resetsAt={q.secondary.resets_at}
                            />
                          )}
                        </div>
                      )}
                    </div>
                  )
                })()}

                {/* Antigravity Card */}
                {(() => {
                  const p = providers.find((x) => x.id === 'agy')
                  const q = quotas['agy']
                  return (
                    <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-3">
                      <div className="flex items-start justify-between gap-2">
                        <div className="space-y-0.5 min-w-0">
                          <div className="flex items-center gap-2">
                            <span
                              className={`w-2 h-2 rounded-full shrink-0 ${
                                p?.authenticated
                                  ? 'bg-emerald-500'
                                  : p?.available
                                    ? 'bg-amber-500'
                                    : 'bg-rose-500'
                              }`}
                            />
                            <span className="font-semibold text-xs">Antigravity (agy acp)</span>
                          </div>
                          <div className="text-[12.5px] text-[var(--pw-text-muted)] break-all">
                            {p?.status_message || '使用独立数据目录，不访问 T3 Code 私有目录'}
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => handleTriggerLogin('agy')}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] font-medium shrink-0"
                        >
                          <LogIn className="w-3.5 h-3.5" />
                          <span>浏览器登录</span>
                        </button>
                      </div>

                      <div className="grid grid-cols-1 gap-2">
                        <div className="flex items-center gap-2">
                          <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                            agy 命令路径
                          </label>
                          <input
                            type="text"
                            value={draft.providers.agy_bin}
                            onChange={(e) => updateSection('providers', { agy_bin: e.target.value })}
                            placeholder="agy"
                            className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                          />
                          {window.paperDesktop?.openFileDialog && (
                            <button
                              type="button"
                              onClick={() =>
                                pickFile('选择 agy 可执行文件', (path) =>
                                  updateSection('providers', { agy_bin: path }),
                                )
                              }
                              className="p-1.5 rounded-lg border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]"
                            >
                              <FolderOpen className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                            </button>
                          )}
                        </div>

                        <div className="flex items-center gap-2">
                          <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                            {t(lang, 'agyCustomDirLabel')}
                          </label>
                          <input
                            type="text"
                            value={draft.providers.agy_app_data_dir}
                            onChange={(e) =>
                              updateSection('providers', { agy_app_data_dir: e.target.value })
                            }
                            placeholder={t(lang, 'agyCustomDirPlaceholder')}
                            className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                          />
                          {window.paperDesktop?.openFolderDialog && (
                            <button
                              type="button"
                              onClick={() =>
                                pickFolder((path) =>
                                  updateSection('providers', { agy_app_data_dir: path }),
                                )
                              }
                              className="p-1.5 rounded-lg border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]"
                            >
                              <FolderOpen className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                            </button>
                          )}
                        </div>
                      </div>

                      {q ? (
                        <div className="pt-2 border-t border-[var(--pw-border)]/70 text-[12.5px] text-[var(--pw-text-muted)]">
                          <AgyQuotaDetails quota={q} />
                        </div>
                      ) : agySignedIn && <div className="text-xs text-[var(--pw-text-muted)]">正在读取配额…</div>}
                    </div>
                  )
                })()}

                {/* Custom OpenAI-Compatible API Card */}
                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-2.5">
                  <div className="flex items-center justify-between">
                    <div className="font-semibold text-xs">自定义 API (OpenAI-Compatible 改稿兜底)</div>
                    {quotas['openai-compat']?.summary && (
                      <span className="font-mono text-xs text-[var(--pw-text-muted)]">
                        {quotas['openai-compat'].summary}
                      </span>
                    )}
                  </div>
                  <div className="grid grid-cols-1 gap-2">
                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        Base URL
                      </label>
                      <input
                        type="text"
                        value={draft.providers.custom_api_base_url}
                        onChange={(e) =>
                          updateSection('providers', { custom_api_base_url: e.target.value })
                        }
                        placeholder="https://api.deepseek.com"
                        className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                      />
                    </div>

                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        API Key
                      </label>
                      <input
                        type="password"
                        value={customKeyInput}
                        onChange={(e) => {
                          setCustomKeyInput(e.target.value)
                          setCustomKeyCleared(false)
                          setDirty(true)
                        }}
                        placeholder={
                          draft.providers.has_stored_api_key && !customKeyCleared
                            ? `已保存 (${draft.providers.custom_api_key_masked})，留空则保持不变`
                            : draft.providers.has_env_api_key
                              ? '未单独填写，当前将回退翻译密钥 / DEEPSEEK_API_KEY'
                              : '输入 sk-... 密钥'
                        }
                        className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                      />
                      {draft.providers.has_stored_api_key && !customKeyCleared && (
                        <button
                          type="button"
                          onClick={() => {
                            setCustomKeyInput('')
                            setCustomKeyCleared(true)
                            setDirty(true)
                          }}
                          className="px-2 py-1.5 rounded-lg border border-[var(--pw-border)] text-xs text-[var(--pw-text-muted)] hover:text-rose-500"
                        >
                          清除
                        </button>
                      )}
                    </div>

                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        默认模型 ID
                      </label>
                      <input
                        type="text"
                        value={draft.providers.custom_api_model}
                        onChange={(e) =>
                          updateSection('providers', { custom_api_model: e.target.value })
                        }
                        placeholder="deepseek-chat"
                        className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                      />
                    </div>
                  </div>
                </div>
              </div>
            )}

            {tab === 'translation' && (
              <div className="space-y-4">
                <div>
                  <h3 className="text-sm font-semibold">{t(lang, 'settingsTranslationTitle')}</h3>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                    {t(lang, 'settingsTranslationDesc')}
                  </p>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="font-medium">翻译后端</span>
                    <SelectMenu
                      value={draft.translation.provider === 'deepl'
                        ? draft.translation.base_url.includes('api-free.') ? 'deepl-free' : 'deepl-pro'
                        : draft.translation.provider}
                      options={[
                        { value: 'deepseek', label: 'DeepSeek API', description: '高性价比学术翻译（推荐）' },
                        { value: 'deepl-free', label: 'DeepL API Free', description: '官方免费版 API · 需要独立密钥' },
                        { value: 'deepl-pro', label: 'DeepL API Pro', description: '官方付费版 API · 按字符计费' },
                        { value: 'ollama', label: 'Ollama 本地模型', description: '离线零数据出境（无需 API Key）' },
                        { value: 'custom', label: '自定义 OpenAI-Compatible', description: '任意兼容 /v1/chat/completions 端点' },
                      ]}
                      onChange={(v) => {
                        const selected = draft.translation.provider === 'deepl'
                          ? draft.translation.base_url.includes('api-free.') ? 'deepl-free' : 'deepl-pro'
                          : draft.translation.provider
                        if (v === selected) return
                        setTransKeyInput('')
                        setTransKeyCleared(false)
                        if (v === 'deepl-free' || v === 'deepl-pro') {
                          updateSection('translation', {
                            provider: 'deepl', model: 'DeepL', api_key_env: 'DEEPL_AUTH_KEY',
                            base_url: v === 'deepl-free' ? 'https://api-free.deepl.com' : 'https://api.deepl.com',
                            has_stored_api_key: false, has_env_api_key: false,
                          })
                          return
                        }
                        const prov = v as 'deepseek' | 'ollama' | 'custom'
                        if (prov === 'deepseek') {
                          updateSection('translation', {
                            provider: prov,
                            base_url: 'https://api.deepseek.com',
                            has_stored_api_key: false, has_env_api_key: false,
                            model: 'deepseek-chat', api_key_env: 'DEEPSEEK_API_KEY',
                          })
                        } else if (prov === 'ollama') {
                          updateSection('translation', {
                            provider: prov,
                            base_url: 'http://127.0.0.1:11434',
                            model: 'qwen2.5:14b', api_key_env: '',
                          })
                        } else {
                          updateSection('translation', { provider: prov, api_key_env: '', base_url: '',
                            model: '', has_stored_api_key: false, has_env_api_key: false })
                        }
                      }}
                    />
                  </div>

                  <div className="grid grid-cols-1 gap-2.5 pt-1">
                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        Base URL
                      </label>
                      <input
                        type="text"
                        readOnly={draft.translation.provider === 'deepl'}
                        value={draft.translation.base_url}
                        onChange={(e) => updateSection('translation', { base_url: e.target.value })}
                        className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                      />
                    </div>

                    {draft.translation.provider !== 'ollama' && (
                      <p className="text-xs text-[var(--pw-text-muted)]">
                        切换服务需要重新配置密钥。
                        {draft.translation.provider === 'deepl' && ' DeepL 自动识别源语言，保护公式、引用与手动术语。连接测试会翻译一句示例。'}
                      </p>
                    )}
                    {draft.translation.provider !== 'ollama' && (
                      <div className="flex items-center gap-2">
                        <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                          API Key
                        </label>
                        <input
                          type="password"
                          value={transKeyInput}
                          onChange={(e) => {
                            setTransKeyInput(e.target.value)
                            setTransKeyCleared(false)
                            setDirty(true)
                          }}
                          placeholder={
                            draft.translation.has_stored_api_key && !transKeyCleared
                              ? `本次已配置 (${draft.translation.api_key_masked})，留空保持不变`
                              : draft.translation.has_env_api_key
                                ? `已检测到环境变量 ${draft.translation.api_key_env}（可在此覆盖）`
                                : `请输入 API Key 或设置环境变量 ${draft.translation.api_key_env}`
                          }
                          className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                        />
                        {draft.translation.has_stored_api_key && !transKeyCleared && (
                          <button
                            type="button"
                            onClick={() => {
                              setTransKeyInput('')
                              setTransKeyCleared(true)
                              setDirty(true)
                            }}
                            className="px-2 py-1.5 rounded-lg border border-[var(--pw-border)] text-xs text-[var(--pw-text-muted)] hover:text-rose-500"
                          >
                            清除
                          </button>
                        )}
                      </div>
                    )}

                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        翻译模型名
                      </label>
                      <input
                        type="text"
                        readOnly={draft.translation.provider === 'deepl'}
                        value={draft.translation.model}
                        onChange={(e) => updateSection('translation', { model: e.target.value })}
                        className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                      />
                    </div>

                    <div className="flex items-center gap-2">
                      <label className="w-28 text-[12.5px] text-[var(--pw-text-secondary)] shrink-0">
                        并发请求数 ({draft.translation.concurrency})
                      </label>
                      <input
                        type="range"
                        min={1}
                        max={8}
                        step={1}
                        value={draft.translation.concurrency}
                        onChange={(e) =>
                          updateSection('translation', { concurrency: Number(e.target.value) })
                        }
                        className="flex-1 accent-[var(--pw-accent)]"
                      />
                    </div>
                  </div>

                  <div className="pt-2 border-t border-[var(--pw-border)]/70">
                    <ToggleRow
                      label="自动云端翻译总开关"
                      description="关闭后，可视区懒翻译与 Accept 后自动补译将暂停，避免在未授权论文上自动上传文本（仍可手动点击单段翻译）"
                      checked={draft.translation.auto_cloud_translation}
                      onChange={(v) => updateSection('translation', { auto_cloud_translation: v })}
                    />
                    <ToggleRow
                      label="可视区滚动自动懒翻译"
                      description="开启后，滚入中间译文栏可视区的未缓存段落自动排队增量翻译"
                      checked={draft.translation.auto_viewport_lazy_translate}
                      onChange={(v) =>
                        updateSection('translation', { auto_viewport_lazy_translate: v })
                      }
                    />
                  </div>

                  <div className="flex items-center justify-between gap-2 pt-2 border-t border-[var(--pw-border)]/70">
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={handleTestTranslation}
                        disabled={testingTrans}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] font-medium"
                      >
                        {testingTrans ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <CheckCircle2 className="w-3.5 h-3.5 text-emerald-500" />
                        )}
                        <span>测试连通性</span>
                      </button>

                      <button
                        type="button"
                        onClick={handleClearTransCache}
                        disabled={clearingCache}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] text-[var(--pw-text-secondary)] hover:text-rose-500"
                      >
                        {clearingCache ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Trash2 className="w-3.5 h-3.5" />
                        )}
                        <span>清空当前论文翻译缓存</span>
                      </button>
                    </div>
                    {transTestResult && (
                      <span className="text-[12.5px] font-mono text-[var(--pw-text-secondary)] truncate max-w-[260px]">
                        {transTestResult}
                      </span>
                    )}
                  </div>
                </div>
              </div>
            )}

            {tab === 'latex' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="text-sm font-semibold">{t(lang, 'settingsLatexTitle')}</h3>
                    <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                      {t(lang, 'settingsLatexDesc')}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={loadToolchain}
                    disabled={probingToolchain}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[12.5px]"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${probingToolchain ? 'animate-spin' : ''}`} />
                    <span>{t(lang, 'reprobeToolchain')}</span>
                  </button>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-4">
                  {(['latexmk', 'synctex'] as const).map((tool) => {
                    const st = toolchain?.[tool]
                    const field = tool === 'latexmk' ? 'latexmk_bin' : 'synctex_bin'
                    return (
                      <div
                        key={tool}
                        className="space-y-2 pb-3 border-b border-[var(--pw-border)]/70 last:border-b-0 last:pb-0"
                      >
                        <div className="flex items-center justify-between">
                          <div className="flex items-center gap-2">
                            <span
                              className={`w-2 h-2 rounded-full ${
                                st?.available ? 'bg-emerald-500' : 'bg-rose-500'
                              }`}
                            />
                            <span className="font-semibold font-mono">{tool}</span>
                            <span className="text-[12.5px] text-[var(--pw-text-muted)]">
                              {st ? (st.available ? '已就绪' : '未检测到') : '探测中...'}
                            </span>
                          </div>
                          {st?.version && (
                            <span className="text-xs font-mono text-[var(--pw-text-muted)] truncate max-w-[300px]">
                              {st.version}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-2">
                          <input
                            type="text"
                            value={draft.latex[field]}
                            onChange={(e) => updateSection('latex', { [field]: e.target.value })}
                            placeholder={tool}
                            className="flex-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                          />
                          {window.paperDesktop?.openFileDialog && (
                            <button
                              type="button"
                              onClick={() =>
                                pickFile(`选择 ${tool} 可执行文件`, (path) =>
                                  updateSection('latex', { [field]: path }),
                                )
                              }
                              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px]"
                            >
                              <FolderOpen className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                              <span>浏览</span>
                            </button>
                          )}
                        </div>

                        {st?.resolved && (
                          <div className="text-xs font-mono text-[var(--pw-text-muted)] truncate">
                            解析路径：{st.resolved}
                          </div>
                        )}
                      </div>
                    )
                  })}

                  <div className="pt-2 border-t border-[var(--pw-border)]/70">
                    <ToggleRow
                      label="编译成功后自动同步 PDF 到工程根目录"
                      description="将 .paper-workbench/build/<主文件名>.pdf 原子复制一份到论文根目录，方便直接查阅或提交（默认开启）"
                      checked={draft.latex.sync_pdf_to_root ?? true}
                      onChange={(v) => updateSection('latex', { sync_pdf_to_root: v })}
                    />
                  </div>
                </div>
              </div>
            )}

            {tab === 'commands' && (
              <div className="space-y-5">
                <div>
                  <h3 className="text-sm font-semibold">{t(lang, 'settingsCommandsTitle')}</h3>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                    {t(lang, 'settingsCommandsDesc')}
                  </p>
                </div>

                {/* Global Rules */}
                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-2">
                  <div className="flex items-center gap-1.5 font-medium">
                    <Shield className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                    <span>全局客观规则 (Global Rules)</span>
                  </div>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] leading-5">
                    系统已默认强制内置三条事实红线（禁造假 .bib 引用、禁擅改实测数据、禁破坏已有 \label）。此处可追加跨项目通用的客观要求；具体期刊或论文文风建议放在各项目的 PAPER_SUMMARY.md 中。
                  </p>
                  <textarea
                    value={draft.commands.global_rules}
                    onChange={(e) => updateSection('commands', { global_rules: e.target.value })}
                    rows={4}
                    placeholder="例如：公式变量统一使用直立下标表示常量；所有对比增益需明确基线口径..."
                    className="w-full rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] p-2.5 text-xs focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)] leading-5"
                  />
                </div>

                {/* Quick Mark Tags */}
                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-2.5">
                  <div className="flex items-center justify-between">
                    <span className="font-medium">划词浮窗快捷批注标签</span>
                    <button
                      type="button"
                      onClick={addQuickTag}
                      className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px]"
                    >
                      <Plus className="w-3.5 h-3.5" />
                      <span>新增标签</span>
                    </button>
                  </div>
                  <div className="space-y-2">
                    {draft.commands.quick_mark_tags.map((tag) => (
                      <div key={tag.id} className="flex items-center gap-2">
                        <input
                          type="text"
                          value={tag.label}
                          onChange={(e) => updateQuickTag(tag.id, { label: e.target.value })}
                          className="w-24 px-2 py-1 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] text-[12.5px] font-medium"
                          placeholder="标签名"
                        />
                        <input
                          type="text"
                          value={tag.text}
                          onChange={(e) => updateQuickTag(tag.id, { text: e.target.value })}
                          className="flex-1 px-2.5 py-1 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] text-[12.5px]"
                          placeholder="点击后追加的批注指令"
                        />
                        <button
                          type="button"
                          onClick={() => deleteQuickTag(tag.id)}
                          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-rose-500"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                </div>

                {/* Slash Commands */}
                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium">斜杠指令模板（默认 3 个核心客观指令，支持自由新增）</span>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() =>
                          updateSection('commands', {
                            slash_commands: JSON.parse(JSON.stringify(DEFAULT_SLASH_COMMANDS)),
                          })
                        }
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] text-[var(--pw-text-secondary)]"
                      >
                        <RotateCcw className="w-3.5 h-3.5" />
                        <span>恢复默认</span>
                      </button>
                      <button
                        type="button"
                        onClick={addSlashCommand}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px]"
                      >
                        <Plus className="w-3.5 h-3.5" />
                        <span>新增指令</span>
                      </button>
                    </div>
                  </div>

                  <div className="space-y-2.5">
                    {draft.commands.slash_commands.map((cmd) => (
                      <div
                        key={cmd.id}
                        className="rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)]/60 p-3 space-y-2"
                      >
                        <div className="flex items-center gap-2">
                          <input
                            type="text"
                            value={cmd.command}
                            onChange={(e) => {
                              const raw = e.target.value.trim()
                              updateSlashCommand(cmd.id, {
                                command: raw.startsWith('/') ? raw : `/${raw}`,
                              })
                            }}
                            className="w-28 px-2 py-1 rounded border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] font-mono text-[12.5px] font-medium"
                            placeholder="/polish"
                          />
                          <input
                            type="text"
                            value={cmd.label}
                            onChange={(e) => updateSlashCommand(cmd.id, { label: e.target.value })}
                            className="w-28 px-2 py-1 rounded border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[12.5px]"
                            placeholder="名称"
                          />
                          <input
                            type="text"
                            value={cmd.description}
                            onChange={(e) =>
                              updateSlashCommand(cmd.id, { description: e.target.value })
                            }
                            className="flex-1 px-2 py-1 rounded border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[12.5px]"
                            placeholder="简短描述"
                          />
                          <SelectMenu
                            value={cmd.mode}
                            options={[
                              { value: 'edit', label: '改稿' },
                              { value: 'ask', label: '提问' },
                            ]}
                            onChange={(v) =>
                              updateSlashCommand(cmd.id, { mode: v as 'edit' | 'ask' })
                            }
                          />
                          <button
                            type="button"
                            onClick={() => deleteSlashCommand(cmd.id)}
                            className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-rose-500"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                        <textarea
                          value={cmd.prompt}
                          onChange={(e) => updateSlashCommand(cmd.id, { prompt: e.target.value })}
                          rows={2}
                          className="w-full rounded border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-2.5 py-1.5 text-[12.5px] leading-5 focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                          placeholder="选中指令后自动填入的 Prompt 模板"
                        />
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            )}

            {tab === 'notifications' && (
              <div className="space-y-4">
                <div>
                  <h3 className="text-sm font-semibold">{t(lang, 'settingsNotificationsTitle')}</h3>
                  <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                    {t(lang, 'settingsNotificationsDesc')}
                  </p>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-1 divide-y divide-[var(--pw-border)]/70">
                  <div className="py-3 flex items-center justify-between gap-4">
                    <div>
                      <div className="font-medium">系统弹窗触发时机</div>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        窗口在后台未聚焦时同步触发任务栏高亮（点击切回后自动清除）
                      </div>
                    </div>
                    <SelectMenu
                      value={draft.notifications.trigger_mode}
                      options={[
                        { value: 'unfocused', label: '仅后台 / 未聚焦时通知（默认）' },
                        { value: 'always', label: '始终通知' },
                        { value: 'off', label: '关闭系统弹窗' },
                      ]}
                      maxLabelWidth="max-w-[180px]"
                      onChange={(v) =>
                        updateSection('notifications', {
                          trigger_mode: v as 'unfocused' | 'always' | 'off',
                        })
                      }
                    />
                  </div>

                  <ToggleRow
                    label="智能审批等待授权提醒"
                    description="前台和后台都提醒，同一请求只提醒一次。通知不含命令和论文内容，关闭系统弹窗后仅保留应用内提示。"
                    checked={draft.notifications.notify_permission !== false}
                    onChange={(v) => updateSection('notifications', { notify_permission: v })}
                  />

                  <ToggleRow
                    label="内嵌 Agent 改稿 / 审校完成提醒"
                    description="当内嵌 Codex / Antigravity / 自定义 API 完成改稿或 /check 核查时触发通知"
                    checked={draft.notifications.notify_agent_done}
                    onChange={(v) => updateSection('notifications', { notify_agent_done: v })}
                  />

                  <ToggleRow
                    label="外部 MCP (T3 Code) 提交新 Diff 待审阅提醒"
                    description="外部 T3 Code 通过 paper_propose_edit 推送新提案时通知，点击直达 Diff 面板"
                    checked={draft.notifications.notify_mcp_diff}
                    onChange={(v) => updateSection('notifications', { notify_mcp_diff: v })}
                  />

                  <ToggleRow
                    label="任务失败或编译报错提醒"
                    description="Agent 执行失败或 LaTeX 编译报错时使用低频区分提示音与通知提醒"
                    checked={draft.notifications.notify_errors}
                    onChange={(v) => updateSection('notifications', { notify_errors: v })}
                  />

                  <ToggleRow
                    label="启用完成提示音（Web Audio 合成）"
                    description="零外部音频依赖，本地实时合成轻柔提示音，成功与报错自动区分音调"
                    checked={draft.notifications.sound_enabled}
                    onChange={(v) => updateSection('notifications', { sound_enabled: v })}
                  />

                  {draft.notifications.sound_enabled && (
                    <>
                      <div className="py-3 flex items-center justify-between gap-4">
                        <div className="font-medium flex items-center gap-1.5">
                          <Volume2 className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                          <span>提示音音色</span>
                        </div>
                        <div className="flex items-center gap-2">
                          <SelectMenu
                            value={draft.notifications.sound_tone}
                            options={[
                              { value: 'chime', label: '柔和双音 (Chime)' },
                              { value: 'soft', label: '轻柔暖音 (Soft)' },
                              { value: 'bell', label: '清脆提示音 (Bell)' },
                            ]}
                            onChange={(v) => {
                              const tone = v as 'chime' | 'soft' | 'bell'
                              updateSection('notifications', { sound_tone: tone })
                              playNotificationSound('success', tone, draft.notifications.sound_volume)
                            }}
                          />
                        </div>
                      </div>

                      <div className="py-3 space-y-2">
                        <div className="flex items-center justify-between">
                          <span className="font-medium">提示音量</span>
                          <span className="font-mono text-[12.5px] text-[var(--pw-text-secondary)]">
                            {Math.round(draft.notifications.sound_volume * 100)}%
                          </span>
                        </div>
                        <input
                          type="range"
                          min={0.1}
                          max={1.0}
                          step={0.05}
                          value={draft.notifications.sound_volume}
                          onChange={(e) =>
                            updateSection('notifications', { sound_volume: Number(e.target.value) })
                          }
                          className="w-full accent-[var(--pw-accent)]"
                        />
                      </div>
                    </>
                  )}

                  <div className="py-3 flex items-center justify-between gap-2 flex-wrap">
                    <span className="text-[12.5px] text-[var(--pw-text-muted)]">
                      测试系统弹窗权限与提示音效果
                    </span>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() =>
                          playNotificationSound(
                            'error',
                            draft.notifications.sound_tone,
                            draft.notifications.sound_volume,
                          )
                        }
                        className="px-2.5 py-1.5 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] text-[var(--pw-text-secondary)]"
                      >
                        试听报错音
                      </button>
                      <button
                        type="button"
                        onClick={async () => {
                          const res = await dispatchTaskNotification({
                            settings: draft.notifications,
                            event: 'test',
                            title: 'Paper Workbench · 测试通知',
                            body: '任务完成通知与提示音工作正常（点击此气泡可置顶窗口）。',
                            action: 'agent',
                          })
                          if (!res.toasted && res.reason === 'permission_denied') {
                            onToast('浏览器拒绝了通知权限，请在浏览器地址栏允许通知')
                          } else {
                            onToast('已发送测试通知并播放提示音')
                          }
                        }}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 text-[12.5px] font-medium"
                      >
                        <Bell className="w-3.5 h-3.5" />
                        <span>发送测试通知与试听提示音</span>
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            )}

            {tab === 'shortcuts' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="text-sm font-semibold">{t(lang, 'settingsShortcutsTitle')}</h3>
                    <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                      {t(lang, 'settingsShortcutsDesc')}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      setDraft((prev) =>
                        prev ? { ...prev, shortcuts: { ...DEFAULT_SHORTCUTS } } : prev,
                      )
                      setDirty(true)
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[12.5px]"
                  >
                    <RotateCcw className="w-3.5 h-3.5" />
                    <span>{t(lang, 'restoreDefaults')}</span>
                  </button>
                </div>

                <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] divide-y divide-[var(--pw-border)]/70">
                  {SHORTCUT_META.map((item) => {
                    const isRec = recordingShortcutKey === item.key
                    const val = draft.shortcuts[item.key] || DEFAULT_SHORTCUTS[item.key]
                    return (
                      <div
                        key={item.key}
                        className="px-4 py-3 flex items-center justify-between gap-4"
                      >
                        <div>
                          <div className="font-medium text-xs">{item.label}</div>
                          <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                            {item.desc}
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => setRecordingShortcutKey(isRec ? null : item.key)}
                          className={`min-w-[140px] h-[34px] px-3 rounded-lg border font-mono text-[13px] text-center transition-colors ${
                            isRec
                              ? 'border-amber-500 bg-amber-500/10 text-amber-600 dark:text-amber-400 animate-pulse'
                              : 'border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:border-[var(--pw-border-strong)] text-[var(--pw-text-primary)]'
                          }`}
                        >
                          {isRec ? '请按下组合键...' : val}
                        </button>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Sticky Footer Save Bar */}
        <div className="h-14 shrink-0 px-5 border-t border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-between">
          <span className="text-[12.5px] text-[var(--pw-text-muted)]">
            {dirty ? t(lang, 'settingsDirtyHint') : t(lang, 'settingsSyncedHint')}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="h-[36px] px-4 rounded-full border border-[var(--pw-border)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)] text-sm"
            >
              {t(lang, 'close')}
            </button>
            <button
              type="button"
              onClick={handleSave}
              disabled={!dirty || saving}
              className="inline-flex items-center gap-1.5 h-[36px] px-4 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-40 font-medium text-sm transition-opacity"
            >
              {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Check className="w-4 h-4" />}
              <span>{t(lang, 'settingsSaveBtn')}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
