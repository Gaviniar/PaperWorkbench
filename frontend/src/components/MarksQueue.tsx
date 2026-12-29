import { useState } from 'react'
import {
  AlertTriangle,
  Bookmark,
  Check,
  ChevronDown,
  ChevronRight,
  Crosshair,
  Pencil,
  Trash2,
  X,
} from 'lucide-react'
import type { MarkItem } from '../types'

interface MarksQueueProps {
  marks: MarkItem[]
  activeMarkId: number | null
  compact?: boolean
  onToggleMark: (markId: number, selected: boolean) => Promise<void>
  onToggleAll: (selected: boolean) => Promise<void>
  onEditInstruction: (markId: number, instruction: string) => Promise<void>
  onDeleteMark: (markId: number) => Promise<void>
  onJumpToMark: (mark: MarkItem) => void
}

export function MarksQueue({
  marks,
  activeMarkId,
  compact = false,
  onToggleMark,
  onToggleAll,
  onEditInstruction,
  onDeleteMark,
  onJumpToMark,
}: MarksQueueProps) {
  const [collapsed, setCollapsed] = useState(false)
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editDraft, setEditDraft] = useState('')

  const openMarks = marks.filter((m) => m.status === 'open')
  const inReviewMarks = marks.filter((m) => m.status === 'in_review')
  const activeMarks = [...openMarks, ...inReviewMarks].sort((a, b) => a.mark_no - b.mark_no)
  const selectedCount = openMarks.filter((m) => m.selected).length
  const allSelected = openMarks.length > 0 && selectedCount === openMarks.length

  if (activeMarks.length === 0) {
    return null
  }

  const startEdit = (m: MarkItem) => {
    setEditingId(m.id)
    setEditDraft(m.instruction)
  }

  const commitEdit = async (markId: number) => {
    const trimmed = editDraft.trim()
    if (trimmed) {
      await onEditInstruction(markId, trimmed)
    }
    setEditingId(null)
  }

  return (
    <div
      className={`rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] overflow-hidden text-sm ${
        compact ? 'shadow-xl' : ''
      }`}
    >
      {/* Queue Header */}
      <div className="px-3 py-2 bg-[var(--pw-bg-subtle)]/80 border-b border-[var(--pw-border)] flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          {openMarks.length > 0 && (
            <input
              type="checkbox"
              checked={allSelected}
              onChange={(e) => onToggleAll(e.target.checked)}
              title={allSelected ? '取消全选' : '全选待办批注'}
              className="rounded border-[var(--pw-border-strong)] accent-zinc-900 dark:accent-zinc-100 cursor-pointer"
            />
          )}
          <button
            type="button"
            onClick={() => setCollapsed((v) => !v)}
            className="inline-flex items-center gap-1.5 font-medium text-[13px] text-[var(--pw-text-primary)] hover:opacity-80 min-w-0"
          >
            {collapsed ? <ChevronRight className="w-4 h-4 shrink-0" /> : <ChevronDown className="w-4 h-4 shrink-0" />}
            <Bookmark className="w-3.5 h-3.5 text-[var(--pw-text-muted)] shrink-0" />
            <span className="truncate">批注队列</span>
          </button>
          <span className="text-xs font-mono text-[var(--pw-text-muted)] shrink-0">
            已选 {selectedCount}/{openMarks.length}
          </span>
          {inReviewMarks.length > 0 && (
            <span className="text-xs px-2 py-0.5 rounded-full bg-[var(--pw-bg-surface)] border border-[var(--pw-border)] text-[var(--pw-text-secondary)] shrink-0">
              审阅中 {inReviewMarks.length}
            </span>
          )}
        </div>
      </div>

      {/* Queue List */}
      {!collapsed && (
        <div className="max-h-[210px] overflow-auto divide-y divide-[var(--pw-border)]/60">
          {activeMarks.map((m) => {
            const isActive = m.id === activeMarkId
            const isReview = m.status === 'in_review'
            const isEditing = editingId === m.id

            return (
              <div
                key={m.id}
                className={`group px-3 py-2 transition-colors flex items-start gap-2 ${
                  isActive ? 'bg-[var(--pw-bg-hover)]/80' : 'hover:bg-[var(--pw-bg-subtle)]/70'
                } ${isReview ? 'opacity-70' : ''}`}
              >
                <input
                  type="checkbox"
                  checked={m.selected}
                  disabled={isReview}
                  onChange={(e) => onToggleMark(m.id, e.target.checked)}
                  className="mt-1 rounded border-[var(--pw-border-strong)] accent-zinc-900 dark:accent-zinc-100 cursor-pointer disabled:opacity-40"
                />

                <div className="flex-1 min-w-0 space-y-1">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <button
                      type="button"
                      onClick={() => onJumpToMark(m)}
                      className="font-mono text-xs font-semibold px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] text-[var(--pw-text-primary)] hover:border-[var(--pw-border-strong)]"
                      title="点击跳转定位到 PDF 与译文"
                    >
                      #{m.mark_no}
                    </button>
                    <button
                      type="button"
                      onClick={() => onJumpToMark(m)}
                      className="font-mono text-xs text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] truncate"
                    >
                      {m.file}:{m.start_line}-{m.end_line}
                    </button>
                    {m.source === 'pdf_region' && (
                      <span className="text-xs px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] text-[var(--pw-text-muted)] border border-[var(--pw-border)]">
                        框选
                      </span>
                    )}
                    {isReview && (
                      <span className="text-xs px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-600 dark:text-amber-400">
                        审阅中
                      </span>
                    )}
                    {m.anchor_stale && (
                      <span
                        title="Accept 后原段落已大幅修改，建议点击核对最新位置"
                        className="inline-flex items-center gap-1 text-xs px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-600 dark:text-amber-400"
                      >
                        <AlertTriangle className="w-3 h-3" />
                        <span>原文已变更</span>
                      </span>
                    )}
                  </div>

                  {isEditing ? (
                    <div className="flex items-center gap-1.5 pt-0.5">
                      <input
                        value={editDraft}
                        onChange={(e) => setEditDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') commitEdit(m.id)
                          if (e.key === 'Escape') setEditingId(null)
                        }}
                        autoFocus
                        className="flex-1 px-2.5 py-1 rounded border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-[13px] text-[var(--pw-text-primary)] focus:outline-none"
                      />
                      <button
                        type="button"
                        onClick={() => commitEdit(m.id)}
                        className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-emerald-600 dark:text-emerald-400"
                      >
                        <Check className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditingId(null)}
                        className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)]"
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  ) : (
                    <div
                      onDoubleClick={() => !isReview && startEdit(m)}
                      className="text-[13px] text-[var(--pw-text-primary)] leading-5 line-clamp-2 cursor-pointer"
                      title={`${m.instruction}\n（双击可编辑）`}
                    >
                      {m.instruction}
                    </div>
                  )}
                  {m.thumbnail_url && (
                    <div className="pt-1">
                      <img
                        src={m.thumbnail_url}
                        alt={`#${m.mark_no} 框选缩略图`}
                        onClick={() => onJumpToMark(m)}
                        className="max-h-16 max-w-[160px] rounded border border-[var(--pw-border)] bg-white object-contain cursor-pointer hover:opacity-90"
                        loading="lazy"
                      />
                    </div>
                  )}
                </div>

                {/* Hover actions */}
                {!isEditing && (
                  <div className="opacity-0 group-hover:opacity-100 transition-opacity flex items-center gap-0.5 shrink-0 pt-0.5">
                    <button
                      type="button"
                      onClick={() => onJumpToMark(m)}
                      className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                      title="跳转到位置"
                    >
                      <Crosshair className="w-3 h-3" />
                    </button>
                    {!isReview && (
                      <button
                        type="button"
                        onClick={() => startEdit(m)}
                        className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                        title="编辑批注指令"
                      >
                        <Pencil className="w-3 h-3" />
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => onDeleteMark(m.id)}
                      className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-rose-500"
                      title="删除批注"
                    >
                      <Trash2 className="w-3 h-3" />
                    </button>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
