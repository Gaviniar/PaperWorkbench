import { memo, useEffect, useMemo, useRef, useState } from 'react'
import { useChatScroll } from '../utils/useChatScroll'
import { useChatDraft } from '../utils/chatDraft'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  ArrowDown,
  ArrowUp,
  AtSign,
  Bookmark,
  BookmarkPlus,
  BookOpen,
  Brain,
  Check,
  CheckCircle2,
  ChevronRight,
  Copy,
  FileCode2,
  FileText,
  Gauge,
  GitCompare,
  ImagePlus,
  ListPlus,
  ListTree,
  Loader2,
  Pencil,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Settings,
  Shield,
  ShieldAlert,
  Square,
  Terminal,
  Trash2,
  Wrench,
  X,
  Zap,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import type {
  BibEntry,
  ChatAttachment,
  ChatMessageItem,
  CheckFinding,
  DocumentBlockView,
  MarkItem,
  PendingPermissionRequest,
  PermissionDecision,
  PermissionMode,
  PrecisionLevel,
  ProviderInfo,
  ProviderQuota,
  ProviderUsageSnapshot,
  QueuedAgentMessage,
  SelectionContext,
  SlashCommandTemplate,
  ToolActivityItem,
  ToolActivityKind,
} from '../types'
import { estimateTokens, formatCompactTokens, formatResetCountdown } from '../utils/tokens'
import { AgyQuotaDetails, agyQuotaPill } from './AgyQuota'
import { MarksQueue } from './MarksQueue'
import { SelectMenu } from './ui/SelectMenu'

interface AgentPaneProps {
  draftKey?: string
  providers: ProviderInfo[]
  selectedProvider: string
  selectedModel: string
  effort: string
  mode: 'edit' | 'ask'
  permissionMode?: PermissionMode
  pendingPermissions?: PendingPermissionRequest[]
  running: boolean
  messages: ChatMessageItem[]
  queuedMessages?: QueuedAgentMessage[]
  contextChip: SelectionContext | null
  marks: MarkItem[]
  activeMarkId: number | null
  quota?: ProviderQuota
  providerUsage?: ProviderUsageSnapshot | null
  slashCommands: SlashCommandTemplate[]
  globalRules: string
  paperSummary: string
  sourceFiles?: string[]
  blocks?: DocumentBlockView[]
  bibEntries?: BibEntry[]
  lang: UiLanguage
  sendSignal?: number
  onChangeProvider: (id: string) => void
  onChangeModel: (model: string) => void
  onChangeEffort: (effort: string) => void
  onChangeMode: (mode: 'edit' | 'ask') => void
  onChangePermissionMode?: (mode: PermissionMode) => void
  onReplyPermission?: (
    requestId: string,
    decision: PermissionDecision,
    turnId?: string,
  ) => Promise<void>
  onClearContext: () => void
  onNewSession: () => void
  onSend: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => boolean
  onSteer?: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => Promise<boolean>
  onEnqueue?: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => void
  onEditQueued?: (id: string, prompt: string) => void
  onRemoveQueued?: (id: string) => void
  onSteerQueued?: (id: string) => Promise<void>
  onEditAndResend?: (messageId: string, newPrompt: string) => Promise<void>
  onRetryMessage?: (assistantMessageId: string) => Promise<void>
  onUploadAttachment?: (dataUrl: string, filename: string) => Promise<ChatAttachment>
  onToast?: (msg: string) => void
  onInterrupt: () => void
  onOpenDiff: (turnId: string) => void
  onRefreshQuota: (providerId: string) => Promise<void>
  onOpenProviderSettings: () => void
  onSummarySaved: (content: string) => void
  onConvertFindingToMark?: (finding: CheckFinding) => Promise<void>
  onJumpToLocation?: (file: string, line: number) => void
  onToggleMark: (markId: number, selected: boolean) => Promise<void>
  onToggleAllMarks: (selected: boolean) => Promise<void>
  onEditMarkInstruction: (markId: number, instruction: string) => Promise<void>
  onDeleteMark: (markId: number) => Promise<void>
  onJumpToMark: (mark: MarkItem) => void
}

const DEFAULT_EFFORTS = [
  { value: 'low', label: '轻量 (Low)', description: '快速润色与简单修正' },
  { value: 'medium', label: '均衡 (Medium)', description: '常规段落改写与结构调整' },
  { value: 'high', label: '深度 (High)', description: '公式推导与复杂论证重构' },
]

const PRECISION_LABEL: Record<PrecisionLevel, { text: string; dot: string }> = {
  exact: { text: '精确', dot: 'bg-emerald-500' },
  block: { text: '整块', dot: 'bg-amber-500' },
  ambiguous: { text: '待确认', dot: 'bg-rose-500' },
}

const EMPTY_STRING_ARRAY: string[] = []
const EMPTY_BLOCKS_ARRAY: DocumentBlockView[] = []
const EMPTY_BIB_ARRAY: BibEntry[] = []
const EMPTY_QUEUED_ARRAY: QueuedAgentMessage[] = []
const EMPTY_PERMISSIONS_ARRAY: PendingPermissionRequest[] = []
const PERMISSION_MODE_OPTIONS = [
  {
    value: 'workspace-auto',
    label: '智能审批',
    description: '工作区与技能文档自动放行，越界操作弹窗询问（真实源码写保护始终开启）',
    dotClass: 'bg-emerald-500',
  },
  {
    value: 'strict-auto',
    label: '严格沙盒',
    description: '无弹窗静默运行，越界或外部命令直接拒绝拦截',
    dotClass: 'bg-amber-500',
  },
]
const DESKTOP_PERMISSION_OPTIONS = [...PERMISSION_MODE_OPTIONS, {
  value: 'full-access', label: 'Full access', dotClass: 'bg-amber-500',
  description: '解除命令、联网与目录审批限制（Codex 启用 danger-full-access），默认仍在副本改稿；重启后保留',
}]
const MAX_COMPOSER_ATTACHMENTS = 4
const MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
const ALLOWED_IMAGE_MIME = new Set(['image/png', 'image/jpeg', 'image/webp'])

function formatToolDuration(ms?: number): string {
  if (ms === undefined || ms === null || !Number.isFinite(ms)) return ''
  if (ms < 1000) return `${Math.max(0, Math.round(ms))}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function isTerminalToolStatus(status?: string): boolean {
  if (!status) return false
  const low = status.toLowerCase()
  return low !== 'in_progress' && low !== 'running' && low !== 'pending' && low !== 'started'
}

function isErrorToolStatus(status?: string): boolean {
  if (!status) return false
  const low = status.toLowerCase()
  return low === 'error' || low === 'failed' || low === 'cancelled'
}

function ToolKindIcon({ kind }: { kind?: ToolActivityKind }) {
  switch (kind) {
    case 'read':
      return <FileText className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    case 'edit':
      return <Pencil className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    case 'search':
      return <Search className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    case 'compile':
      return <Wrench className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    case 'check':
      return <CheckCircle2 className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    case 'permission':
      return <Shield className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
    default:
      return <Terminal className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
  }
}

function ThinkingBlock({
  thoughts,
  startedAt,
  durationMs,
  isThinkingActive,
}: {
  thoughts: string
  startedAt?: number
  durationMs?: number
  isThinkingActive: boolean
}) {
  const [expanded, setExpanded] = useState(false)
  const [elapsedMs, setElapsedMs] = useState<number>(() =>
    durationMs !== undefined ? durationMs : startedAt ? Math.max(100, Date.now() - startedAt) : 0,
  )
  const wasActiveRef = useRef(isThinkingActive)

  useEffect(() => {
    if (!isThinkingActive) {
      if (durationMs !== undefined) {
        setElapsedMs(durationMs)
      } else if (startedAt) {
        setElapsedMs((prev) => Math.max(prev, Date.now() - startedAt))
      }
      if (wasActiveRef.current) {
        setExpanded(false)
      }
      wasActiveRef.current = false
      return
    }
    wasActiveRef.current = true
    const anchor = startedAt || Date.now()
    setElapsedMs(Math.max(100, Date.now() - anchor))
    const timer = window.setInterval(() => {
      setElapsedMs(Math.max(100, Date.now() - anchor))
    }, 100)
    return () => window.clearInterval(timer)
  }, [isThinkingActive, startedAt, durationMs])

  const displaySec = (Math.max(100, durationMs ?? elapsedMs) / 1000).toFixed(1)

  return (
    <div
      data-testid="thinking-block"
      className="rounded-lg border border-[var(--pw-border)]/70 bg-[var(--pw-bg-subtle)]/40 text-[12.5px] text-[var(--pw-text-muted)]"
    >
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 hover:text-[var(--pw-text-primary)] transition-colors text-left"
      >
        <span className="inline-flex items-center gap-1.5 min-w-0">
          <ChevronRight
            className={`w-3.5 h-3.5 shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`}
          />
          {isThinkingActive ? (
            <Loader2 className="w-3.5 h-3.5 shrink-0 animate-spin text-amber-500" />
          ) : (
            <Brain className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)]" />
          )}
          <span className="font-medium text-[var(--pw-text-secondary)]">
            {isThinkingActive ? `思考中 · ${displaySec}s` : `已思考 ${displaySec}s`}
          </span>
        </span>
        <span className="text-[11px] font-mono text-[var(--pw-text-muted)] shrink-0">
          {thoughts.length} 字
        </span>
      </button>
      {expanded && (
        <div className="px-3 pb-2.5 pt-1 border-t border-[var(--pw-border)]/60 whitespace-pre-wrap max-h-48 overflow-auto text-[12.5px] leading-relaxed text-[var(--pw-text-secondary)]">
          {thoughts}
        </div>
      )}
    </div>
  )
}

function isRedundantToolDetail(tl: ToolActivityItem): boolean {
  const detail = (tl.detail || '').trim()
  if (!detail) return true
  if (tl.status === 'declined' || isErrorToolStatus(tl.status)) return false
  const normDetail = detail.replace(/\\/g, '/').replace(/\?$/, '').trim().toLowerCase()
  const normName = (tl.name || '').replace(/\?$/, '').trim().toLowerCase()
  if (normDetail === normName) return true
  if (tl.file) {
    const rel = tl.file.replace(/\\/g, '/').trim().toLowerCase()
    const base = rel.split('/').pop() || rel
    if (
      normDetail === rel ||
      normDetail === base ||
      normDetail === `${normName} ${rel}` ||
      normDetail === `${normName}: ${rel}` ||
      normDetail === `${normName} ${base}` ||
      normDetail === `${normName}: ${base}` ||
      normDetail.endsWith(`/${rel}`) ||
      normDetail.endsWith(`/${base}`)
    ) {
      return true
    }
  }
  return false
}

function dedupeToolItems(tools: ToolActivityItem[]): ToolActivityItem[] {
  const result: ToolActivityItem[] = []
  const byCallId = new Map<string, number>()
  for (const item of tools) {
    if (item.call_id) {
      const idx = byCallId.get(item.call_id)
      if (idx !== undefined) {
        const prev = result[idx]
        result[idx] = {
          ...prev,
          ...item,
          file: item.file || prev.file,
          detail: item.detail || prev.detail,
          duration_ms: item.duration_ms ?? prev.duration_ms,
          startedAt: prev.startedAt ?? item.startedAt,
        }
        continue
      }
      byCallId.set(item.call_id, result.length)
    }
    result.push(item)
  }
  return result
}

function ToolTimeline({
  tools: rawTools,
  streaming,
  onJumpToLocation,
}: {
  tools: ToolActivityItem[]
  streaming: boolean
  onJumpToLocation?: (file: string, line: number) => void
}) {
  const tools = useMemo(() => dedupeToolItems(rawTools), [rawTools])
  const hasDeclinedOrError = tools.some(
    (tl) => tl.status === 'declined' || isErrorToolStatus(tl.status),
  )
  const hasRunning = tools.some((tl) => !isTerminalToolStatus(tl.status))
  const [collapsed, setCollapsed] = useState(false)

  const totalDurationMs = useMemo(
    () => tools.reduce((sum, tl) => sum + (tl.duration_ms || 0), 0),
    [tools],
  )

  const renderStep = (tl: ToolActivityItem, idx: number) => {
    const isDeclined = tl.status === 'declined'
    const isError = isErrorToolStatus(tl.status)
    const isRunning = !isTerminalToolStatus(tl.status)
    const durLabel = formatToolDuration(tl.duration_ms)
    const showDetail = !isRedundantToolDetail(tl)

    return (
      <div
        key={tl.call_id ? `${tl.call_id}_${idx}` : idx}
        data-testid="tool-timeline-item"
        className={`flex items-start gap-2 px-2.5 py-1.5 rounded-lg border text-[12.5px] ${
          isDeclined
            ? 'bg-amber-500/8 border-amber-500/40 text-amber-800 dark:text-amber-200'
            : isError
              ? 'bg-rose-500/8 border-rose-500/35 text-rose-700 dark:text-rose-300'
              : 'bg-[var(--pw-bg-subtle)]/65 border-[var(--pw-border)]/70 text-[var(--pw-text-secondary)]'
        }`}
        title={tl.detail || ''}
      >
        <div className="mt-0.5 shrink-0 flex items-center gap-1.5">
          {isRunning ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--pw-text-muted)]" />
          ) : isDeclined ? (
            <ShieldAlert className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
          ) : (
            <span
              className={`w-2 h-2 rounded-full shrink-0 ${
                isError ? 'bg-rose-500' : 'bg-emerald-500'
              }`}
            />
          )}
          <ToolKindIcon kind={tl.kind} />
        </div>

        <div className="min-w-0 flex-1 space-y-0.5">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="font-mono text-xs font-medium text-[var(--pw-text-primary)]">
              {tl.name}
            </span>
            {tl.file && (
              <button
                type="button"
                onClick={() => onJumpToLocation?.(tl.file!, 1)}
                className="inline-flex items-center gap-1 px-1.5 py-0.2 rounded bg-[var(--pw-bg-surface)] border border-[var(--pw-border)] font-mono text-[11.5px] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] hover:border-[var(--pw-border-strong)] transition-colors"
                title={`在中间源码视图打开 ${tl.file}`}
              >
                <FileCode2 className="w-3 h-3 shrink-0" />
                <span className="truncate max-w-[200px]">{tl.file}</span>
              </button>
            )}
            {isDeclined && (
              <span className="px-1.5 py-0.2 rounded bg-amber-500/18 border border-amber-500/40 text-[11px] font-medium text-amber-800 dark:text-amber-200">
                已拦截
              </span>
            )}
          </div>
          {showDetail && tl.detail && (
            <div
              className={`text-xs leading-4 ${
                isDeclined || isError
                  ? 'break-words'
                  : 'truncate text-[var(--pw-text-muted)]'
              }`}
            >
              {tl.detail}
            </div>
          )}
        </div>

        <div className="shrink-0 flex items-center gap-1.5 font-mono text-[11px] text-[var(--pw-text-muted)] mt-0.5">
          {durLabel && <span>{durLabel}</span>}
          {!isDeclined && tl.status && !isRunning && <span>{tl.status}</span>}
        </div>
      </div>
    )
  }

  if (tools.length <= 1) {
    return <div className="space-y-1">{tools.map(renderStep)}</div>
  }

  return (
    <div
      data-testid="tool-timeline-group"
      className="rounded-xl border border-[var(--pw-border)]/80 bg-[var(--pw-bg-surface)]/70 overflow-hidden"
    >
      <button
        type="button"
        onClick={() => setCollapsed((v) => !v)}
        className="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 text-xs text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]/60 transition-colors"
      >
        <span className="inline-flex items-center gap-1.5 font-medium">
          <ChevronRight
            className={`w-3.5 h-3.5 transition-transform ${!collapsed ? 'rotate-90' : ''}`}
          />
          {hasRunning && streaming ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--pw-text-muted)]" />
          ) : (
            <span
              className={`w-2 h-2 rounded-full ${
                hasDeclinedOrError ? 'bg-amber-500' : 'bg-emerald-500'
              }`}
            />
          )}
          <span>工具活动 · {tools.length} 步</span>
        </span>
        {totalDurationMs > 0 && (
          <span className="font-mono text-[11px] text-[var(--pw-text-muted)]">
            {formatToolDuration(totalDurationMs)}
          </span>
        )}
      </button>
      {!collapsed && <div className="px-2 pb-2 space-y-1">{tools.map(renderStep)}</div>}
    </div>
  )
}

const COMPLETED_MSG_TOKEN_CACHE_MAX = 500
const completedMsgTokenCache = new Map<string, { sig: string; tokens: number }>()

function getCachedMessageTokens(m: ChatMessageItem): number {
  const textLen = m.text?.length || 0
  const thoughtsLen = m.thoughts?.length || 0
  if (m.status !== 'streaming') {
    const sig = `${textLen}:${thoughtsLen}`
    const hit = completedMsgTokenCache.get(m.id)
    if (hit && hit.sig === sig) return hit.tokens
    const tokens = estimateTokens(m.text) + estimateTokens(m.thoughts)
    completedMsgTokenCache.set(m.id, { sig, tokens })
    if (completedMsgTokenCache.size > COMPLETED_MSG_TOKEN_CACHE_MAX) {
      const oldest = completedMsgTokenCache.keys().next().value
      if (oldest !== undefined) completedMsgTokenCache.delete(oldest)
    }
    return tokens
  }
  return estimateTokens(m.text) + estimateTokens(m.thoughts)
}

interface BaseContextBreakdown {
  systemTokens: number
  summaryTokens: number
  historyTokens: number
  selectionTokens: number
  marksTokens: number
  reportedContextUsed: number | null
  reportedTurnIn: number
  limit: number
  messageCount: number
}

const ChatMessageRow = memo(function ChatMessageRow({
  m,
  running,
  onOpenDiff,
  onJumpToLocation,
  onConvertFindingToMark,
  onEditAndResend,
  onRetryMessage,
  onPreviewImage,
}: {
  m: ChatMessageItem
  running: boolean
  onOpenDiff: (turnId: string) => void
  onJumpToLocation?: (file: string, line: number) => void
  onConvertFindingToMark?: (finding: CheckFinding) => Promise<void>
  onEditAndResend?: (messageId: string, newPrompt: string) => Promise<void>
  onRetryMessage?: (assistantMessageId: string) => Promise<void>
  onPreviewImage?: (url: string) => void
}) {
  const [convertedFindingIds, setConvertedFindingIds] = useState<Record<string, boolean>>({})
  const [copied, setCopied] = useState(false)
  const [editing, setEditing] = useState(false)
  const [editDraft, setEditDraft] = useState('')
  const [submittingEdit, setSubmittingEdit] = useState(false)

  const handleCopy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      // ignore clipboard restrictions
    }
  }

  if (m.role === 'user') {
    const submitEdit = async () => {
      const next = editDraft.trim()
      if (!next || !onEditAndResend || submittingEdit) return
      setSubmittingEdit(true)
      try {
        setEditing(false)
        await onEditAndResend(m.id, next)
      } finally {
        setSubmittingEdit(false)
      }
    }

    return (
      <div className="group flex flex-col items-end gap-1.5">
        {(m.steered || m.contextChip) && (
          <div className="flex items-center justify-end gap-1.5 max-w-full flex-wrap">
            {m.steered && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-amber-500/35 bg-amber-500/10 text-[11px] font-medium text-amber-700 dark:text-amber-300 shrink-0">
                <Zap className="w-3 h-3" />
                <span>实时引导 Steer</span>
              </span>
            )}
            {m.contextChip && (
              <div className="inline-flex items-center gap-1.5 max-w-full px-2.5 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-xs font-mono text-[var(--pw-text-muted)]">
                <span
                  className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                    PRECISION_LABEL[m.contextChip.confidence || 'exact'].dot
                  }`}
                />
                <span className="truncate">
                  {m.contextChip.file}:{m.contextChip.start_line}-{m.contextChip.end_line}
                </span>
              </div>
            )}
          </div>
        )}

        {editing ? (
          <div className="w-full max-w-[95%] rounded-2xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] p-2.5 space-y-2 shadow-sm">
            <textarea
              data-testid="edit-resend-textarea"
              value={editDraft}
              onChange={(e) => setEditDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  e.preventDefault()
                  setEditing(false)
                } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey || !e.shiftKey)) {
                  e.preventDefault()
                  void submitEdit()
                }
              }}
              rows={3}
              autoFocus
              className="w-full resize-none bg-transparent text-sm text-[var(--pw-text-primary)] focus:outline-none leading-relaxed"
            />
            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="text-[var(--pw-text-muted)]">将截断此消息之后的分支并重发</span>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setEditing(false)}
                  className="px-2.5 py-1 rounded-full border border-[var(--pw-border)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={!editDraft.trim() || submittingEdit}
                  onClick={() => void submitEdit()}
                  className="px-3 py-1 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] font-medium hover:opacity-90 disabled:opacity-40"
                >
                  确认重发
                </button>
              </div>
            </div>
          </div>
        ) : (
          <div
            className={`max-w-[90%] rounded-2xl rounded-tr-sm border px-3.5 py-2.5 text-sm text-[var(--pw-text-primary)] whitespace-pre-wrap leading-relaxed space-y-2 ${
              m.steered
                ? 'bg-amber-500/8 border-amber-500/30'
                : 'bg-[var(--pw-bg-subtle)] border-[var(--pw-border)]'
            }`}
          >
            {m.attachments && m.attachments.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {m.attachments.map((att) => (
                  <button
                    key={att.id}
                    type="button"
                    onClick={() => onPreviewImage?.(att.url)}
                    className="rounded-lg overflow-hidden border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:opacity-90 transition-opacity"
                    title={`点击查看大图：${att.name}`}
                  >
                    <img
                      src={att.url}
                      alt={att.name}
                      className="h-16 w-16 object-cover block"
                    />
                  </button>
                ))}
              </div>
            )}
            {m.text && <div>{m.text}</div>}
          </div>
        )}

        {!editing && (
          <div className="flex items-center gap-1 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition-opacity text-xs">
            {onEditAndResend && !m.steered && (
              <button
                type="button"
                disabled={running}
                onClick={() => {
                  setEditDraft(m.text)
                  setEditing(true)
                }}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] disabled:opacity-35"
                title="编辑并重发（截断此分支后重新执行）"
              >
                <Pencil className="w-3 h-3" />
                <span>编辑并重发</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => void handleCopy(m.text)}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]"
              title="复制文本"
            >
              {copied ? <Check className="w-3 h-3 text-emerald-500" /> : <Copy className="w-3 h-3" />}
              <span>{copied ? '已复制' : '复制'}</span>
            </button>
          </div>
        )}
      </div>
    )
  }

  const cleanMarkdown = m.text.replace(/```pw-check-findings[\s\S]*?```/gi, '').trim()
  const isThinkingActive = Boolean(
    m.status === 'streaming' && !m.thoughtDone && m.thoughts && m.thoughts.length > 0,
  )

  return (
    <div className="group space-y-2 pr-1">
      {m.thoughts && (
        <ThinkingBlock
          thoughts={m.thoughts}
          startedAt={m.thoughtStartedAt}
          durationMs={m.thoughtDurationMs}
          isThinkingActive={isThinkingActive}
        />
      )}

      {m.tools && m.tools.length > 0 && (
        <ToolTimeline
          tools={m.tools}
          streaming={m.status === 'streaming'}
          onJumpToLocation={onJumpToLocation}
        />
      )}

      <div className="pw-markdown text-sm text-[var(--pw-text-primary)]">
        {cleanMarkdown ? (
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{cleanMarkdown}</ReactMarkdown>
        ) : m.status === 'streaming' ? (
          <span className="text-[var(--pw-text-muted)] text-[13px]">正在执行...</span>
        ) : null}
      </div>

      {/* Structured /check Problem Cards with one-click [+ 转为 Mark] */}
      {m.checkFindings && m.checkFindings.length > 0 && (
        <div className="space-y-2 pt-1">
          <div className="text-xs font-medium text-[var(--pw-text-muted)] flex items-center justify-between">
            <span>核查问题卡片 ({m.checkFindings.length})</span>
            <span>点击「+ 转为 Mark」加入批注队列</span>
          </div>
          {m.checkFindings.map((f) => {
            const added = Boolean(convertedFindingIds[f.id])
            const dotClass =
              f.severity === 'error'
                ? 'bg-rose-500'
                : f.severity === 'warning'
                  ? 'bg-amber-500'
                  : 'bg-zinc-400'
            return (
              <div
                key={f.id}
                className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-3 space-y-1.5"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="flex items-start gap-2 min-w-0">
                    <span className={`w-2 h-2 rounded-full mt-1.5 shrink-0 ${dotClass}`} />
                    <div className="min-w-0">
                      <div className="font-medium text-[13px] text-[var(--pw-text-primary)] leading-snug">
                        {f.title}
                      </div>
                      <div className="flex items-center gap-1.5 mt-1 flex-wrap">
                        <span className="px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] text-xs text-[var(--pw-text-muted)]">
                          {f.source === 'static' ? '静态扫描 · 0 tok' : 'Agent 核查'}
                        </span>
                        {f.file && (
                          <button
                            type="button"
                            onClick={() => onJumpToLocation?.(f.file, f.start_line)}
                            className="font-mono text-xs text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] underline-offset-2 hover:underline"
                          >
                            {f.file}:{f.start_line}
                            {f.end_line > f.start_line ? `-${f.end_line}` : ''}
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                  {onConvertFindingToMark && (
                    <button
                      type="button"
                      disabled={added}
                      onClick={async () => {
                        await onConvertFindingToMark(f)
                        setConvertedFindingIds((prev) => ({ ...prev, [f.id]: true }))
                      }}
                      className={`shrink-0 inline-flex items-center gap-1 px-2.5 py-1 rounded-full border text-xs font-medium transition-colors ${
                        added
                          ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
                          : 'border-[var(--pw-border-strong)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                      }`}
                    >
                      {added ? (
                        <>
                          <Check className="w-3.5 h-3.5" />
                          <span>已转 Mark</span>
                        </>
                      ) : (
                        <>
                          <BookmarkPlus className="w-3.5 h-3.5" />
                          <span>+ 转为 Mark</span>
                        </>
                      )}
                    </button>
                  )}
                </div>
                <div className="text-[12.5px] text-[var(--pw-text-secondary)] leading-5 pl-4">
                  {f.detail}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {m.diffSummary && (
        <button
          onClick={() => onOpenDiff(m.diffSummary!.turn_id)}
          className="w-full text-left rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] p-3 transition-colors space-y-2"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-[var(--pw-text-primary)] text-[13px]">
              <GitCompare className="w-4 h-4 text-[var(--pw-text-muted)]" />
              <span>审阅变更 ({m.diffSummary.file_count} 文件)</span>
              {m.diffSummary.partial_aborted && (
                <span className="px-1.5 py-0.5 rounded bg-amber-500/12 border border-amber-500/35 text-[11px] font-normal text-amber-700 dark:text-amber-300">
                  中止保留
                </span>
              )}
            </span>
            <div className="flex items-center gap-2 font-mono text-xs">
              {(m.diffSummary.added_lines !== undefined ||
                m.diffSummary.removed_lines !== undefined) && (
                <span className="inline-flex items-center gap-1">
                  <span className="text-emerald-600 dark:text-emerald-400">
                    +{m.diffSummary.added_lines ?? 0}
                  </span>
                  <span className="text-rose-600 dark:text-rose-400">
                    -{m.diffSummary.removed_lines ?? 0}
                  </span>
                </span>
              )}
              <span
                className={`w-2 h-2 rounded-full ${
                  m.diffSummary.build_status === 'ok'
                    ? 'bg-emerald-500'
                    : m.diffSummary.build_status === 'unverified'
                      ? 'bg-amber-500'
                      : 'bg-rose-500'
                }`}
                title={
                  m.diffSummary.build_status === 'ok'
                    ? 'Staging 编译通过'
                    : m.diffSummary.build_status === 'unverified'
                      ? '未验证编译（局部保留）'
                      : 'Staging 编译报错'
                }
              />
            </div>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {(m.diffSummary.file_stats || m.diffSummary.files.map((f) => ({ file: f }))).map(
              (item: any) => (
                <span
                  key={item.file}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-secondary)]"
                >
                  <span>{item.file}</span>
                  {item.added !== undefined && (
                    <span className="text-emerald-600 dark:text-emerald-400">+{item.added}</span>
                  )}
                  {item.removed !== undefined && (
                    <span className="text-rose-600 dark:text-rose-400">-{item.removed}</span>
                  )}
                </span>
              ),
            )}
          </div>
        </button>
      )}

      {/* Assistant Message Action Bar (Retry + Copy Markdown) */}
      {m.status !== 'streaming' && (
        <div
          className={`flex items-center gap-1 pt-0.5 text-xs transition-opacity ${
            m.status === 'error'
              ? 'opacity-100'
              : 'opacity-0 group-hover:opacity-100 focus-within:opacity-100'
          }`}
        >
          {onRetryMessage && (
            <button
              type="button"
              disabled={running}
              onClick={() => void onRetryMessage(m.id)}
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md disabled:opacity-35 ${
                m.status === 'error'
                  ? 'border border-rose-500/35 bg-rose-500/10 text-rose-700 dark:text-rose-300 hover:bg-rose-500/20'
                  : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]'
              }`}
              title="移除此回复并重试本轮"
            >
              <RotateCcw className="w-3 h-3" />
              <span>重试本轮</span>
            </button>
          )}
          {cleanMarkdown && (
            <button
              type="button"
              onClick={() => void handleCopy(cleanMarkdown)}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]"
              title="复制 Markdown 回复"
            >
              {copied ? <Check className="w-3 h-3 text-emerald-500" /> : <Copy className="w-3 h-3" />}
              <span>{copied ? '已复制' : '复制回复'}</span>
            </button>
          )}
        </div>
      )}
    </div>
  )
})

function PermissionApprovalStack({
  requests,
  onReply,
}: {
  requests: PendingPermissionRequest[]
  onReply?: (requestId: string, decision: PermissionDecision, turnId?: string) => Promise<void>
}) {
  const [busyIds, setBusyIds] = useState<Record<string, boolean>>({})
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({})
  const [copiedId, setCopiedId] = useState<string | null>(null)
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (!requests.length) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [requests.length])
  if (!requests.length) return null

  const kindLabel = (kind: string) => {
    const low = (kind || '').toLowerCase()
    if (low === 'execute' || low === 'command') return '命令执行审批'
    if (low === 'read' || low === 'file-read') return '文件读取审批'
    if (low === 'edit' || low === 'write' || low === 'file-change') return '文件修改审批'
    return '权限操作审批'
  }

  const handleClick = async (req: PendingPermissionRequest, decision: PermissionDecision) => {
    if (!onReply || busyIds[req.request_id]) return
    setBusyIds((prev) => ({ ...prev, [req.request_id]: true }))
    try {
      await onReply(req.request_id, decision, req.turn_id)
    } finally {
      setBusyIds((prev) => {
        const next = { ...prev }
        delete next[req.request_id]
        return next
      })
    }
  }

  const handleCopyDetail = async (reqId: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedId(reqId)
      window.setTimeout(() => {
        setCopiedId((cur) => (cur === reqId ? null : cur))
      }, 1500)
    } catch {
      // ignore clipboard errors
    }
  }

  return (
    <div className="mx-2 mt-2 shrink-0">
      {requests.slice(0, 1).map((req) => {
        const remaining = Math.ceil((Date.parse(req.expires_at || '') - now) / 1000)
        const busy = Boolean(busyIds[req.request_id]) || remaining <= 0
        const allowedOptions = new Set<PermissionDecision>(
          req.options && req.options.length > 0 ? req.options : ['reject'],
        )
        const targetPaths =
          req.target_paths && req.target_paths.length > 0
            ? req.target_paths
            : req.file
              ? [req.file]
              : []
        const fullDetailText = req.command || req.detail || ''
        const showDetailBlock =
          Boolean(fullDetailText) &&
          (Boolean(req.command) || targetPaths.length !== 1 || fullDetailText !== targetPaths[0])
        const isLongDetail =
          fullDetailText.length > 220 || fullDetailText.split('\n').length > 4
        const isExpanded = Boolean(expandedIds[req.request_id])

        return (
          <div
            key={req.request_id}
            data-testid="permission-approval-card"
            role="group"
            aria-label={kindLabel(req.kind)}
            className="rounded-xl border border-amber-500/60 bg-[var(--pw-bg-elevated)] shadow-md p-2 space-y-2 text-xs"
          >
            <div className="flex justify-between items-center gap-1 font-semibold text-amber-700 dark:text-amber-300">
              <span role="status">等待授权{requests.length > 1 && `（共 ${requests.length} 项）`}</span>
              {Number.isFinite(remaining) && (
                <span className="tabular-nums">{remaining > 0 ? `${remaining} 秒后自动拒绝` : '审批已过期'}</span>
              )}
            </div>
            <div className="max-h-[22vh] overflow-auto space-y-2 break-words">
            <div className="flex items-start justify-between gap-2">
              <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                <ShieldAlert className="w-4 h-4 shrink-0 text-amber-500" />
                <span className="font-semibold text-[13px] text-[var(--pw-text-primary)] truncate">
                  {kindLabel(req.kind)}
                </span>
                <span className="px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] font-mono text-[11px] text-[var(--pw-text-muted)] break-all">
                  {req.tool_name}
                </span>
                {req.sensitive_redacted && (
                  <span
                    data-testid="permission-redacted-badge"
                    className="px-1.5 py-0.5 rounded bg-amber-500/12 border border-amber-500/35 text-[10.5px] font-medium text-amber-700 dark:text-amber-300 shrink-0"
                  >
                    敏感信息已脱敏
                  </span>
                )}
              </div>
              {req.provider && (
                <span className="font-mono text-[11px] text-[var(--pw-text-muted)] shrink-0">
                  {req.provider}
                </span>
              )}
            </div>

            <div className="rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-2.5 py-2 space-y-1.5">
              {req.cwd && (
                <div
                  data-testid="permission-cwd"
                  className="font-mono text-[11px] text-[var(--pw-text-muted)] break-all"
                >
                  工作目录: <span className="text-[var(--pw-text-secondary)]">{req.cwd}</span>
                </div>
              )}

              {targetPaths.length > 0 && (
                <div
                  data-testid="permission-target-paths"
                  className="space-y-0.5 max-h-24 overflow-y-auto"
                >
                  {targetPaths.map((tp, idx) => (
                    <div
                      key={`${tp}_${idx}`}
                      className="inline-flex items-start gap-1 font-mono text-[11.5px] text-[var(--pw-text-primary)] break-all w-full"
                    >
                      <FileCode2 className="w-3.5 h-3.5 shrink-0 text-[var(--pw-text-muted)] mt-0.5" />
                      <span>{tp}</span>
                    </div>
                  ))}
                </div>
              )}

              {showDetailBlock && (
                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2 text-[11px] text-[var(--pw-text-muted)]">
                    <span>{req.command ? '完整命令' : '完整详情'}</span>
                    <div className="flex items-center gap-1.5">
                      {isLongDetail && (
                        <button
                          type="button"
                          data-testid="permission-expand-toggle"
                          onClick={() =>
                            setExpandedIds((prev) => ({
                              ...prev,
                              [req.request_id]: !prev[req.request_id],
                            }))
                          }
                          className="px-1.5 py-0.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)]"
                        >
                          {isExpanded ? '收起' : '展开全部'}
                        </button>
                      )}
                      <button
                        type="button"
                        data-testid="permission-copy-btn"
                        onClick={() => void handleCopyDetail(req.request_id, fullDetailText)}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)]"
                      >
                        {copiedId === req.request_id ? (
                          <Check className="w-3 h-3 text-emerald-500" />
                        ) : (
                          <Copy className="w-3 h-3" />
                        )}
                        <span>{copiedId === req.request_id ? '已复制' : '复制'}</span>
                      </button>
                    </div>
                  </div>
                  <pre
                    data-testid="permission-full-detail"
                    className={`font-mono text-[11.5px] text-[var(--pw-text-secondary)] whitespace-pre-wrap break-all leading-relaxed overflow-y-auto m-0 ${
                      isExpanded ? 'max-h-[420px]' : 'max-h-36'
                    }`}
                  >
                    {fullDetailText}
                  </pre>
                </div>
              )}
            </div>

            {req.reason && (
              <p className="text-[11.5px] text-[var(--pw-text-muted)] leading-4 break-words">
                触发原因：{req.reason}
              </p>
            )}

            </div>
            <div className="flex items-center justify-end gap-1.5 flex-wrap pt-0.5">
              {allowedOptions.has('reject') && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleClick(req, 'reject')}
                  className="px-2.5 py-1 rounded-lg border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] hover:bg-rose-500/10 hover:text-rose-600 dark:hover:text-rose-400 text-[var(--pw-text-secondary)] font-medium disabled:opacity-40 transition-colors"
                >
                  拒绝
                </button>
              )}
              {allowedOptions.has('allow_session') && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleClick(req, 'allow_session')}
                  className="px-2.5 py-1 rounded-lg border border-[var(--pw-border-strong)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] font-medium disabled:opacity-40 transition-colors"
                >
                  本会话允许
                </button>
              )}
              {allowedOptions.has('allow_once') && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleClick(req, 'allow_once')}
                  className="px-3 py-1 rounded-lg bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] font-medium hover:opacity-90 disabled:opacity-40 transition-opacity"
                >
                  允许一次
                </button>
              )}
            </div>
          </div>
        )
      })}
    </div>
  )
}

interface AgentComposerProps {
  draftKey?: string
  providers: ProviderInfo[]
  currentProvider?: ProviderInfo
  selectedProvider: string
  selectedModel: string
  effort: string
  effortOptions: { value: string; label: string; description: string }[]
  mode: 'edit' | 'ask'
  running: boolean
  queuedMessages: QueuedAgentMessage[]
  contextChip: SelectionContext | null
  checkedOpenMarks: MarkItem[]
  checkedMarkIds: number[]
  quota?: ProviderQuota
  baseContext: BaseContextBreakdown
  slashCommands: SlashCommandTemplate[]
  sourceFiles: string[]
  blocks: DocumentBlockView[]
  bibEntries: BibEntry[]
  lang: UiLanguage
  sendSignal: number
  onChangeProvider: (id: string) => void
  onChangeModel: (model: string) => void
  onChangeEffort: (effort: string) => void
  onChangeMode: (mode: 'edit' | 'ask') => void
  onClearContext: () => void
  onNewSession: () => void
  onSend: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => boolean
  onSteer?: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => Promise<boolean>
  onEnqueue?: (prompt: string, markIds: number[], attachments?: ChatAttachment[]) => void
  onEditQueued?: (id: string, prompt: string) => void
  onRemoveQueued?: (id: string) => void
  onSteerQueued?: (id: string) => Promise<void>
  onUploadAttachment?: (dataUrl: string, filename: string) => Promise<ChatAttachment>
  onPreviewImage?: (url: string) => void
  onToast?: (msg: string) => void
  onInterrupt: () => void
  onRefreshQuota: (providerId: string) => Promise<void>
  onOpenProviderSettings: () => void
}

const AgentComposer = memo(function AgentComposer({
  draftKey,
  providers,
  currentProvider,
  selectedProvider,
  selectedModel,
  effort,
  effortOptions,
  mode,
  running,
  queuedMessages,
  contextChip,
  checkedOpenMarks,
  checkedMarkIds,
  quota,
  baseContext,
  slashCommands,
  sourceFiles,
  blocks,
  bibEntries,
  lang,
  sendSignal,
  onChangeProvider,
  onChangeModel,
  onChangeEffort,
  onChangeMode,
  onClearContext,
  onNewSession,
  onSend,
  onSteer,
  onEnqueue,
  onEditQueued,
  onRemoveQueued,
  onSteerQueued,
  onUploadAttachment,
  onPreviewImage,
  onToast,
  onInterrupt,
  onRefreshQuota,
  onOpenProviderSettings,
}: AgentComposerProps) {
  const [input, setInput] = useChatDraft(draftKey, onToast)
  const [attachments, setAttachments] = useState<ChatAttachment[]>([])
  const [uploadingImage, setUploadingImage] = useState(false)
  const [dragActive, setDragActive] = useState(false)
  const [slashIdx, setSlashIdx] = useState(0)
  const [mentionIdx, setMentionIdx] = useState(0)
  const [showContextCard, setShowContextCard] = useState(false)
  const [showQuotaCard, setShowQuotaCard] = useState(false)
  const [refreshingQuota, setRefreshingQuota] = useState(false)
  const [steering, setSteering] = useState(false)
  const [editingQueueId, setEditingQueueId] = useState<string | null>(null)
  const [editingQueueText, setEditingQueueText] = useState('')
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const hasPayload = draftKey !== '' && (Boolean(input.trim()) || checkedMarkIds.length > 0 || attachments.length > 0)
  const canSend = !running && hasPayload && !uploadingImage

  const uploadImageFiles = async (rawFiles: File[]) => {
    const imageFiles = rawFiles.filter(
      (f) => f && (f.type.startsWith('image/') || /\.(png|jpe?g|webp)$/i.test(f.name)),
    )
    if (!imageFiles.length) return
    const remainingSlots = MAX_COMPOSER_ATTACHMENTS - attachments.length
    if (remainingSlots <= 0) {
      onToast?.(`单轮最多附带 ${MAX_COMPOSER_ATTACHMENTS} 张图片`)
      return
    }
    const chosen = imageFiles.slice(0, remainingSlots)
    if (imageFiles.length > remainingSlots) {
      onToast?.(`单轮最多附带 ${MAX_COMPOSER_ATTACHMENTS} 张图片，已仅添加前 ${remainingSlots} 张`)
    }
    setUploadingImage(true)
    try {
      const uploader = onUploadAttachment || api.uploadAttachment
      const uploaded: ChatAttachment[] = []
      for (const file of chosen) {
        if (file.type && !ALLOWED_IMAGE_MIME.has(file.type)) {
          onToast?.(`仅支持 PNG / JPEG / WebP 图片（跳过 ${file.name || file.type}）`)
          continue
        }
        if (file.size > MAX_ATTACHMENT_BYTES) {
          onToast?.(`图片 ${file.name || ''} 超过 8 MiB 上限`)
          continue
        }
        const dataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader()
          reader.onload = () => resolve(String(reader.result || ''))
          reader.onerror = () => reject(new Error('读取图片失败'))
          reader.readAsDataURL(file)
        })
        const saved = await uploader(dataUrl, file.name || `paste_${Date.now()}.png`)
        uploaded.push(saved)
      }
      if (uploaded.length > 0) {
        setAttachments((prev) => [...prev, ...uploaded].slice(0, MAX_COMPOSER_ATTACHMENTS))
      }
    } catch (err) {
      onToast?.(`上传图片失败：${err}`)
    } finally {
      setUploadingImage(false)
    }
  }

  const lastSignalRef = useRef(sendSignal)
  useEffect(() => {
    if (sendSignal !== lastSignalRef.current) {
      lastSignalRef.current = sendSignal
      if (!running && canSend) {
        const sent =
          attachments.length > 0
            ? onSend(input.trim(), checkedMarkIds, attachments)
            : onSend(input.trim(), checkedMarkIds)
        if (sent) {
          setInput('')
          setAttachments([])
        }
      } else if (running && hasPayload && onEnqueue) {
        if (attachments.length > 0) {
          onEnqueue(input.trim(), checkedMarkIds, attachments)
        } else {
          onEnqueue(input.trim(), checkedMarkIds)
        }
        setInput('')
        setAttachments([])
      }
    }
  }, [sendSignal, running, canSend, hasPayload, input, checkedMarkIds, attachments, onSend, onEnqueue])

  const slashMatches = useMemo(() => {
    if (!input.startsWith('/') || input.includes('\n')) return []
    const firstToken = input.split(/\s+/)[0].toLowerCase()
    if (input.includes(' ')) return []
    return slashCommands.filter(
      (c) =>
        c.command.toLowerCase().startsWith(firstToken) ||
        c.label.toLowerCase().includes(firstToken.slice(1)),
    )
  }, [input, slashCommands])

  useEffect(() => {
    setSlashIdx(0)
  }, [slashMatches.length, input])

  const mentionState = useMemo(() => {
    const m = input.match(/(?:^|\s)@([^\s@]*)$/)
    if (!m) return null
    const q = m[1].toLowerCase()
    const tokenStart = input.length - m[1].length - 1
    const candidates: {
      id: string
      kind: 'file' | 'section' | 'bib'
      label: string
      detail: string
      insertText: string
    }[] = []

    for (const f of sourceFiles) {
      if (!q || f.toLowerCase().includes(q)) {
        candidates.push({
          id: `file:${f}`,
          kind: 'file',
          label: f,
          detail: '源码文件',
          insertText: `File: \`${f}\` `,
        })
      }
    }
    for (const b of blocks) {
      if (b.kind === 'heading' || b.kind === 'title') {
        const clean = (b.translated_text || b.skeleton_text || b.raw_tex)
          .replace(/\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{?|\}/g, '')
          .trim()
        if (!q || clean.toLowerCase().includes(q) || b.file.toLowerCase().includes(q)) {
          candidates.push({
            id: `sec:${b.block_id}`,
            kind: 'section',
            label: clean.slice(0, 48),
            detail: `${b.file}:${b.start_line}`,
            insertText: `[章节 ${clean.slice(0, 32)} (${b.file}:${b.start_line})] `,
          })
        }
      }
    }
    for (const bib of bibEntries) {
      if (
        !q ||
        bib.key.toLowerCase().includes(q) ||
        bib.title.toLowerCase().includes(q) ||
        bib.author.toLowerCase().includes(q)
      ) {
        candidates.push({
          id: `bib:${bib.key}`,
          kind: 'bib',
          label: bib.key,
          detail: bib.title ? `${bib.title.slice(0, 44)} (${bib.year || ''})` : bib.file,
          insertText: `\\cite{${bib.key}} `,
        })
      }
    }
    return { tokenStart, items: candidates.slice(0, 12) }
  }, [input, sourceFiles, blocks, bibEntries])

  useEffect(() => {
    setMentionIdx(0)
  }, [mentionState?.items.length, input])

  const applyMention = (insertText: string) => {
    if (!mentionState) return
    const next = input.slice(0, mentionState.tokenStart) + insertText
    setInput(next)
    window.setTimeout(() => textareaRef.current?.focus(), 10)
  }

  const applySlashCommand = (cmd: SlashCommandTemplate) => {
    setInput(cmd.prompt)
    onChangeMode(cmd.mode)
    window.setTimeout(() => textareaRef.current?.focus(), 10)
  }

  const contextBreakdown = useMemo(() => {
    const draftTokens = estimateTokens(input)
    const localTotal =
      baseContext.systemTokens +
      baseContext.summaryTokens +
      baseContext.historyTokens +
      baseContext.selectionTokens +
      baseContext.marksTokens +
      draftTokens
    const effective =
      baseContext.reportedContextUsed !== null
        ? Math.max(0, baseContext.reportedContextUsed + draftTokens)
        : localTotal
    const pct = Math.min(100, (effective / Math.max(1, baseContext.limit)) * 100)
    return {
      ...baseContext,
      draftTokens,
      effective,
      pct,
    }
  }, [baseContext, input])

  const handleSubmit = () => {
    const trimmed = input.trim()
    if (!canSend) return
    const sent =
      attachments.length > 0
        ? onSend(trimmed, checkedMarkIds, attachments)
        : onSend(trimmed, checkedMarkIds)
    if (sent) {
      setInput('')
      setAttachments([])
    }
  }

  const handleEnqueue = () => {
    const trimmed = input.trim()
    if (!hasPayload || !onEnqueue || uploadingImage) return
    if (attachments.length > 0) {
      onEnqueue(trimmed, checkedMarkIds, attachments)
    } else {
      onEnqueue(trimmed, checkedMarkIds)
    }
    setInput('')
    setAttachments([])
  }

  const handleSteer = async () => {
    const trimmed = input.trim()
    if (!hasPayload || steering || uploadingImage || !onSteer) return
    setSteering(true)
    try {
      const ok =
        attachments.length > 0
          ? await onSteer(trimmed, checkedMarkIds, attachments)
          : await onSteer(trimmed, checkedMarkIds)
      if (ok && textareaRef.current?.value === input) {
        setInput('')
        setAttachments([])
      }
    } finally {
      setSteering(false)
    }
  }

  const handleRefreshQuotaClick = async () => {
    if (!currentProvider) return
    setRefreshingQuota(true)
    try {
      await onRefreshQuota(currentProvider.id)
    } finally {
      setRefreshingQuota(false)
    }
  }

  const providerOptions = useMemo(
    () =>
      providers.map((p) => ({
        value: p.id,
        label: p.id === 'codex' ? 'Codex' : p.id === 'agy' ? 'Antigravity' : '自定义 API',
        description: p.status_message,
        dotClass: p.authenticated ? 'bg-emerald-500' : p.available ? 'bg-amber-500' : 'bg-rose-500',
      })),
    [providers],
  )

  const modelOptions = useMemo(
    () =>
      (currentProvider?.models?.length
        ? currentProvider.models
        : [{ id: '', label: '默认模型', description: '', supported_efforts: [], context_window: 200000 }]
      ).map((m) => ({
        value: m.id,
        label: m.label,
        description: m.description,
      })),
    [currentProvider?.models],
  )

  const quotaPillInfo = useMemo(() => {
    if (!quota) {
      return { text: '配额读取中…', level: 'normal' as const }
    }
    if (selectedProvider === 'openai-compat') {
      const total = quota.session_input_tokens + quota.session_output_tokens
      return {
        text: `API: ${formatCompactTokens(total)} tok`,
        level: 'normal' as const,
      }
    }
    if (selectedProvider === 'agy') return agyQuotaPill(quota, selectedModel)
    if (quota.primary || quota.secondary) {
      const parts: string[] = []
      if (quota.primary) {
        const cd = formatResetCountdown(quota.primary.resets_at)
        parts.push(
          `${quota.primary.label}: ${quota.primary.used_percent.toFixed(0)}%${cd ? ` (${cd})` : ''}`,
        )
      }
      if (quota.secondary) {
        parts.push(`${quota.secondary.label}: ${quota.secondary.used_percent.toFixed(0)}%`)
      }
      const maxPct = Math.max(
        quota.primary?.used_percent ?? 0,
        quota.secondary?.used_percent ?? 0,
      )
      const level = maxPct >= 95 ? ('danger' as const) : maxPct >= 80 ? ('warn' as const) : ('normal' as const)
      return { text: parts.join(' · '), level }
    }
    if (quota.error) {
      return { text: '未获取配额', level: 'normal' as const }
    }
    return { text: quota.summary || '配额正常', level: 'normal' as const }
  }, [quota, selectedProvider, selectedModel])

  return (
    <>
      {/* Slash Command Autocomplete Popup */}
      {slashMatches.length > 0 && (
        <div className="rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-xl p-1.5 space-y-0.5 max-h-56 overflow-y-auto">
          <div className="px-2 py-1 text-xs text-[var(--pw-text-muted)] flex items-center gap-1.5">
            <Terminal className="w-3.5 h-3.5" />
            <span>斜杠指令模板（↑↓ 选择，Enter/Tab 应用）</span>
          </div>
          {slashMatches.map((cmd, i) => (
            <button
              key={cmd.id}
              type="button"
              onMouseDown={(e) => {
                e.preventDefault()
                applySlashCommand(cmd)
              }}
              className={`w-full text-left px-2.5 py-2 rounded-lg flex items-start justify-between gap-2 text-sm transition-colors ${
                i === slashIdx
                  ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                  : 'text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]'
              }`}
            >
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="font-mono font-semibold text-[var(--pw-text-primary)]">
                    {cmd.command}
                  </span>
                  <span className="text-[13px] font-medium">{cmd.label}</span>
                </div>
                {cmd.description && (
                  <div className="text-xs text-[var(--pw-text-muted)] truncate mt-0.5">
                    {cmd.description}
                  </div>
                )}
              </div>
              <span className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-xs shrink-0">
                {cmd.mode === 'ask' ? '提问' : '改稿'}
              </span>
            </button>
          ))}
        </div>
      )}

      {/* @ Reference Autocomplete Popup (.tex files, sections, .bib citations) */}
      {slashMatches.length === 0 && mentionState && mentionState.items.length > 0 && (
        <div className="rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-xl p-1.5 space-y-0.5 max-h-60 overflow-y-auto">
          <div className="px-2 py-1 text-xs text-[var(--pw-text-muted)] flex items-center gap-1.5">
            <AtSign className="w-3.5 h-3.5" />
            <span>引用文件、章节或 .bib 文献（↑↓ 选择，Enter/Tab 插入）</span>
          </div>
          {mentionState.items.map((item, i) => (
            <button
              key={item.id}
              type="button"
              onMouseDown={(e) => {
                e.preventDefault()
                applyMention(item.insertText)
              }}
              className={`w-full text-left px-2.5 py-2 rounded-lg flex items-center justify-between gap-2 text-sm transition-colors ${
                i === mentionIdx
                  ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                  : 'text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]'
              }`}
            >
              <div className="flex items-center gap-2 min-w-0">
                {item.kind === 'file' ? (
                  <FileCode2 className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
                ) : item.kind === 'section' ? (
                  <ListTree className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
                ) : (
                  <BookOpen className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
                )}
                <div className="min-w-0">
                  <div className="truncate font-medium text-[var(--pw-text-primary)]">
                    {item.label}
                  </div>
                  <div className="truncate text-xs text-[var(--pw-text-muted)]">
                    {item.detail}
                  </div>
                </div>
              </div>
              <span className="text-xs font-mono px-2 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] shrink-0">
                {item.kind === 'file' ? '文件' : item.kind === 'section' ? '章节' : '文献'}
              </span>
            </button>
          ))}
        </div>
      )}

      {/* Queued Messages Card (T3 Code-style queued follow-up stack) */}
      {queuedMessages.length > 0 && (
        <div
          data-testid="agent-queued-messages"
          className="rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] px-2.5 py-2 space-y-1.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2 text-[var(--pw-text-muted)]">
            <span className="inline-flex items-center gap-1.5 font-medium text-[var(--pw-text-secondary)]">
              <ListPlus className="w-3.5 h-3.5" />
              <span>待发队列 ({queuedMessages.length})</span>
            </span>
            <span className="text-[11px]">本轮完成后自动按序发送</span>
          </div>
          <div className="space-y-1 max-h-36 overflow-y-auto">
            {queuedMessages.map((item, idx) => {
              const isEditing = editingQueueId === item.id
              const label =
                item.prompt ||
                (item.markNos.length > 0
                  ? `批量处理批注 ${item.markNos.map((n) => `#${n}`).join(' ')}`
                  : item.attachments && item.attachments.length > 0
                    ? `附带 ${item.attachments.length} 张图片`
                    : '（空消息）')
              return (
                <div
                  key={item.id}
                  className="rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)]/70 px-2 py-1.5 flex items-start gap-2"
                >
                  <span className="font-mono text-[11px] text-[var(--pw-text-muted)] mt-0.5 shrink-0">
                    {idx + 1}.
                  </span>
                  <div className="min-w-0 flex-1 space-y-1">
                    {isEditing ? (
                      <div className="flex items-center gap-1">
                        <input
                          type="text"
                          value={editingQueueText}
                          onChange={(e) => setEditingQueueText(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault()
                              const next = editingQueueText.trim()
                              if (next || item.markIds.length > 0) {
                                onEditQueued?.(item.id, next)
                              }
                              setEditingQueueId(null)
                            } else if (e.key === 'Escape') {
                              setEditingQueueId(null)
                            }
                          }}
                          autoFocus
                          className="flex-1 min-w-0 px-2 py-0.5 rounded border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-xs text-[var(--pw-text-primary)] focus:outline-none"
                        />
                        <button
                          type="button"
                          onClick={() => {
                            const next = editingQueueText.trim()
                            if (next || item.markIds.length > 0) {
                              onEditQueued?.(item.id, next)
                            }
                            setEditingQueueId(null)
                          }}
                          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-emerald-600 dark:text-emerald-400"
                          title="保存修改"
                        >
                          <Check className="w-3.5 h-3.5" />
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingQueueId(null)}
                          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)]"
                          title="取消编辑"
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    ) : (
                      <>
                        <div className="text-[var(--pw-text-primary)] leading-4 break-words">
                          <span className="inline-block mr-1.5 px-1.5 py-0.2 rounded bg-[var(--pw-bg-surface)] border border-[var(--pw-border)] text-[10.5px] text-[var(--pw-text-muted)]">
                            {item.mode === 'ask' ? '提问' : '改稿'}
                          </span>
                          {label}
                        </div>
                        {(item.contextChip || item.markNos.length > 0 || (item.attachments && item.attachments.length > 0)) && (
                          <div className="flex items-center gap-1.5 flex-wrap text-[11px] font-mono text-[var(--pw-text-muted)]">
                            {item.contextChip && (
                              <span>
                                {item.contextChip.file}:{item.contextChip.start_line}-
                                {item.contextChip.end_line}
                              </span>
                            )}
                            {item.markNos.length > 0 && (
                              <span>{item.markNos.map((n) => `#${n}`).join(' ')}</span>
                            )}
                            {item.attachments && item.attachments.length > 0 && (
                              <span>{item.attachments.length} 张附图</span>
                            )}
                          </div>
                        )}
                      </>
                    )}
                  </div>
                  {!isEditing && (
                    <div className="flex items-center gap-0.5 shrink-0">
                      {running && onSteerQueued && (
                        <button
                          type="button"
                          onClick={() => void onSteerQueued(item.id)}
                          className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded border border-amber-500/40 bg-amber-500/10 hover:bg-amber-500/20 text-[11px] font-medium text-amber-700 dark:text-amber-300"
                          title="立即将此排队指令注入当前运行轮次（Steer）"
                        >
                          <Zap className="w-3 h-3" />
                          <span>立即引导</span>
                        </button>
                      )}
                      {onEditQueued && (
                        <button
                          type="button"
                          onClick={() => {
                            setEditingQueueId(item.id)
                            setEditingQueueText(item.prompt)
                          }}
                          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                          title="编辑排队内容"
                        >
                          <Pencil className="w-3 h-3" />
                        </button>
                      )}
                      {onRemoveQueued && (
                        <button
                          type="button"
                          onClick={() => onRemoveQueued(item.id)}
                          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-rose-500"
                          title="移出待发队列"
                        >
                          <Trash2 className="w-3 h-3" />
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}

      {/* Floating Island Composer (with Ctrl+V paste & Drag-and-Drop multimodal images) */}
      <div
        onDragOver={(e) => {
          if (Array.from(e.dataTransfer?.types || []).includes('Files')) {
            e.preventDefault()
            setDragActive(true)
          }
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
            setDragActive(false)
          }
        }}
        onDrop={(e) => {
          e.preventDefault()
          setDragActive(false)
          const files = Array.from(e.dataTransfer?.files || [])
          if (files.length > 0) {
            void uploadImageFiles(files)
          }
        }}
        className={`rounded-2xl border bg-[var(--pw-bg-elevated)] shadow-sm transition-colors ${
          dragActive
            ? 'border-emerald-500 ring-2 ring-emerald-500/20'
            : 'border-[var(--pw-border)] focus-within:border-[var(--pw-border-strong)]'
        }`}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept="image/png,image/jpeg,image/webp"
          multiple
          className="hidden"
          onChange={(e) => {
            const files = Array.from(e.target.files || [])
            e.target.value = ''
            if (files.length > 0) {
              void uploadImageFiles(files)
            }
          }}
        />

        {attachments.length > 0 && (
          <div
            data-testid="composer-attachments-strip"
            className="px-3 pt-2.5 pb-1 flex items-center gap-2 flex-wrap"
          >
            {attachments.map((att) => (
              <div
                key={att.id}
                className="relative group/att rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] p-0.5"
                title={att.name}
              >
                <button
                  type="button"
                  onClick={() => onPreviewImage?.(att.url)}
                  className="block rounded-md overflow-hidden"
                >
                  <img
                    src={att.url}
                    alt={att.name}
                    className="h-12 w-12 object-cover block"
                  />
                </button>
                <button
                  type="button"
                  onClick={() => setAttachments((prev) => prev.filter((x) => x.id !== att.id))}
                  className="absolute -top-1.5 -right-1.5 w-4 h-4 rounded-full bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900 flex items-center justify-center shadow"
                  title="移除图片"
                >
                  <X className="w-2.5 h-2.5" />
                </button>
              </div>
            ))}
            {uploadingImage && (
              <div className="h-12 px-2.5 rounded-lg border border-dashed border-[var(--pw-border)] inline-flex items-center gap-1.5 text-xs text-[var(--pw-text-muted)]">
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                <span>上传中...</span>
              </div>
            )}
          </div>
        )}
        {(contextChip || checkedOpenMarks.length > 0) && (
          <div className="px-3 pt-2.5 pb-1 flex items-center gap-1.5 flex-wrap">
            {checkedOpenMarks.length > 0 && (
              <div className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-xs text-[var(--pw-text-primary)]">
                <Bookmark className="w-3.5 h-3.5 text-emerald-500 shrink-0" />
                <span>
                  批量打包 {checkedOpenMarks.length} 条批注（
                  {checkedOpenMarks
                    .slice(0, 4)
                    .map((m) => `#${m.mark_no}`)
                    .join(' ')}
                  {checkedOpenMarks.length > 4 ? '…' : ''}）
                </span>
              </div>
            )}

            {contextChip && (
              <div
                className="inline-flex items-center gap-1.5 max-w-full px-2.5 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-xs text-[var(--pw-text-primary)]"
                title={contextChip.confidence_reason || ''}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                    PRECISION_LABEL[contextChip.confidence || 'exact'].dot
                  }`}
                />
                <span className="text-xs text-[var(--pw-text-muted)] shrink-0">
                  {PRECISION_LABEL[contextChip.confidence || 'exact'].text}
                </span>
                <span className="font-mono text-xs shrink-0">
                  {contextChip.file}:{contextChip.start_line}-{contextChip.end_line}
                </span>
                {contextChip.selected_text && (
                  <span className="truncate text-[var(--pw-text-muted)] max-w-[140px]">
                    “{contextChip.selected_text}”
                  </span>
                )}
                <button
                  onClick={onClearContext}
                  className="ml-0.5 text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] shrink-0"
                  title="移除划词上下文"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>
            )}
          </div>
        )}

        <textarea
          ref={textareaRef}
          data-testid="agent-composer"
          disabled={draftKey === ''}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onPaste={(e) => {
            const items = Array.from(e.clipboardData?.items || [])
            const imgFiles: File[] = []
            for (const item of items) {
              if (item.kind === 'file' && item.type.startsWith('image/')) {
                const f = item.getAsFile()
                if (f) imgFiles.push(f)
              }
            }
            if (imgFiles.length > 0) {
              e.preventDefault()
              void uploadImageFiles(imgFiles)
            }
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return
            if (slashMatches.length > 0) {
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setSlashIdx((i) => (i + 1) % slashMatches.length)
                return
              }
              if (e.key === 'ArrowUp') {
                e.preventDefault()
                setSlashIdx((i) => (i - 1 + slashMatches.length) % slashMatches.length)
                return
              }
              if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                e.preventDefault()
                applySlashCommand(slashMatches[slashIdx] || slashMatches[0])
                return
              }
              if (e.key === 'Escape') {
                e.preventDefault()
                setInput('')
                return
              }
            }
            if (slashMatches.length === 0 && mentionState && mentionState.items.length > 0) {
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setMentionIdx((i) => (i + 1) % mentionState.items.length)
                return
              }
              if (e.key === 'ArrowUp') {
                e.preventDefault()
                setMentionIdx((i) => (i - 1 + mentionState.items.length) % mentionState.items.length)
                return
              }
              if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                e.preventDefault()
                applyMention((mentionState.items[mentionIdx] || mentionState.items[0]).insertText)
                return
              }
            }
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              if (running) {
                if (e.altKey) {
                  void handleSteer()
                } else {
                  handleEnqueue()
                }
              } else {
                handleSubmit()
              }
            }
          }}
          rows={3}
          placeholder={
            running
              ? '运行中：Enter 加入待发队列 · Alt+Enter 实时引导当前轮次...'
              : checkedOpenMarks.length > 0
                ? '可留空直接按 Enter 批量发送已勾选批注，或输入 / 呼出指令模板...'
                : mode === 'edit'
                  ? '描述需要修改的 LaTeX 内容，或输入 / 呼出模板（Enter 发送）...'
                  : '针对当前论文提问（只读模式，不创建 Staging 副本）...'
          }
          className="w-full resize-none bg-transparent px-3.5 py-2.5 text-sm text-[var(--pw-text-primary)] placeholder:text-[var(--pw-text-muted)] focus:outline-none leading-6"
        />

        {/* Embedded Composer Control Bar */}
        <div className="px-2.5 pb-2.5 pt-1.5 flex items-center justify-between gap-1.5 flex-wrap border-t border-[var(--pw-border)]/60">
          <div className="flex items-center gap-1.5 flex-wrap">
            <SelectMenu
              value={selectedProvider}
              options={providerOptions}
              onChange={onChangeProvider}
              side="top"
              maxLabelWidth="max-w-[84px]"
              animated
              title="切换 Agent Provider"
            />
            <SelectMenu
              value={selectedModel}
              options={modelOptions}
              onChange={onChangeModel}
              side="top"
              maxLabelWidth="max-w-[198px]"
              searchable
              animated
              title="切换实时模型"
            />
            {effortOptions.length > 0 && <SelectMenu
              value={effort}
              options={effortOptions}
              onChange={onChangeEffort}
              side="top"
              maxLabelWidth="max-w-[84px]"
              animated
              title="模型推理强度（随当前模型动态适配）"
            />}
          </div>

          <div className="flex items-center gap-1.5 ml-auto">
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploadingImage || attachments.length >= MAX_COMPOSER_ATTACHMENTS}
              className="w-8 h-8 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] disabled:opacity-35 flex items-center justify-center shrink-0 transition-colors"
              title="添加图片附件（支持 Ctrl+V 粘贴截图或拖拽，最多 4 张，单张 ≤ 8MB）"
            >
              {uploadingImage ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <ImagePlus className="w-3.5 h-3.5" />
              )}
            </button>

            <div className="inline-flex bg-[var(--pw-bg-subtle)] rounded-full border border-[var(--pw-border)] p-0.5 text-[12.5px]">
              <button
                type="button"
                onClick={() => onChangeMode('edit')}
                className={`px-2.5 py-1 rounded-full font-medium transition-colors ${
                  mode === 'edit'
                    ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                    : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                }`}
              >
                {t(lang, 'editMode')}
              </button>
              <button
                type="button"
                onClick={() => onChangeMode('ask')}
                className={`px-2.5 py-1 rounded-full font-medium transition-colors ${
                  mode === 'ask'
                    ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                    : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                }`}
              >
                {t(lang, 'askMode')}
              </button>
            </div>

            {running ? (
              <div className="inline-flex items-center gap-1 shrink-0">
                {onSteer && (
                  <button
                    type="button"
                    onClick={() => void handleSteer()}
                    disabled={!hasPayload || steering}
                    className="h-8 px-2.5 rounded-full border border-amber-500/40 bg-amber-500/12 text-amber-700 dark:text-amber-300 hover:bg-amber-500/20 disabled:opacity-35 inline-flex items-center gap-1 text-xs font-medium transition-colors"
                    title="实时引导当前运行轮次（Alt+Enter）"
                  >
                    <Zap className="w-3.5 h-3.5" />
                    <span>引导</span>
                  </button>
                )}
                {onEnqueue && (
                  <button
                    type="button"
                    onClick={handleEnqueue}
                    disabled={!hasPayload}
                    className="h-8 px-2.5 rounded-full border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] disabled:opacity-35 inline-flex items-center gap-1 text-xs font-medium transition-colors"
                    title="加入待发队列，当前轮次结束后自动发送（Enter）"
                  >
                    <ListPlus className="w-3.5 h-3.5" />
                    <span>排队</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={onInterrupt}
                  className="w-8 h-8 rounded-full bg-rose-600 text-white hover:bg-rose-700 flex items-center justify-center shrink-0 transition-colors"
                  title="停止执行（若已有修改将保留为局部 Diff）"
                >
                  <Square className="w-3.5 h-3.5 fill-current" />
                </button>
              </div>
            ) : (
              <button
                type="button"
                onClick={handleSubmit}
                disabled={!canSend}
                className="w-8 h-8 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-35 flex items-center justify-center shrink-0 transition-opacity"
                title={
                  checkedOpenMarks.length > 0
                    ? `打包发送 ${checkedOpenMarks.length} 条批注（Enter）`
                    : '发送（Enter）'
                }
              >
                <ArrowUp className="w-4 h-4" />
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Bottom Telemetry Status Bar: Context Window Meter (Left) & Live Provider Quota (Right) */}
      <div className="px-1 pt-0.5 flex items-center justify-between gap-2 text-xs relative">
        <button
          type="button"
          onClick={() => {
            setShowContextCard((v) => !v)
            setShowQuotaCard(false)
          }}
          className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors font-mono text-[12.5px]"
          title={t(lang, 'contextWindow')}
        >
          <ContextRingIcon percent={contextBreakdown.pct} />
          <span>
            {formatCompactTokens(contextBreakdown.effective)} /{' '}
            {formatCompactTokens(contextBreakdown.limit)} ({contextBreakdown.pct.toFixed(0)}%)
          </span>
        </button>

        <button
          type="button"
          onClick={() => {
            setShowQuotaCard((v) => !v)
            setShowContextCard(false)
          }}
          className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full border font-mono text-[12.5px] transition-colors max-w-[60%] ${
            quotaPillInfo.level === 'danger'
              ? 'border-rose-500/50 bg-rose-500/10 text-rose-600 dark:text-rose-400'
              : quotaPillInfo.level === 'warn'
                ? 'border-amber-500/50 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                : 'border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]'
          }`}
          title={t(lang, 'quotaTelemetry')}
        >
          <Gauge className="w-3.5 h-3.5 shrink-0" />
          <span className="truncate">{quotaPillInfo.text}</span>
        </button>

        {showContextCard && (
          <>
            <div className="fixed inset-0 z-40" onClick={() => setShowContextCard(false)} />
            <div className="absolute left-0 bottom-9 z-50 w-[310px] rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl p-4 space-y-3 text-[13px]">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-[var(--pw-text-primary)]">
                  {t(lang, 'contextWindow')}
                </span>
                <span className="font-mono text-xs text-[var(--pw-text-muted)]">
                  {contextBreakdown.pct.toFixed(1)}%
                </span>
              </div>

              <div className="h-1.5 w-full rounded-full bg-[var(--pw-bg-subtle)] overflow-hidden">
                <div
                  className={`h-full rounded-full ${
                    contextBreakdown.pct >= 90
                      ? 'bg-rose-500'
                      : contextBreakdown.pct >= 70
                        ? 'bg-amber-500'
                        : 'bg-emerald-500'
                  }`}
                  style={{ width: `${Math.max(2, contextBreakdown.pct)}%` }}
                />
              </div>

              <div className="space-y-1.5 text-[12.5px] text-[var(--pw-text-secondary)]">
                <div className="flex justify-between">
                  <span>系统提示词与全局规则</span>
                  <span className="font-mono">{formatCompactTokens(contextBreakdown.systemTokens)}</span>
                </div>
                <div className="flex justify-between">
                  <span>PAPER_SUMMARY.md 摘要</span>
                  <span className="font-mono">{formatCompactTokens(contextBreakdown.summaryTokens)}</span>
                </div>
                <div className="flex justify-between">
                  <span>本会话历史消息 ({contextBreakdown.messageCount})</span>
                  <span className="font-mono">{formatCompactTokens(contextBreakdown.historyTokens)}</span>
                </div>
                <div className="flex justify-between">
                  <span>当前划词选区上下文</span>
                  <span className="font-mono">{formatCompactTokens(contextBreakdown.selectionTokens)}</span>
                </div>
                <div className="flex justify-between">
                  <span>已勾选批注队列 ({checkedOpenMarks.length})</span>
                  <span className="font-mono">{formatCompactTokens(contextBreakdown.marksTokens)}</span>
                </div>
                {contextBreakdown.reportedContextUsed !== null && (
                  <div className="flex justify-between pt-1 border-t border-[var(--pw-border)]/70 text-[var(--pw-text-primary)]">
                    <span>Provider 实时上下文占用</span>
                    <span className="font-mono">{formatCompactTokens(contextBreakdown.reportedContextUsed)}</span>
                  </div>
                )}
                {contextBreakdown.reportedTurnIn > 0 && (
                  <div
                    className={`flex justify-between ${
                      contextBreakdown.reportedContextUsed === null
                        ? 'pt-1 border-t border-[var(--pw-border)]/70'
                        : ''
                    } text-[var(--pw-text-muted)]`}
                  >
                    <span>上轮累计输入（含多步工具调用）</span>
                    <span className="font-mono">{formatCompactTokens(contextBreakdown.reportedTurnIn)}</span>
                  </div>
                )}
              </div>

              <button
                type="button"
                onClick={() => {
                  onNewSession()
                  setShowContextCard(false)
                }}
                className="w-full inline-flex items-center justify-center gap-1.5 h-[34px] px-3 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[13px] font-medium text-[var(--pw-text-primary)]"
              >
                <RotateCcw className="w-3.5 h-3.5" />
                <span>{t(lang, 'releaseContext')}</span>
              </button>
            </div>
          </>
        )}

        {showQuotaCard && (
          <>
            <div className="fixed inset-0 z-40" onClick={() => setShowQuotaCard(false)} />
            <div className="absolute right-0 bottom-9 z-50 w-[320px] rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl p-4 space-y-3 text-[13px]">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="font-semibold text-[var(--pw-text-primary)] truncate">
                    {currentProvider?.name || selectedProvider}
                  </span>
                  {quota?.plan_type && (
                    <span className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] font-mono text-xs uppercase text-[var(--pw-text-secondary)]">
                      {quota.plan_type}
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  onClick={handleRefreshQuotaClick}
                  disabled={refreshingQuota}
                  className="p-1.5 rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                  title="刷新实时配额"
                >
                  <RefreshCw className={`w-4 h-4 ${refreshingQuota ? 'animate-spin' : ''}`} />
                </button>
              </div>

              {selectedProvider === 'openai-compat' ? (
                <div className="space-y-1.5 text-[12.5px] text-[var(--pw-text-secondary)]">
                  <div className="flex justify-between">
                    <span>本会话累计输入 Token</span>
                    <span className="font-mono text-[var(--pw-text-primary)]">
                      {(quota?.session_input_tokens ?? 0).toLocaleString()}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span>本会话累计输出 Token</span>
                    <span className="font-mono text-[var(--pw-text-primary)]">
                      {(quota?.session_output_tokens ?? 0).toLocaleString()}
                    </span>
                  </div>
                </div>
              ) : selectedProvider === 'agy' && quota ? (
                <AgyQuotaDetails quota={quota} />
              ) : quota?.primary || quota?.secondary ? (
                <div className="space-y-2.5">
                  {[quota.primary, quota.secondary].filter(Boolean).map((win, idx) => {
                    if (!win) return null
                    const clamped = Math.max(0, Math.min(100, win.used_percent))
                    const barColor =
                      clamped >= 95
                        ? 'bg-rose-500'
                        : clamped >= 80
                          ? 'bg-amber-500'
                          : 'bg-emerald-500'
                    const cd = formatResetCountdown(win.resets_at)
                    return (
                      <div key={idx} className="space-y-1">
                        <div className="flex items-center justify-between text-[12.5px]">
                          <span className="text-[var(--pw-text-secondary)] font-medium">
                            {win.label} 限额窗口
                          </span>
                          <span className="font-mono text-[var(--pw-text-primary)]">
                            {clamped.toFixed(0)}%{cd ? ` · ${cd}后重置` : ''}
                          </span>
                        </div>
                        <div className="h-1.5 w-full rounded-full bg-[var(--pw-bg-subtle)] overflow-hidden">
                          <div
                            className={`h-full rounded-full ${barColor}`}
                            style={{ width: `${clamped}%` }}
                          />
                        </div>
                      </div>
                    )
                  })}
                  {quota.credits_balance && (
                    <div className="text-[12.5px] text-[var(--pw-text-muted)] flex justify-between pt-1 border-t border-[var(--pw-border)]/70">
                      <span>Credits 余额</span>
                      <span className="font-mono text-[var(--pw-text-primary)]">
                        {quota.credits_balance}
                      </span>
                    </div>
                  )}
                </div>
              ) : (
                <div className="text-[12.5px] text-[var(--pw-text-muted)] leading-5">
                  {quota?.error || quota?.summary || '暂无配额数据，点击右上角刷新或前往设置登录。'}
                </div>
              )}

              <div className="pt-2 border-t border-[var(--pw-border)]/70 flex items-center justify-between text-xs">
                <span className="text-[var(--pw-text-muted)] font-mono">
                  {quota?.fetched_at ? new Date(quota.fetched_at).toLocaleTimeString() : ''}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setShowQuotaCard(false)
                    onOpenProviderSettings()
                  }}
                  className="inline-flex items-center gap-1 text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
                >
                  <Settings className="w-3.5 h-3.5" />
                  <span>管理 Provider</span>
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </>
  )
})

function ContextRingIcon({ percent }: { percent: number }) {
  const r = 5.5
  const c = 2 * Math.PI * r
  const clamped = Math.max(0, Math.min(100, percent))
  const offset = c * (1 - clamped / 100)
  const strokeClass =
    clamped >= 90
      ? 'stroke-rose-500'
      : clamped >= 70
        ? 'stroke-amber-500'
        : 'stroke-emerald-500'
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" className="shrink-0 -rotate-90">
      <circle
        cx="7"
        cy="7"
        r={r}
        fill="none"
        strokeWidth="2"
        className="stroke-[var(--pw-border-strong)]"
      />
      <circle
        cx="7"
        cy="7"
        r={r}
        fill="none"
        strokeWidth="2"
        strokeDasharray={c}
        strokeDashoffset={offset}
        strokeLinecap="round"
        className={strokeClass}
      />
    </svg>
  )
}

export const AgentPane = memo(function AgentPane({
  draftKey,
  providers,
  selectedProvider,
  selectedModel,
  effort,
  mode,
  permissionMode = 'workspace-auto',
  pendingPermissions = EMPTY_PERMISSIONS_ARRAY,
  running,
  messages,
  queuedMessages = EMPTY_QUEUED_ARRAY,
  contextChip,
  marks,
  activeMarkId,
  quota,
  providerUsage,
  slashCommands,
  globalRules,
  paperSummary,
  sourceFiles = EMPTY_STRING_ARRAY,
  blocks = EMPTY_BLOCKS_ARRAY,
  bibEntries = EMPTY_BIB_ARRAY,
  lang,
  sendSignal = 0,
  onChangeProvider,
  onChangeModel,
  onChangeEffort,
  onChangeMode,
  onChangePermissionMode,
  onReplyPermission,
  onClearContext,
  onNewSession,
  onSend,
  onSteer,
  onEnqueue,
  onEditQueued,
  onRemoveQueued,
  onSteerQueued,
  onEditAndResend,
  onRetryMessage,
  onUploadAttachment,
  onToast,
  onInterrupt,
  onOpenDiff,
  onRefreshQuota,
  onOpenProviderSettings,
  onSummarySaved,
  onConvertFindingToMark,
  onJumpToLocation,
  onToggleMark,
  onToggleAllMarks,
  onEditMarkInstruction,
  onDeleteMark,
  onJumpToMark,
}: AgentPaneProps) {
  const [showSummaryModal, setShowSummaryModal] = useState(false)
  const [summaryText, setSummaryText] = useState('')
  const [previewImageUrl, setPreviewImageUrl] = useState<string | null>(null)
  const timeline = useChatScroll(draftKey)

  const currentProvider = useMemo(
    () => providers.find((p) => p.id === selectedProvider),
    [providers, selectedProvider],
  )
  const selectedModelObj = useMemo(
    () => currentProvider?.models.find((m) => m.id === selectedModel) || currentProvider?.models[0],
    [currentProvider, selectedModel],
  )

  const checkedOpenMarks = useMemo(
    () => marks.filter((m) => m.status === 'open' && m.selected),
    [marks],
  )
  const checkedMarkIds = useMemo(() => checkedOpenMarks.map((m) => m.id), [checkedOpenMarks])

  // Dynamic reasoning effort options from live selected model
  const effortOptions = useMemo(() => {
    const raw = selectedModelObj?.supported_efforts || []
    if (raw.length > 0) {
      return raw.map((e) => ({
        value: e.effort,
        label: e.label || e.effort,
        description: e.description || '',
      }))
    }
    return selectedProvider === 'agy' ? [] : DEFAULT_EFFORTS
  }, [selectedModelObj, selectedProvider])

  // Auto-align effort when switching to a model whose supported efforts differ
  useEffect(() => {
    if (!selectedModelObj || !effortOptions.length) return
    if (!effortOptions.some((o) => o.value === effort)) {
      const preferred =
        selectedModelObj?.default_effort &&
        effortOptions.some((o) => o.value === selectedModelObj.default_effort)
          ? selectedModelObj.default_effort
          : effortOptions[0].value
      onChangeEffort(preferred)
    }
  }, [effortOptions, effort, selectedModelObj, onChangeEffort])

  // Base Context Window Token Breakdown (caches completed message tokens by ID; excludes composer draft)
  const baseContext = useMemo<BaseContextBreakdown>(() => {
    const systemTokens = 180 + estimateTokens(globalRules)
    const summaryTokens = estimateTokens(paperSummary)
    let historyTokens = 0
    for (const m of messages) {
      historyTokens += getCachedMessageTokens(m)
    }
    const selectionTokens = contextChip
      ? estimateTokens(contextChip.raw_tex) +
        estimateTokens(contextChip.surrounding_tex) +
        estimateTokens(contextChip.selected_text)
      : 0
    const marksTokens = checkedOpenMarks.reduce(
      (acc, m) => acc + estimateTokens(m.instruction) + estimateTokens(m.raw_tex) + 40,
      0,
    )
    const hasMatchingUsage = Boolean(providerUsage && providerUsage.provider_id === selectedProvider)
    const reportedContextUsed =
      hasMatchingUsage &&
      providerUsage?.context_used_tokens !== undefined &&
      providerUsage?.context_used_tokens !== null
        ? Math.max(0, providerUsage.context_used_tokens)
        : null
    const reportedTurnIn = hasMatchingUsage ? Math.max(0, providerUsage?.input_tokens || 0) : 0
    const limit =
      (hasMatchingUsage && providerUsage?.context_window) ||
      selectedModelObj?.context_window ||
      200000
    return {
      systemTokens,
      summaryTokens,
      historyTokens,
      selectionTokens,
      marksTokens,
      reportedContextUsed,
      reportedTurnIn,
      limit,
      messageCount: messages.length,
    }
  }, [
    globalRules,
    paperSummary,
    messages,
    contextChip,
    checkedOpenMarks,
    providerUsage,
    selectedProvider,
    selectedModelObj?.context_window,
  ])

  const openSummary = async () => {
    const res = await api.getSummary()
    setSummaryText(res.content)
    setShowSummaryModal(true)
  }

  const saveSummary = async () => {
    await api.saveSummary(summaryText)
    onSummarySaved(summaryText)
    setShowSummaryModal(false)
  }

  return (
    <div className="h-full flex flex-col bg-[var(--pw-bg-app)]">
      {/* Ultra-slim minimalist top strip */}
      <div className="h-11 shrink-0 bg-[var(--pw-bg-surface)] border-b border-[var(--pw-border)] px-3.5 flex items-center justify-between text-sm">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-[var(--pw-text-primary)]">Agent</span>
          {currentProvider && (
            <span
              className="inline-flex items-center gap-1.5 text-[12.5px] text-[var(--pw-text-muted)] truncate"
              title={currentProvider.status_message}
            >
              <span
                className={`w-2 h-2 rounded-full shrink-0 ${
                  currentProvider.authenticated
                    ? 'bg-emerald-500'
                    : currentProvider.available
                      ? 'bg-amber-500'
                      : 'bg-rose-500'
                }`}
              />
              <span className="truncate">{currentProvider.id}</span>
            </span>
          )}
        </div>

        <div className="flex items-center gap-1">
          {onChangePermissionMode && (
            <SelectMenu
              value={permissionMode}
              options={window.paperDesktop?.enableAccess ? DESKTOP_PERMISSION_OPTIONS : PERMISSION_MODE_OPTIONS}
              className={permissionMode === 'full-access' ? 'border-amber-500/70 bg-amber-500/10' : ''}
              onChange={(val) => onChangePermissionMode(val as PermissionMode)}
              maxLabelWidth="max-w-[78px]"
              title={window.paperDesktop?.enableAccess ? '切换权限审批策略（智能审批 / 严格沙盒 / Full access）' : '切换权限审批策略（智能审批 / 严格沙盒）'}
            />
          )}
          <button
            onClick={openSummary}
            className="p-1.5 rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
            title="配置 PAPER_SUMMARY.md（短会话自动注入摘要与符号表）"
          >
            <FileText className="w-4 h-4" />
          </button>
          <button
            onClick={onNewSession}
            className="p-1.5 rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
            title={t(lang, 'newSession')}
          >
            <Plus className="w-4 h-4" />
          </button>
        </div>
      </div>

      <PermissionApprovalStack requests={pendingPermissions} onReply={onReplyPermission} />

      {/* Auth hint banner only if selected provider is unauthenticated */}
      {currentProvider && !currentProvider.authenticated && (
        <div className="mx-3 mt-2.5 px-3 py-2 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-[12.5px] text-[var(--pw-text-secondary)] leading-5 flex items-center justify-between gap-2">
          <div className="flex items-start gap-2 min-w-0">
            <span className="w-2 h-2 rounded-full bg-amber-500 mt-1.5 shrink-0" />
            <span className="break-all">{currentProvider.status_message}</span>
          </div>
          <button
            type="button"
            onClick={onOpenProviderSettings}
            className="px-2.5 py-1 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-xs font-medium shrink-0"
          >
            去登录
          </button>
        </div>
      )}

      {/* Conversation Timeline */}
      <div className="relative min-h-0 flex-1">
        <div ref={timeline.viewport} data-testid="agent-timeline" className="h-full overflow-auto overscroll-contain text-sm">
          <div ref={timeline.content} className="px-3.5 py-4 space-y-4">
        {messages.length === 0 && (
          <div className="text-[var(--pw-text-secondary)] text-center py-14 px-4 space-y-2 leading-6">
            <p className="font-semibold text-[var(--pw-text-primary)] text-[15px]">单窗口论文改稿助手</p>
            <p className="text-[13px] text-[var(--pw-text-muted)] leading-6">
              划词点击「@Agent」或批量勾选 Marks 后发送；输入 <span className="font-mono px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]">/</span> 唤出 /check 核查或 /fix 修复，输入 <span className="font-mono px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]">@</span> 引用文件、章节或文献。
            </p>
          </div>
        )}

        {messages.map((m) => (
          <ChatMessageRow
            key={m.id}
            m={m}
            running={running}
            onOpenDiff={onOpenDiff}
            onJumpToLocation={onJumpToLocation}
            onConvertFindingToMark={onConvertFindingToMark}
            onEditAndResend={onEditAndResend}
            onRetryMessage={onRetryMessage}
            onPreviewImage={setPreviewImageUrl}
          />
        ))}
          </div>
        </div>
        {timeline.paused && (
          <button type="button" onClick={timeline.resume}
            className="absolute bottom-2 left-1/2 -translate-x-1/2 inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] text-xs shadow-md hover:bg-[var(--pw-bg-hover)]">
            <ArrowDown className="h-3.5 w-3.5" />回到最新
          </button>
        )}
      </div>

      <div className={pendingPermissions.length
        ? 'min-h-0 max-h-[32%] overflow-y-auto p-2 space-y-2 relative'
        : 'shrink-0 p-3 pt-1 space-y-2 relative'}>
        <MarksQueue
          marks={marks}
          activeMarkId={activeMarkId}
          onToggleMark={onToggleMark}
          onToggleAll={onToggleAllMarks}
          onEditInstruction={onEditMarkInstruction}
          onDeleteMark={onDeleteMark}
          onJumpToMark={onJumpToMark}
        />

        <AgentComposer
          key={draftKey}
          draftKey={draftKey}
          providers={providers}
          currentProvider={currentProvider}
          selectedProvider={selectedProvider}
          selectedModel={selectedModel}
          effort={effort}
          effortOptions={effortOptions}
          mode={mode}
          running={running}
          queuedMessages={queuedMessages}
          contextChip={contextChip}
          checkedOpenMarks={checkedOpenMarks}
          checkedMarkIds={checkedMarkIds}
          quota={quota}
          baseContext={baseContext}
          slashCommands={slashCommands}
          sourceFiles={sourceFiles}
          blocks={blocks}
          bibEntries={bibEntries}
          lang={lang}
          sendSignal={sendSignal}
          onChangeProvider={onChangeProvider}
          onChangeModel={onChangeModel}
          onChangeEffort={onChangeEffort}
          onChangeMode={onChangeMode}
          onClearContext={onClearContext}
          onNewSession={onNewSession}
          onSend={onSend}
          onSteer={onSteer}
          onEnqueue={onEnqueue}
          onEditQueued={onEditQueued}
          onRemoveQueued={onRemoveQueued}
          onSteerQueued={onSteerQueued}
          onUploadAttachment={onUploadAttachment}
          onPreviewImage={setPreviewImageUrl}
          onToast={onToast}
          onInterrupt={onInterrupt}
          onRefreshQuota={onRefreshQuota}
          onOpenProviderSettings={onOpenProviderSettings}
        />
      </div>

      {/* Image Attachment Lightbox Preview */}
      {previewImageUrl && (
        <div
          className="fixed inset-0 z-50 bg-black/70 backdrop-blur-[1px] flex items-center justify-center p-6"
          onClick={() => setPreviewImageUrl(null)}
        >
          <div className="relative max-w-[90vw] max-h-[88vh]" onClick={(e) => e.stopPropagation()}>
            <img
              src={previewImageUrl}
              alt="附件预览"
              className="max-w-[88vw] max-h-[84vh] rounded-xl shadow-2xl border border-white/15 bg-zinc-950 object-contain"
            />
            <button
              type="button"
              onClick={() => setPreviewImageUrl(null)}
              className="absolute -top-3 -right-3 w-8 h-8 rounded-full bg-zinc-900 text-white hover:bg-zinc-800 border border-white/20 flex items-center justify-center shadow-lg"
              title="关闭预览"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>
      )}

      {/* PAPER_SUMMARY.md Modal */}
      {showSummaryModal && (
        <div className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-center justify-center p-4">
          <div className="bg-[var(--pw-bg-elevated)] rounded-xl shadow-2xl border border-[var(--pw-border)] w-[540px] p-4 space-y-3 text-xs">
            <div className="flex items-center justify-between">
              <div className="font-semibold text-sm text-[var(--pw-text-primary)]">
                论文摘要与符号约定（PAPER_SUMMARY.md）
              </div>
              <button
                onClick={() => setShowSummaryModal(false)}
                className="text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <p className="text-[var(--pw-text-muted)]">
              每次新开短会话时自动注入（建议 300-500 字），填写研究主旨、会议风格与核心符号表，避免 Agent 通读全文消耗额度。
            </p>
            <textarea
              value={summaryText}
              onChange={(e) => setSummaryText(e.target.value)}
              rows={9}
              placeholder="例：目标会议 IEEE TCAD；向量加粗 \vect{x}，系统名 \sysname..."
              className="w-full rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] p-2.5 font-mono text-xs focus:outline-none focus:ring-2 focus:ring-[var(--pw-ring)]"
            />
            <div className="flex justify-end gap-2">
              <button
                onClick={() => setShowSummaryModal(false)}
                className="px-3 py-1.5 rounded-lg border border-[var(--pw-border)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]"
              >
                取消
              </button>
              <button
                onClick={saveSummary}
                className="px-3 py-1.5 rounded-lg bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] font-medium hover:opacity-90"
              >
                保存摘要
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
})
