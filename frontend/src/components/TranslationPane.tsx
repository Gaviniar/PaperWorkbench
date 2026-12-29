import { useEffect, useMemo, useRef, useState } from 'react'
import katex from 'katex'
import {
  AlertTriangle,
  BookmarkPlus,
  BookOpen,
  ChevronDown,
  Code2,
  Eye,
  Languages,
  Link2,
  Lock,
  MessageSquare,
  RefreshCw,
  Sparkles,
  Unlink2,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import type {
  AppearanceSettings,
  BibEntry,
  DocumentBlockView,
  MarkDraft,
  MarkItem,
  RenderedSegment,
  SelectionContext,
} from '../types'

export type BilingualMode = 'zh' | 'click' | 'stacked'

interface TranslationPaneProps {
  blocks: DocumentBlockView[]
  macros: Record<string, string>
  bibMap?: Record<string, BibEntry>
  activeBlockId: string
  marks: MarkItem[]
  activeMarkId: number | null
  translating: boolean
  translationConfigured: boolean
  appearance?: AppearanceSettings
  autoViewportLazy?: boolean
  autoCloudEnabled?: boolean
  scrollSyncLocked?: boolean
  lang?: UiLanguage
  onToggleAutoViewportLazy?: (next: boolean) => void
  onChangeFontSize?: (size: number) => void
  onToggleScrollSync?: () => void
  onVisibleBlockScroll?: (blk: DocumentBlockView) => void
  onBlockClick: (blk: DocumentBlockView) => void
  onTranslateBlocks: (blockIds: string[], force?: boolean) => Promise<void>
  onSelectForAgent: (ctx: SelectionContext, mode: 'edit' | 'ask') => void
  onLockMcpSelection: (ctx: SelectionContext) => void
  onRequestMark: (draft: MarkDraft) => void
  onClickMarkBadge: (mark: MarkItem) => void
}

function renderKatexHtml(expr: string, macros: Record<string, string>, displayMode: boolean): string {
  try {
    return katex.renderToString(expr, {
      displayMode,
      throwOnError: false,
      strict: 'ignore',
      macros: { ...macros },
    })
  } catch {
    return expr
  }
}

function SegmentRenderer({
  segments,
  macros,
  onCiteHover,
  onCiteLeave,
}: {
  segments: RenderedSegment[]
  macros: Record<string, string>
  onCiteHover?: (keys: string[], rect: DOMRect) => void
  onCiteLeave?: () => void
}) {
  return (
    <>
      {segments.map((seg, idx) => {
        if (seg.kind === 'text') {
          return <span key={idx}>{seg.value}</span>
        }
        if (seg.kind === 'math') {
          const html = renderKatexHtml(seg.value, macros, false)
          return (
            <span
              key={idx}
              className="mx-0.5 inline-block align-baseline"
              dangerouslySetInnerHTML={{ __html: html }}
            />
          )
        }
        if (seg.kind === 'cite') {
          const keys = seg.value
            .split(',')
            .map((k) => k.trim())
            .filter(Boolean)
          return (
            <span
              key={idx}
              onMouseEnter={(e) => onCiteHover?.(keys, e.currentTarget.getBoundingClientRect())}
              onMouseLeave={() => onCiteLeave?.()}
              className="mx-0.5 px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] hover:border-[var(--pw-border-strong)] border border-[var(--pw-border)] font-mono text-xs align-baseline cursor-help transition-colors"
            >
              [{seg.value}]
            </span>
          )
        }
        if (seg.kind === 'ref') {
          return (
            <span
              key={idx}
              title={seg.raw}
              className="mx-0.5 px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)] border border-[var(--pw-border)] font-mono text-xs align-baseline"
            >
              §{seg.value}
            </span>
          )
        }
        return (
          <span
            key={idx}
            title={seg.raw}
            className="mx-0.5 font-medium tracking-wide text-[var(--pw-text-primary)]"
          >
            {seg.value}
          </span>
        )
      })}
    </>
  )
}

export function TranslationPane({
  blocks,
  macros,
  bibMap = {},
  activeBlockId,
  marks,
  activeMarkId,
  translating,
  translationConfigured,
  appearance,
  autoViewportLazy = false,
  autoCloudEnabled = true,
  scrollSyncLocked = false,
  lang = 'zh',
  onToggleAutoViewportLazy,
  onChangeFontSize,
  onToggleScrollSync,
  onVisibleBlockScroll,
  onBlockClick,
  onTranslateBlocks,
  onSelectForAgent,
  onLockMcpSelection,
  onRequestMark,
  onClickMarkBadge,
}: TranslationPaneProps) {
  const scrollContainerRef = useRef<HTMLDivElement>(null)
  const blockRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const [bilingualMode, setBilingualMode] = useState<BilingualMode>('click')
  const [expandedBlockIds, setExpandedBlockIds] = useState<Record<string, boolean>>({})
  const [citeHover, setCiteHover] = useState<{ keys: string[]; x: number; y: number } | null>(null)
  const [localAutoLazy, setLocalAutoLazy] = useState(autoViewportLazy)
  const [floating, setFloating] = useState<{ x: number; y: number; context: SelectionContext } | null>(
    null,
  )

  const inFlightIdsRef = useRef<Set<string>>(new Set())
  const queuedIdsRef = useRef<Set<string>>(new Set())
  const debounceTimerRef = useRef<number | null>(null)
  const programmaticScrollUntilRef = useRef<number>(0)
  const syncScrollTimerRef = useRef<number | null>(null)

  useEffect(() => {
    setLocalAutoLazy(autoViewportLazy)
  }, [autoViewportLazy])

  const autoLazyTranslate = onToggleAutoViewportLazy ? autoViewportLazy : localAutoLazy
  const toggleAutoLazy = () => {
    const next = !autoLazyTranslate
    if (onToggleAutoViewportLazy) onToggleAutoViewportLazy(next)
    else setLocalAutoLazy(next)
  }

  useEffect(() => {
    if (!activeBlockId) return
    const el = blockRefs.current.get(activeBlockId)
    if (el) {
      programmaticScrollUntilRef.current = Date.now() + 700
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
  }, [activeBlockId])

  useEffect(() => {
    for (const blk of blocks) {
      if (blk.translation_status !== 'pending') {
        inFlightIdsRef.current.delete(blk.block_id)
      }
    }
  }, [blocks])

  const pendingBlockMap = useMemo(() => {
    const map = new Map<string, DocumentBlockView>()
    for (const b of blocks) {
      if (b.translatable && b.translation_status === 'pending') {
        map.set(b.block_id, b)
      }
    }
    return map
  }, [blocks])

  // Map active marks to blocks (by block_id or overlapping file + line range)
  const marksByBlockId = useMemo(() => {
    const active = marks.filter((m) => m.status === 'open' || m.status === 'in_review')
    const map = new Map<string, MarkItem[]>()
    for (const m of active) {
      let targetId = m.block_id
      if (!targetId) {
        const hit = blocks.find(
          (b) => b.file === m.file && b.start_line <= m.end_line && b.end_line >= m.start_line,
        )
        if (hit) targetId = hit.block_id
      }
      if (targetId) {
        const list = map.get(targetId) || []
        list.push(m)
        map.set(targetId, list)
      }
    }
    return map
  }, [marks, blocks])

  useEffect(() => {
    if (!autoLazyTranslate || !autoCloudEnabled || !translationConfigured || !scrollContainerRef.current) return

    const flushQueue = () => {
      const batch = Array.from(queuedIdsRef.current).filter(
        (id) => pendingBlockMap.has(id) && !inFlightIdsRef.current.has(id),
      )
      queuedIdsRef.current.clear()
      if (batch.length === 0) return
      batch.forEach((id) => inFlightIdsRef.current.add(id))
      onTranslateBlocks(batch, false).catch(() => {
        batch.forEach((id) => inFlightIdsRef.current.delete(id))
      })
    }

    const io = new IntersectionObserver(
      (entries) => {
        let added = false
        for (const entry of entries) {
          if (!entry.isIntersecting) continue
          const bid = (entry.target as HTMLElement).dataset.blockId
          if (bid && pendingBlockMap.has(bid) && !inFlightIdsRef.current.has(bid)) {
            queuedIdsRef.current.add(bid)
            added = true
          }
        }
        if (added) {
          if (debounceTimerRef.current !== null) window.clearTimeout(debounceTimerRef.current)
          debounceTimerRef.current = window.setTimeout(flushQueue, 380)
        }
      },
      {
        root: scrollContainerRef.current,
        rootMargin: '120px 0px',
        threshold: 0.05,
      },
    )

    blockRefs.current.forEach((el, bid) => {
      if (pendingBlockMap.has(bid)) io.observe(el)
    })

    return () => {
      io.disconnect()
      if (debounceTimerRef.current !== null) window.clearTimeout(debounceTimerRef.current)
    }
  }, [autoLazyTranslate, autoCloudEnabled, translationConfigured, pendingBlockMap, onTranslateBlocks])

  const cachedCount = useMemo(
    () => blocks.filter((b) => b.translation_status === 'cached' || b.translation_status === 'warning').length,
    [blocks],
  )
  const totalTranslatable = useMemo(() => blocks.filter((b) => b.translatable).length, [blocks])

  const buildBlockContext = (blk: DocumentBlockView, selectedText: string): SelectionContext => {
    const idx = blocks.findIndex((b) => b.block_id === blk.block_id)
    const neighbors = [blocks[idx - 1], blk, blocks[idx + 1]].filter(
      (b): b is DocumentBlockView => Boolean(b && b.file === blk.file),
    )
    const isBlockEnv = ['equation', 'figure', 'table', 'heading', 'title', 'opaque'].includes(blk.kind)
    return {
      source: 'translation',
      file: blk.file,
      start_line: blk.start_line,
      end_line: blk.end_line,
      block_id: blk.block_id,
      selected_text: selectedText || blk.translated_text || blk.skeleton_text,
      raw_tex: blk.raw_tex,
      surrounding_tex: neighbors.map((n) => n.raw_tex).join('\n\n'),
      confidence: isBlockEnv && !selectedText ? 'block' : 'exact',
      confidence_reason: isBlockEnv && !selectedText ? `整块锚定 (${blk.kind})` : '译文块直接对应 LaTeX 源码行号',
    }
  }

  const handleMouseUpOnBlock = (blk: DocumentBlockView) => {
    const sel = window.getSelection()
    if (!sel || sel.isCollapsed) {
      setFloating(null)
      return
    }
    const text = sel.toString().trim()
    if (text.length < 2) {
      setFloating(null)
      return
    }
    const range = sel.getRangeAt(0)
    const rect = range.getBoundingClientRect()
    setFloating({
      x: Math.min(window.innerWidth - 400, Math.max(12, rect.left)),
      y: Math.max(54, rect.top - 46),
      context: buildBlockContext(blk, text),
    })
  }

  const openBlockMark = (blk: DocumentBlockView, e: React.MouseEvent) => {
    e.stopPropagation()
    const isBlockEnv = ['equation', 'figure', 'table', 'heading', 'title', 'opaque'].includes(blk.kind)
    onRequestMark({
      source: 'block',
      file: blk.file,
      start_line: blk.start_line,
      end_line: blk.end_line,
      block_id: blk.block_id,
      selected_text: (blk.translated_text || blk.skeleton_text || `[${blk.kind}]`).slice(0, 80),
      raw_tex: blk.raw_tex,
      confidence: isBlockEnv ? 'block' : 'exact',
      confidence_reason: `整块锚定 (${blk.kind})`,
      anchorX: e.clientX - 160,
      anchorY: e.clientY + 12,
    })
  }

  const readingFontSize = appearance?.translation_font_size ?? 17
  const readingLineHeight = appearance?.translation_line_height ?? 1.85

  return (
    <div className="h-full flex flex-col bg-[var(--pw-bg-surface)] relative">
      {/* Slim minimalist sub-header */}
      <div className="h-11 shrink-0 bg-[var(--pw-bg-surface)] border-b border-[var(--pw-border)] px-3.5 flex items-center justify-between gap-2 text-sm">
        <div className="flex items-center gap-2">
          <span className="font-semibold text-[var(--pw-text-primary)]">{t(lang, 'translationPaneTitle')}</span>
          <span className="text-[12.5px] font-mono text-[var(--pw-text-muted)]">
            {cachedCount}/{totalTranslatable}
          </span>
          {onChangeFontSize && (
            <div className="inline-flex items-center rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] px-1 py-0.5 text-[12.5px]">
              <button
                type="button"
                onClick={() => onChangeFontSize(Math.max(14, readingFontSize - 1))}
                disabled={readingFontSize <= 14}
                className="px-2 py-0.5 rounded-full hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] disabled:opacity-35 font-medium"
                title="缩小阅读字号 (14–22px)"
              >
                A-
              </button>
              <span className="px-1.5 font-mono text-xs text-[var(--pw-text-muted)] select-none">
                {readingFontSize}px
              </span>
              <button
                type="button"
                onClick={() => onChangeFontSize(Math.min(22, readingFontSize + 1))}
                disabled={readingFontSize >= 22}
                className="px-2 py-0.5 rounded-full hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] disabled:opacity-35 font-medium"
                title="放大阅读字号 (14–22px)"
              >
                A+
              </button>
            </div>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          {onToggleScrollSync && (
            <button
              type="button"
              onClick={onToggleScrollSync}
              className={`inline-flex items-center gap-1.5 px-2.5 h-8 rounded-full border text-[13px] font-medium transition-colors ${
                scrollSyncLocked
                  ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
                  : 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]'
              }`}
              title="双向同步滚动锁：开启后 PDF 与译文栏滚动自动联动定位"
            >
              {scrollSyncLocked ? <Link2 className="w-4 h-4" /> : <Unlink2 className="w-4 h-4" />}
              <span>{t(lang, 'syncScroll')}</span>
            </button>
          )}

          <button
            type="button"
            disabled={!translationConfigured || !autoCloudEnabled}
            onClick={toggleAutoLazy}
            className={`inline-flex items-center gap-1.5 px-2.5 h-8 rounded-full border text-[13px] font-medium transition-colors disabled:opacity-40 ${
              autoLazyTranslate && autoCloudEnabled
                ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
                : 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]'
            }`}
            title={
              !autoCloudEnabled
                ? '已在「设置 → 同步翻译与隐私」关闭自动云端翻译总开关'
                : '开启后，滚动进入可视区的未缓存段落将自动触发增量翻译'
            }
          >
            <Eye className="w-4 h-4" />
            <span>{t(lang, 'autoViewportTranslate')}</span>
          </button>

          {/* 3-Mode Bilingual Display Switcher */}
          <div className="inline-flex bg-[var(--pw-bg-subtle)] p-0.5 rounded-full border border-[var(--pw-border)] text-[12.5px]">
            {(
              [
                { id: 'zh', label: t(lang, 'bilingualZhOnly') },
                { id: 'click', label: t(lang, 'bilingualClickSource') },
                { id: 'stacked', label: t(lang, 'bilingualStacked') },
              ] as const
            ).map((opt) => (
              <button
                key={opt.id}
                type="button"
                onClick={() => setBilingualMode(opt.id)}
                className={`px-2.5 py-1 rounded-full font-medium transition-colors ${
                  bilingualMode === opt.id
                    ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                    : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Continuous de-carded scholarly paper reading canvas */}
      <div
        ref={scrollContainerRef}
        className="flex-1 overflow-auto px-6 py-8"
        onScroll={() => {
          if (floating) setFloating(null)
          if (citeHover) setCiteHover(null)
          if (scrollSyncLocked && onVisibleBlockScroll && Date.now() > programmaticScrollUntilRef.current) {
            if (syncScrollTimerRef.current !== null) window.clearTimeout(syncScrollTimerRef.current)
            syncScrollTimerRef.current = window.setTimeout(() => {
              const container = scrollContainerRef.current
              if (!container) return
              const cRect = container.getBoundingClientRect()
              const targetY = cRect.top + 90
              let bestBlk: DocumentBlockView | null = null
              let bestDist = Infinity
              for (const b of blocks) {
                const el = blockRefs.current.get(b.block_id)
                if (!el) continue
                const r = el.getBoundingClientRect()
                const d = Math.abs(r.top - targetY)
                if (d < bestDist) {
                  bestDist = d
                  bestBlk = b
                }
              }
              if (bestBlk) onVisibleBlockScroll(bestBlk)
            }, 220)
          }
        }}
      >
        <article
          className={`pw-paper-prose max-w-[74ch] mx-auto space-y-4 ${
            appearance?.translation_font === 'serif' ? 'pw-font-serif' : ''
          }`}
        >
          {blocks.length === 0 && (
            <div className="text-center text-[var(--pw-text-muted)] text-sm py-20">
              暂无解析内容，请确认主 `.tex` 文件是否包含正文。
            </div>
          )}

          {blocks.map((blk) => {
            const isActive = blk.block_id === activeBlockId
            const blockMarks = marksByBlockId.get(blk.block_id) || []
            const hasMarks = blockMarks.length > 0
            const isHeading = blk.kind === 'heading' || blk.kind === 'title'
            const isFloat = blk.kind === 'figure' || blk.kind === 'table'
            const isAlgoOrCode = blk.kind === 'algorithm' || blk.kind === 'code'
            const isAbstract = blk.kind === 'abstract'
            const isTheorem = blk.kind === 'theorem'
            const isProof = blk.kind === 'proof'
            const isListItem = blk.kind === 'list_item'
            const isKeywords = blk.kind === 'keywords'

            // Restrained inline #N mark badges for blocks that have active marks
            const markBadgesRow = hasMarks ? (
              <div className="flex items-center gap-1.5 mb-1.5">
                {blockMarks.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation()
                      onClickMarkBadge(m)
                    }}
                    title={`#${m.mark_no} · ${m.instruction}${m.anchor_stale ? '（原文已变更）' : ''}`}
                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-mono text-xs border transition-colors ${
                      m.id === activeMarkId
                        ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
                        : 'bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)] border-[var(--pw-border)] hover:border-[var(--pw-border-strong)] hover:text-[var(--pw-text-primary)]'
                    }`}
                  >
                    <span
                      className={`w-1.5 h-1.5 rounded-full ${
                        m.anchor_stale
                          ? 'bg-amber-500'
                          : m.status === 'in_review'
                            ? 'bg-amber-400'
                            : m.selected
                              ? 'bg-emerald-500'
                              : 'bg-zinc-400'
                      }`}
                    />
                    <span>#{m.mark_no}</span>
                  </button>
                ))}
              </div>
            ) : null

            // Hover-only subtle margin action pill (includes one-click + Mark for every block!)
            const hoverPill = (
              <div className="opacity-0 group-hover:opacity-100 transition-opacity duration-150 absolute -top-3.5 right-1 z-10 inline-flex items-center gap-1.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] px-2.5 py-1 shadow-sm text-xs text-[var(--pw-text-secondary)]">
                <span className="font-mono text-xs text-[var(--pw-text-muted)] pr-1.5 border-r border-[var(--pw-border)]">
                  {blk.file}:{blk.start_line}-{blk.end_line}
                </span>
                <button
                  type="button"
                  onClick={(e) => openBlockMark(blk, e)}
                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] font-medium"
                  title="一键锚定此块并添加批注"
                >
                  <BookmarkPlus className="w-3.5 h-3.5" />
                  <span>+ Mark</span>
                </button>
                {blk.translatable && (
                  <button
                    onClick={(e) => {
                      e.stopPropagation()
                      onTranslateBlocks([blk.block_id], true)
                    }}
                    className="p-1 rounded hover:bg-[var(--pw-bg-hover)] hover:text-[var(--pw-text-primary)]"
                    title="重新翻译此段"
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                  </button>
                )}
                <button
                  onClick={(e) => {
                    e.stopPropagation()
                    onSelectForAgent(buildBlockContext(blk, ''), 'edit')
                  }}
                  className="px-1.5 py-0.5 rounded-full hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] font-medium"
                >
                  @Agent
                </button>
                <button
                  onClick={(e) => {
                    e.stopPropagation()
                    onLockMcpSelection(buildBlockContext(blk, ''))
                  }}
                  className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
                  title="锁定此段为 MCP 选区"
                >
                  <Lock className="w-3.5 h-3.5" />
                </button>
              </div>
            )

            if (isKeywords) {
              return (
                <div
                  key={blk.block_id}
                  data-block-id={blk.block_id}
                  ref={(el) => {
                    if (el) blockRefs.current.set(blk.block_id, el)
                    else blockRefs.current.delete(blk.block_id)
                  }}
                  onClick={() => onBlockClick(blk)}
                  className="group relative py-2.5 px-3.5 rounded-lg bg-[var(--pw-bg-subtle)]/70 border border-[var(--pw-border)] text-sm text-[var(--pw-text-secondary)] cursor-pointer leading-relaxed"
                >
                  {hoverPill}
                  {markBadgesRow}
                  <span className="font-semibold text-[var(--pw-text-primary)] mr-2">Keywords:</span>
                  <span className="text-[var(--pw-text-primary)]">{blk.skeleton_text}</span>
                </div>
              )
            }

            if (blk.kind === 'equation' && blk.math_content) {
              const html = renderKatexHtml(blk.math_content, macros, true)
              return (
                <div
                  key={blk.block_id}
                  data-block-id={blk.block_id}
                  ref={(el) => {
                    if (el) blockRefs.current.set(blk.block_id, el)
                    else blockRefs.current.delete(blk.block_id)
                  }}
                  onClick={() => onBlockClick(blk)}
                  onMouseUp={() => handleMouseUpOnBlock(blk)}
                  className={`group relative py-4 px-3 my-2 rounded-lg transition-colors cursor-pointer ${
                    hasMarks || isTheorem || isProof
                      ? 'border-l-2 border-[var(--pw-border-strong)] pl-4'
                      : ''
                  } ${isTheorem ? 'bg-[var(--pw-bg-subtle)]/45' : ''} ${
                    isActive ? 'bg-[var(--pw-bg-subtle)]' : 'hover:bg-[var(--pw-bg-subtle)]/60'
                  }`}
                >
                  {hoverPill}
                  {markBadgesRow}
                  <div className="flex items-center justify-between gap-4">
                    <div
                      className="flex-1 overflow-x-auto text-center text-[var(--pw-text-primary)]"
                      dangerouslySetInnerHTML={{ __html: html }}
                    />
                    {blk.label && (
                      <span className="shrink-0 font-mono text-xs text-[var(--pw-text-muted)]">
                        ({blk.label})
                      </span>
                    )}
                  </div>
                </div>
              )
            }

            if (blk.kind === 'opaque') {
              return (
                <div
                  key={blk.block_id}
                  data-block-id={blk.block_id}
                  onClick={() => onBlockClick(blk)}
                  className="group relative py-2 px-3 rounded border-l-2 border-[var(--pw-border-strong)] bg-[var(--pw-bg-subtle)]/60 text-xs font-mono text-[var(--pw-text-secondary)] cursor-pointer"
                >
                  {hoverPill}
                  {markBadgesRow}
                  <span>[LaTeX 环境 · {blk.file}:{blk.start_line}-{blk.end_line}]</span>
                </div>
              )
            }

            const bodyFontSizePx =
              isAbstract || isFloat || isAlgoOrCode ? Math.max(15, Math.min(16, readingFontSize - 1)) : readingFontSize
            const bodyTextStyle =
              !isHeading && blk.kind !== 'title'
                ? {
                    fontSize: `${isAbstract || isFloat || isAlgoOrCode ? 16 : bodyFontSizePx}px`,
                    lineHeight: readingLineHeight,
                  }
                : undefined

            const headingClass =
              blk.kind === 'title'
                ? 'text-[25px] font-bold text-[var(--pw-text-primary)] leading-snug tracking-tight pb-3 border-b border-[var(--pw-border)] mb-2'
                : isHeading
                  ? blk.level <= 1
                    ? 'text-[20px] font-semibold text-[var(--pw-text-primary)] pt-5 pb-1 tracking-tight'
                    : blk.level === 2
                      ? 'text-[17.5px] font-semibold text-[var(--pw-text-primary)] pt-3.5'
                      : 'text-[16px] font-semibold text-[var(--pw-text-primary)] pt-2.5'
                  : 'text-[var(--pw-text-primary)]'

            const fallbackSourceSegments =
              blk.source_segments && blk.source_segments.length > 0 ? blk.source_segments : null

            return (
              <div
                key={blk.block_id}
                data-block-id={blk.block_id}
                ref={(el) => {
                  if (el) blockRefs.current.set(blk.block_id, el)
                  else blockRefs.current.delete(blk.block_id)
                }}
                onClick={() => onBlockClick(blk)}
                onMouseUp={() => handleMouseUpOnBlock(blk)}
                className={`group relative rounded-md px-3.5 py-2.5 -mx-3.5 transition-colors cursor-pointer ${
                  isActive ? 'bg-[var(--pw-bg-subtle)]' : 'hover:bg-[var(--pw-bg-subtle)]/55'
                } ${
                  isTheorem
                    ? 'border-l-2 border-[var(--pw-text-primary)]/70 bg-[var(--pw-bg-subtle)]/45 pl-4 my-3'
                    : isProof
                      ? 'border-l-2 border-[var(--pw-border-strong)] pl-4 my-2'
                      : hasMarks && !isAbstract
                        ? 'border-l-2 border-[var(--pw-border-strong)] pl-4'
                        : ''
                } ${isAbstract ? 'border-l-2 border-[var(--pw-border-strong)] pl-4 my-4' : ''} ${
                  isFloat || isAlgoOrCode ? 'border-y border-[var(--pw-border)] py-3.5 my-4' : ''
                } ${isListItem ? 'pl-5' : ''}`}
              >
                {hoverPill}
                {markBadgesRow}

                {isAbstract && !blk.env_title && (
                  <div className="text-[12.5px] uppercase tracking-widest font-semibold text-[var(--pw-text-secondary)] mb-1.5">
                    Abstract · 摘要
                  </div>
                )}

                {blk.env_title && (
                  <div className="text-[13px] font-semibold text-[var(--pw-text-primary)] mb-1.5 flex items-center gap-2">
                    <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-md bg-[var(--pw-bg-surface)] border border-[var(--pw-border-strong)]">
                      {isAlgoOrCode && <Code2 className="w-3.5 h-3.5 text-[var(--pw-text-secondary)]" />}
                      <span>{blk.env_title}</span>
                    </span>
                    {blk.label && (
                      <span className="font-mono text-xs font-normal text-[var(--pw-text-muted)]">
                        ({blk.label})
                      </span>
                    )}
                  </div>
                )}

                {isFloat && (
                  <div className="text-[12.5px] uppercase tracking-wider font-mono text-[var(--pw-text-secondary)] mb-1.5">
                    {blk.kind} {blk.label ? `(${blk.label})` : ''}
                  </div>
                )}

                {bilingualMode === 'stacked' && blk.skeleton_text && blk.translated_segments.length > 0 && (
                  <div
                    style={{ fontSize: `${Math.max(13, readingFontSize - 2)}px`, lineHeight: 1.65 }}
                    className="mb-2 text-[var(--pw-text-secondary)] font-normal"
                  >
                    {fallbackSourceSegments ? (
                      <SegmentRenderer
                        segments={fallbackSourceSegments}
                        macros={macros}
                        onCiteHover={(keys, rect) =>
                          setCiteHover({
                            keys,
                            x: Math.min(window.innerWidth - 360, Math.max(12, rect.left)),
                            y: rect.bottom + 8,
                          })
                        }
                        onCiteLeave={() => setCiteHover(null)}
                      />
                    ) : (
                      blk.skeleton_text
                    )}
                  </div>
                )}

                {blk.translated_segments.length > 0 ? (
                  <div style={bodyTextStyle} className={`${headingClass} flex items-baseline gap-2`}>
                    {isListItem && (
                      <span className="text-[var(--pw-text-muted)] select-none shrink-0">•</span>
                    )}
                    <div className="min-w-0 flex-1">
                      <SegmentRenderer
                        segments={blk.translated_segments}
                        macros={macros}
                        onCiteHover={(keys, rect) =>
                          setCiteHover({
                            keys,
                            x: Math.min(window.innerWidth - 360, Math.max(12, rect.left)),
                            y: rect.bottom + 8,
                          })
                        }
                        onCiteLeave={() => setCiteHover(null)}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    <div style={bodyTextStyle} className={`${headingClass} flex items-baseline gap-2`}>
                      {isListItem && (
                        <span className="text-[var(--pw-text-muted)] select-none shrink-0">•</span>
                      )}
                      <div className="min-w-0 flex-1">
                        {fallbackSourceSegments ? (
                          <SegmentRenderer
                            segments={fallbackSourceSegments}
                            macros={macros}
                            onCiteHover={(keys, rect) =>
                              setCiteHover({
                                keys,
                                x: Math.min(window.innerWidth - 360, Math.max(12, rect.left)),
                                y: rect.bottom + 8,
                              })
                            }
                            onCiteLeave={() => setCiteHover(null)}
                          />
                        ) : (
                          blk.skeleton_text || (!isAlgoOrCode ? blk.raw_tex : '')
                        )}
                      </div>
                    </div>
                    {blk.translatable && (
                      <button
                        onClick={(e) => {
                          e.stopPropagation()
                          onTranslateBlocks([blk.block_id])
                        }}
                        disabled={translating}
                        className="inline-flex items-center gap-1.5 text-[12.5px] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] underline-offset-2 hover:underline"
                      >
                        <Languages className="w-4 h-4" />
                        <span>
                          {blk.translation_status === 'error'
                            ? `翻译失败（点击重试）：${blk.integrity_warnings[0] || ''}`
                            : '翻译此段'}
                        </span>
                      </button>
                    )}
                  </div>
                )}

                {/* Collapsible monospace pseudocode / code preview for algorithm & listing blocks */}
                {isAlgoOrCode && blk.code_content && (
                  <details
                    className="mt-2.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)]/70 overflow-hidden"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <summary className="px-3 py-2 text-[12.5px] font-medium text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] cursor-pointer select-none flex items-center justify-between">
                      <span>
                        {blk.kind === 'algorithm' ? '展开算法伪代码预览' : '展开源代码预览'}（
                        {blk.code_content.split('\n').length} 行）
                      </span>
                      <span className="font-mono text-xs text-[var(--pw-text-muted)]">
                        {blk.env_name || blk.kind}
                      </span>
                    </summary>
                    <pre className="px-3.5 py-3 border-t border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-[13px] leading-relaxed text-[var(--pw-text-primary)] overflow-x-auto whitespace-pre">
                      {blk.code_content}
                    </pre>
                  </details>
                )}

                {!blk.integrity_ok && blk.translated_segments.length > 0 && (
                  <div
                    className="mt-1.5 inline-flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400"
                    title={blk.integrity_warnings.join('; ')}
                  >
                    <AlertTriangle className="w-3.5 h-3.5" />
                    <span>{blk.integrity_warnings.join(' · ')}</span>
                  </div>
                )}

                {bilingualMode === 'click' && blk.skeleton_text && blk.translated_segments.length > 0 && (
                  <div className="mt-1.5">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation()
                        setExpandedBlockIds((prev) => ({
                          ...prev,
                          [blk.block_id]: !prev[blk.block_id],
                        }))
                      }}
                      className="opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity inline-flex items-center gap-1 text-[12.5px] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                    >
                      <ChevronDown
                        className={`w-3.5 h-3.5 transition-transform ${
                          expandedBlockIds[blk.block_id] ? 'rotate-180' : ''
                        }`}
                      />
                      <span>{expandedBlockIds[blk.block_id] ? '收起英文原句' : '展开英文原句'}</span>
                    </button>
                    {expandedBlockIds[blk.block_id] && (
                      <div className="mt-1.5 pt-2 border-t border-[var(--pw-border)]/70 text-[13.5px] text-[var(--pw-text-secondary)] leading-relaxed">
                        {blk.skeleton_text}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </article>
      </div>

      {/* BibTeX Literature Hover Preview Card */}
      {citeHover && (
        <div
          className="fixed z-50 w-[360px] max-w-[90vw] rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl p-3.5 space-y-2.5 text-[13px] pointer-events-none"
          style={{
            left: `${citeHover.x}px`,
            top: `${Math.min(window.innerHeight - 190, citeHover.y)}px`,
          }}
        >
          {citeHover.keys.map((key) => {
            const entry = bibMap[key]
            if (!entry) {
              return (
                <div key={key} className="space-y-0.5">
                  <div className="font-mono text-xs text-amber-600 dark:text-amber-400">
                    [{key}]
                  </div>
                  <div className="text-xs text-[var(--pw-text-muted)]">
                    未在项目 .bib 文件中找到该文献条目
                  </div>
                </div>
              )
            }
            return (
              <div
                key={key}
                className="space-y-1 pb-2 border-b border-[var(--pw-border)]/70 last:border-b-0 last:pb-0"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="font-semibold text-[13px] text-[var(--pw-text-primary)] leading-snug flex items-start gap-1.5">
                    <BookOpen className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0 mt-0.5" />
                    <span>{entry.title || key}</span>
                  </div>
                  {entry.year && (
                    <span className="shrink-0 font-mono text-xs px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] text-[var(--pw-text-secondary)]">
                      {entry.year}
                    </span>
                  )}
                </div>
                {entry.author && (
                  <div className="text-xs text-[var(--pw-text-secondary)] line-clamp-2">
                    {entry.author}
                  </div>
                )}
                <div className="flex items-center justify-between gap-2 text-xs text-[var(--pw-text-muted)]">
                  <span className="truncate italic">{entry.venue || entry.entry_type}</span>
                  <span className="font-mono shrink-0">{entry.key}</span>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* Floating text-selection bar inside translation pane */}
      {floating && (
        <div
          className="fixed z-40 flex items-center gap-1.5 bg-zinc-900 dark:bg-zinc-800 text-zinc-100 px-2.5 py-1.5 rounded-full shadow-xl border border-zinc-700/80 text-[13px]"
          style={{ left: `${floating.x}px`, top: `${floating.y}px` }}
          onMouseDown={(e) => e.preventDefault()}
        >
          <span className="inline-flex items-center gap-1.5 pr-2 border-r border-zinc-700 font-mono text-xs text-zinc-300">
            <span className="w-1.5 h-1.5 rounded-full bg-emerald-500" />
            <span>
              {floating.context.file}:{floating.context.start_line}-{floating.context.end_line}
            </span>
          </span>
          <button
            onClick={() => {
              onRequestMark({
                source: 'translation',
                file: floating.context.file,
                start_line: floating.context.start_line,
                end_line: floating.context.end_line,
                block_id: floating.context.block_id,
                selected_text: floating.context.selected_text,
                raw_tex: floating.context.raw_tex,
                confidence: floating.context.confidence,
                confidence_reason: floating.context.confidence_reason,
                anchorX: floating.x,
                anchorY: floating.y + 42,
              })
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full bg-zinc-100 text-zinc-900 hover:bg-white font-medium"
          >
            <BookmarkPlus className="w-3.5 h-3.5" />
            <span>Mark</span>
          </button>
          <button
            onClick={() => {
              onSelectForAgent(floating.context, 'edit')
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-100 font-medium"
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>@Agent</span>
          </button>
          <button
            onClick={() => {
              onSelectForAgent(floating.context, 'ask')
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-200"
          >
            <MessageSquare className="w-3.5 h-3.5" />
            <span>提问</span>
          </button>
          <button
            onClick={() => {
              onLockMcpSelection(floating.context)
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-200"
          >
            <Lock className="w-3.5 h-3.5 text-emerald-400" />
            <span>MCP</span>
          </button>
        </div>
      )}
    </div>
  )
}
