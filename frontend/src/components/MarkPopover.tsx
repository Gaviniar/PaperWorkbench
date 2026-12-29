import { useEffect, useRef, useState } from 'react'
import { BookmarkPlus, CornerDownLeft, X } from 'lucide-react'
import type { MarkDraft, PrecisionLevel, QuickMarkTag } from '../types'

interface MarkPopoverProps {
  draft: MarkDraft | null
  quickTags?: QuickMarkTag[]
  onClose: () => void
  onSubmit: (draft: MarkDraft, instruction: string) => Promise<void>
}

const DEFAULT_QUICK_TAGS: QuickMarkTag[] = [
  { id: 'shorten', label: '精简', text: '精简表述，压短篇幅并保留核心技术含义' },
  { id: 'polish', label: '润色', text: '润色英文学术表达，使句式更地道自然' },
  { id: 'check-math', label: '核查公式', text: '核查数学公式推导、符号定义及上下文一致性' },
  { id: 'objective', label: '客观陈述', text: '改为平实客观的学术陈述，避免主观或夸大措辞' },
]

const PRECISION_DOT: Record<PrecisionLevel, { label: string; dot: string }> = {
  exact: { label: '精确', dot: 'bg-emerald-500' },
  block: { label: '整块', dot: 'bg-amber-500' },
  ambiguous: { label: '待确认', dot: 'bg-rose-500' },
}

export function MarkPopover({ draft, quickTags, onClose, onSubmit }: MarkPopoverProps) {
  const tagsToShow = quickTags && quickTags.length > 0 ? quickTags : DEFAULT_QUICK_TAGS
  const [text, setText] = useState('')
  const [saving, setSaving] = useState(false)
  const inputRef = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    if (draft) {
      setText('')
      setSaving(false)
      window.setTimeout(() => inputRef.current?.focus(), 20)
    }
  }, [draft])

  useEffect(() => {
    if (!draft) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [draft, onClose])

  if (!draft) return null

  const popWidth = 350
  const popHeight = 195
  const left = Math.max(12, Math.min(window.innerWidth - popWidth - 12, draft.anchorX))
  const top =
    draft.anchorY + popHeight > window.innerHeight - 16
      ? Math.max(52, draft.anchorY - popHeight - 12)
      : Math.max(52, draft.anchorY + 8)

  const handleSave = async () => {
    const trimmed = text.trim()
    if (!trimmed || saving) return
    setSaving(true)
    try {
      await onSubmit(draft, trimmed)
      onClose()
    } finally {
      setSaving(false)
    }
  }

  const applyQuickTag = (tagText: string) => {
    setText((prev) => {
      const p = prev.trim()
      if (!p) return tagText
      if (p.includes(tagText)) return p
      return `${p}；${tagText}`
    })
    inputRef.current?.focus()
  }

  const prec = PRECISION_DOT[draft.confidence || 'exact']

  return (
    <div
      className="fixed z-50 w-[390px] rounded-xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl p-4 space-y-2.5 text-sm"
      style={{ left: `${left}px`, top: `${top}px` }}
      onMouseDown={(e) => e.stopPropagation()}
    >
      {/* Header */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 min-w-0" title={draft.confidence_reason || ''}>
          <BookmarkPlus className="w-4 h-4 text-[var(--pw-text-secondary)] shrink-0" />
          <span className={`w-2 h-2 rounded-full shrink-0 ${prec.dot}`} />
          <span className="text-xs text-[var(--pw-text-muted)] shrink-0">{prec.label}</span>
          <span className="font-mono text-xs text-[var(--pw-text-primary)] truncate">
            {draft.file}:{draft.start_line}-{draft.end_line}
          </span>
        </div>
        <button
          onClick={onClose}
          className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
          title="Esc 关闭"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {/* Optional cropped PDF region thumbnail preview */}
      {draft.thumbnail_data_url && (
        <div className="rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] p-1.5 flex items-center justify-center max-h-28 overflow-hidden">
          <img
            src={draft.thumbnail_data_url}
            alt="框选区域预览"
            className="max-h-24 max-w-full object-contain rounded-xs"
          />
        </div>
      )}

      {/* Quick Academic Tag Chips */}
      <div className="flex items-center gap-1.5 flex-wrap">
        {tagsToShow.map((tag) => (
          <button
            key={tag.id || tag.label}
            type="button"
            onClick={() => applyQuickTag(tag.text)}
            className="px-2.5 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-xs text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors"
          >
            {tag.label}
          </button>
        ))}
      </div>

      {/* Instruction Input (Enter to save without interrupting reading flow) */}
      <textarea
        ref={inputRef}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault()
            handleSave()
          }
        }}
        rows={2}
        placeholder="输入批注修改指令，Enter 立即加入待办队列..."
        className="w-full resize-none rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-3 py-2 text-sm text-[var(--pw-text-primary)] placeholder:text-[var(--pw-text-muted)] focus:outline-none focus:ring-2 focus:ring-[var(--pw-ring)] leading-6"
      />

      {/* Footer */}
      <div className="flex items-center justify-between text-xs text-[var(--pw-text-muted)]">
        <span className="truncate max-w-[210px]">
          {draft.selected_text ? `“${draft.selected_text.slice(0, 28)}”` : '锚定整块 LaTeX 源码'}
        </span>
        <button
          type="button"
          onClick={handleSave}
          disabled={!text.trim() || saving}
          className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-35 font-medium text-[13px]"
        >
          <span>保存 Mark</span>
          <CornerDownLeft className="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  )
}
