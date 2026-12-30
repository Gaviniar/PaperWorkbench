import { useEffect, useState } from 'react'
import { Lock, Plus, RefreshCw, Trash2, Unlock, X } from 'lucide-react'
import { api } from '../services/api'
import type { GlossaryEntry } from '../types'

interface GlossaryModalProps {
  open: boolean
  onClose: () => void
  onChanged: () => Promise<void>
  onRetranslateBlocks: (blockIds: string[]) => Promise<void>
}

export function GlossaryModal({ open, onClose, onChanged, onRetranslateBlocks }: GlossaryModalProps) {
  const [items, setItems] = useState<GlossaryEntry[]>([])
  const [sourceTerm, setSourceTerm] = useState('')
  const [targetTerm, setTargetTerm] = useState('')
  const [notice, setNotice] = useState('')
  const [affectedIds, setAffectedIds] = useState<string[]>([])

  const load = async () => {
    const data = await api.listGlossary()
    setItems(data)
  }

  useEffect(() => {
    if (open) {
      setNotice('')
      setAffectedIds([])
      load().catch(() => {})
    }
  }, [open])

  if (!open) return null

  const handleAdd = async () => {
    if (!sourceTerm.trim() || !targetTerm.trim()) return
    const res = await api.upsertGlossary({
      source_term: sourceTerm.trim(),
      target_term: targetTerm.trim(),
      locked: true,
    })
    setSourceTerm('')
    setTargetTerm('')
    setAffectedIds(res.affected_block_ids)
    setNotice(
      `已锁定术语（关联缓存 ${res.invalidated_cache_entries} 条，影响正文 ${res.affected_block_ids.length} 段）。`,
    )
    await Promise.all([load(), onChanged()])
  }

  const toggleLock = async (item: GlossaryEntry) => {
    const res = await api.upsertGlossary({
      source_term: item.source_term,
      target_term: item.target_term,
      locked: !item.locked,
      note: item.note,
    })
    setAffectedIds(res.affected_block_ids)
    await Promise.all([load(), onChanged()])
  }

  const handleDelete = async (term: string) => {
    const res = await api.deleteGlossary(term)
    setAffectedIds(res.affected_block_ids)
    setNotice(`已删除术语「${term}」（影响 ${res.affected_block_ids.length} 段）。`)
    await Promise.all([load(), onChanged()])
  }

  return (
    <div className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-center justify-center p-4">
      <div className="bg-[var(--pw-bg-elevated)] rounded-xl shadow-2xl border border-[var(--pw-border)] w-[700px] max-h-[82vh] flex flex-col text-sm">
        <div className="px-5 py-3.5 border-b border-[var(--pw-border)] flex items-center justify-between">
          <div>
            <h2 className="font-semibold text-[15px] text-[var(--pw-text-primary)]">论文术语表</h2>
            <p className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
              修改锁定译法时按内容寻址倒排索引定向重译命中段落，不触发全文重译。
            </p>
          </div>
          <button onClick={onClose} className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-3.5 bg-[var(--pw-bg-subtle)] border-b border-[var(--pw-border)] flex items-center gap-2">
          <input
            value={sourceTerm}
            onChange={(e) => setSourceTerm(e.target.value)}
            placeholder="英文术语（如 staging workspace）"
            className="flex-1 h-[36px] px-3 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-sm text-[var(--pw-text-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--pw-ring)]"
          />
          <input
            value={targetTerm}
            onChange={(e) => setTargetTerm(e.target.value)}
            placeholder="锁定中文译法（如 隔离暂存工作区）"
            className="flex-1 h-[36px] px-3 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-sm text-[var(--pw-text-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--pw-ring)]"
            onKeyDown={(e) => e.key === 'Enter' && handleAdd()}
          />
          <button
            onClick={handleAdd}
            className="inline-flex items-center gap-1.5 h-[36px] px-3.5 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium text-sm shrink-0"
          >
            <Plus className="w-4 h-4" />
            <span>锁定添加</span>
          </button>
        </div>

        {notice && (
          <div className="px-4 py-2 bg-[var(--pw-bg-subtle)] border-b border-[var(--pw-border)] flex items-center justify-between text-[var(--pw-text-secondary)]">
            <span>{notice}</span>
            {affectedIds.length > 0 && (
              <button
                onClick={async () => {
                  await onRetranslateBlocks(affectedIds)
                  setAffectedIds([])
                  setNotice('受影响段落已定向重新翻译完成。')
                }}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium"
              >
                <RefreshCw className="w-3 h-3" />
                <span>定向重译这 {affectedIds.length} 段</span>
              </button>
            )}
          </div>
        )}

        <div className="flex-1 overflow-auto divide-y divide-[var(--pw-border)]/60">
          {items.length === 0 && (
            <div className="py-12 text-center text-[var(--pw-text-muted)]">
              暂无术语条目。运行增量翻译时会自动沉淀专业术语，也可在上方手动锁定添加。
            </div>
          )}
          {items.map((item) => (
            <div
              key={item.id}
              className="px-4 py-2.5 flex items-center justify-between gap-3 hover:bg-[var(--pw-bg-hover)]/50"
            >
              <div className="flex-1 grid grid-cols-2 gap-3 min-w-0">
                <div className="font-mono text-[var(--pw-text-secondary)] truncate">{item.source_term}</div>
                <div className="text-[var(--pw-text-primary)] font-medium truncate">{item.target_term}</div>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <button
                  onClick={() => toggleLock(item)}
                  className="p-1 rounded-md border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
                  title={item.locked ? '已锁定（自动抽取不可覆盖）' : '未锁定'}
                >
                  {item.locked ? (
                    <Lock className="w-3.5 h-3.5 text-emerald-500" />
                  ) : (
                    <Unlock className="w-3.5 h-3.5 text-[var(--pw-text-muted)]" />
                  )}
                </button>
                <button
                  onClick={() => handleDelete(item.source_term)}
                  className="p-1 rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-rose-500"
                  title="删除"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
