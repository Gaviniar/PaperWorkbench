import { useEffect, useMemo, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  ArrowUp,
  AtSign,
  Bookmark,
  BookmarkPlus,
  BookOpen,
  Check,
  ChevronRight,
  FileCode2,
  FileText,
  Gauge,
  GitCompare,
  ListTree,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings,
  Square,
  Terminal,
  X,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import type {
  BibEntry,
  ChatMessageItem,
  CheckFinding,
  DocumentBlockView,
  MarkItem,
  PrecisionLevel,
  ProviderInfo,
  ProviderQuota,
  ProviderUsageSnapshot,
  SelectionContext,
  SlashCommandTemplate,
} from '../types'
import { estimateTokens, formatCompactTokens, formatResetCountdown } from '../utils/tokens'
import { AgyQuotaDetails, agyQuotaPill } from './AgyQuota'
import { MarksQueue } from './MarksQueue'
import { SelectMenu } from './ui/SelectMenu'

interface AgentPaneProps {
  providers: ProviderInfo[]
  selectedProvider: string
  selectedModel: string
  effort: string
  mode: 'edit' | 'ask'
  running: boolean
  messages: ChatMessageItem[]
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
  onClearContext: () => void
  onNewSession: () => void
  onSend: (prompt: string, markIds: number[]) => boolean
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

export function AgentPane({
  providers,
  selectedProvider,
  selectedModel,
  effort,
  mode,
  running,
  messages,
  contextChip,
  marks,
  activeMarkId,
  quota,
  providerUsage,
  slashCommands,
  globalRules,
  paperSummary,
  sourceFiles = [],
  blocks = [],
  bibEntries = [],
  lang,
  sendSignal = 0,
  onChangeProvider,
  onChangeModel,
  onChangeEffort,
  onChangeMode,
  onClearContext,
  onNewSession,
  onSend,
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
  const [input, setInput] = useState('')
  const [showSummaryModal, setShowSummaryModal] = useState(false)
  const [summaryText, setSummaryText] = useState('')
  const [slashIdx, setSlashIdx] = useState(0)
  const [mentionIdx, setMentionIdx] = useState(0)
  const [convertedFindingIds, setConvertedFindingIds] = useState<Record<string, boolean>>({})
  const [showContextCard, setShowContextCard] = useState(false)
  const [showQuotaCard, setShowQuotaCard] = useState(false)
  const [refreshingQuota, setRefreshingQuota] = useState(false)
  const scrollRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const currentProvider = providers.find((p) => p.id === selectedProvider) || providers[0]
  const selectedModelObj =
    currentProvider?.models.find((m) => m.id === selectedModel) || currentProvider?.models[0]

  const checkedOpenMarks = marks.filter((m) => m.status === 'open' && m.selected)
  const checkedMarkIds = checkedOpenMarks.map((m) => m.id)
  const canSend = !running && (Boolean(input.trim()) || checkedMarkIds.length > 0)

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
    return DEFAULT_EFFORTS
  }, [selectedModelObj])

  // Auto-align effort when switching to a model whose supported efforts differ
  useEffect(() => {
    if (!effortOptions.length) return
    if (!effortOptions.some((o) => o.value === effort)) {
      const preferred =
        selectedModelObj?.default_effort &&
        effortOptions.some((o) => o.value === selectedModelObj.default_effort)
          ? selectedModelObj.default_effort
          : effortOptions[0].value
      onChangeEffort(preferred)
    }
  }, [effortOptions, effort, selectedModelObj?.default_effort, onChangeEffort])

  useEffect(() => {
    scrollRef.current?.scrollTo?.({ top: scrollRef.current.scrollHeight, behavior: 'smooth' })
  }, [messages])

  // Allow global shortcut Ctrl+Enter to trigger send cleanly; preserve input when send fails
  const lastSignalRef = useRef(sendSignal)
  useEffect(() => {
    if (sendSignal !== lastSignalRef.current) {
      lastSignalRef.current = sendSignal
      if (canSend) {
        const sent = onSend(input.trim(), checkedMarkIds)
        if (sent) {
          setInput('')
        }
      }
    }
  }, [sendSignal, canSend, input, checkedMarkIds, onSend])

  // Slash command autocomplete matching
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

  // @ Reference Autocomplete Menu (.tex/.bib files, section headings, BibTeX entries)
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

  // Context Window Token Breakdown
  const contextBreakdown = useMemo(() => {
    const systemTokens = 180 + estimateTokens(globalRules)
    const summaryTokens = estimateTokens(paperSummary)
    const historyTokens = messages.reduce(
      (acc, m) => acc + estimateTokens(m.text) + estimateTokens(m.thoughts),
      0,
    )
    const selectionTokens = contextChip
      ? estimateTokens(contextChip.raw_tex) +
        estimateTokens(contextChip.surrounding_tex) +
        estimateTokens(contextChip.selected_text)
      : 0
    const marksTokens = checkedOpenMarks.reduce(
      (acc, m) => acc + estimateTokens(m.instruction) + estimateTokens(m.raw_tex) + 40,
      0,
    )
    const draftTokens = estimateTokens(input)
    const localTotal =
      systemTokens + summaryTokens + historyTokens + selectionTokens + marksTokens + draftTokens
    const reportedIn =
      providerUsage && providerUsage.provider_id === selectedProvider
        ? providerUsage.input_tokens
        : 0
    const effective = Math.max(localTotal, reportedIn + draftTokens)
    const limit =
      (providerUsage && providerUsage.provider_id === selectedProvider && providerUsage.context_window) ||
      selectedModelObj?.context_window ||
      200000
    const pct = Math.min(100, (effective / Math.max(1, limit)) * 100)
    return {
      systemTokens,
      summaryTokens,
      historyTokens,
      selectionTokens,
      marksTokens,
      draftTokens,
      reportedIn,
      effective,
      limit,
      pct,
    }
  }, [
    globalRules,
    paperSummary,
    messages,
    contextChip,
    checkedOpenMarks,
    input,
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

  const handleSubmit = () => {
    const trimmed = input.trim()
    if (!canSend) return
    const sent = onSend(trimmed, checkedMarkIds)
    if (sent) {
      setInput('')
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

  const providerOptions = providers.map((p) => ({
    value: p.id,
    label: p.id === 'codex' ? 'Codex' : p.id === 'agy' ? 'Antigravity' : '自定义 API',
    description: p.status_message,
    dotClass: p.authenticated ? 'bg-emerald-500' : p.available ? 'bg-amber-500' : 'bg-rose-500',
  }))

  const modelOptions = (currentProvider?.models?.length
    ? currentProvider.models
    : [{ id: '', label: '默认模型', description: '', supported_efforts: [], context_window: 200000 }]
  ).map((m) => ({
    value: m.id,
    label: m.label,
    description: m.description,
  }))

  // Compact Quota Pill formatting & alert level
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
      <div ref={scrollRef} className="flex-1 overflow-auto px-3.5 py-4 space-y-4 text-sm">
        {messages.length === 0 && (
          <div className="text-[var(--pw-text-secondary)] text-center py-14 px-4 space-y-2 leading-6">
            <p className="font-semibold text-[var(--pw-text-primary)] text-[15px]">单窗口论文改稿助手</p>
            <p className="text-[13px] text-[var(--pw-text-muted)] leading-6">
              划词点击「@Agent」或批量勾选 Marks 后发送；输入 <span className="font-mono px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]">/</span> 唤出 /check 核查或 /fix 修复，输入 <span className="font-mono px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]">@</span> 引用文件、章节或文献。
            </p>
          </div>
        )}

        {messages.map((m) => {
          if (m.role === 'user') {
            return (
              <div key={m.id} className="flex flex-col items-end gap-1.5">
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
                <div className="max-w-[90%] rounded-2xl rounded-tr-sm bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] px-3.5 py-2.5 text-sm text-[var(--pw-text-primary)] whitespace-pre-wrap leading-relaxed">
                  {m.text}
                </div>
              </div>
            )
          }

          return (
            <div key={m.id} className="space-y-2 pr-1">
              {m.thoughts && (
                <details className="group text-[12.5px] text-[var(--pw-text-muted)]">
                  <summary className="list-none cursor-pointer select-none inline-flex items-center gap-1 hover:text-[var(--pw-text-primary)]">
                    <ChevronRight className="w-3.5 h-3.5 transition-transform group-open:rotate-90" />
                    <span>思考过程（{m.thoughts.length} 字）</span>
                  </summary>
                  <div className="mt-1.5 pl-3 border-l border-[var(--pw-border)] whitespace-pre-wrap max-h-40 overflow-auto text-[12.5px] leading-relaxed">
                    {m.thoughts}
                  </div>
                </details>
              )}

              {m.tools && m.tools.length > 0 && (
                <div className="space-y-1">
                  {m.tools.map((tl, idx) => (
                    <div
                      key={idx}
                      className="flex items-center gap-2 px-2.5 py-1.5 rounded-md bg-[var(--pw-bg-subtle)]/70 border border-[var(--pw-border)]/70 text-[12.5px] text-[var(--pw-text-secondary)]"
                    >
                      <span
                        className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                          tl.status === 'error'
                            ? 'bg-rose-500'
                            : tl.status
                              ? 'bg-emerald-500'
                              : 'bg-zinc-400 animate-pulse'
                        }`}
                      />
                      <span className="font-mono text-xs text-[var(--pw-text-primary)] shrink-0">
                        {tl.name}
                      </span>
                      {tl.detail && (
                        <span className="truncate text-[var(--pw-text-muted)] flex-1">{tl.detail}</span>
                      )}
                      {tl.status && (
                        <span className="font-mono text-xs text-[var(--pw-text-muted)] shrink-0">
                          {tl.status}
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              )}

              <div className="pw-markdown text-sm text-[var(--pw-text-primary)]">
                {m.text ? (
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>
                    {m.text.replace(/```pw-check-findings[\s\S]*?```/gi, '').trim()}
                  </ReactMarkdown>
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
                          m.diffSummary.build_status === 'ok' ? 'bg-emerald-500' : 'bg-rose-500'
                        }`}
                        title={
                          m.diffSummary.build_status === 'ok'
                            ? 'Staging 编译通过'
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
                            <span className="text-emerald-600 dark:text-emerald-400">
                              +{item.added}
                            </span>
                          )}
                          {item.removed !== undefined && (
                            <span className="text-rose-600 dark:text-rose-400">
                              -{item.removed}
                            </span>
                          )}
                        </span>
                      ),
                    )}
                  </div>
                </button>
              )}
            </div>
          )
        })}
      </div>

      {/* Collapsible Batch Marks Queue + Slash Autocomplete + Floating Island Composer + Bottom Telemetry Bar */}
      <div className="shrink-0 p-3 pt-1 space-y-2 relative">
        <MarksQueue
          marks={marks}
          activeMarkId={activeMarkId}
          onToggleMark={onToggleMark}
          onToggleAll={onToggleAllMarks}
          onEditInstruction={onEditMarkInstruction}
          onDeleteMark={onDeleteMark}
          onJumpToMark={onJumpToMark}
        />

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

        {/* Floating Island Composer */}
        <div className="rounded-2xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] shadow-sm focus-within:border-[var(--pw-border-strong)] transition-colors">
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
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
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
                handleSubmit()
              }
            }}
            rows={3}
            placeholder={
              checkedOpenMarks.length > 0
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
                title="切换 Agent Provider"
              />
              <SelectMenu
                value={selectedModel}
                options={modelOptions}
                onChange={onChangeModel}
                side="top"
                maxLabelWidth="max-w-[110px]"
                title="切换实时模型"
              />
              <SelectMenu
                value={effort}
                options={effortOptions}
                onChange={onChangeEffort}
                side="top"
                maxLabelWidth="max-w-[84px]"
                title="模型推理强度（随当前模型动态适配）"
              />
            </div>

            <div className="flex items-center gap-1.5 ml-auto">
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
                <button
                  type="button"
                  onClick={onInterrupt}
                  className="w-8 h-8 rounded-full bg-rose-600 text-white hover:bg-rose-700 flex items-center justify-center shrink-0 transition-colors"
                  title="停止执行"
                >
                  <Square className="w-3.5 h-3.5 fill-current" />
                </button>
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
          {/* Context Window Meter Trigger */}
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

          {/* Live Quota Telemetry Capsule */}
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

          {/* Popover: Context Breakdown Card */}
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
                    <span>本会话历史消息 ({messages.length})</span>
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
                  {contextBreakdown.reportedIn > 0 && (
                    <div className="flex justify-between pt-1 border-t border-[var(--pw-border)]/70 text-[var(--pw-text-primary)]">
                      <span>Provider 上轮实测输入</span>
                      <span className="font-mono">{formatCompactTokens(contextBreakdown.reportedIn)}</span>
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

          {/* Popover: Live Provider Quota Card */}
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
      </div>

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
}
