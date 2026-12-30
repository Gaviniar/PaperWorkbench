import { useEffect, useRef, useState } from 'react'
import { DiffEditor } from '@monaco-editor/react'
import { AlertTriangle, Check, Columns2, FileCode2, Lock, Loader2, Play, Rows2, X } from 'lucide-react'
import { api } from '../services/api'
import type { TurnDiffResponse } from '../types'

interface DiffPaneProps {
  diff: TurnDiffResponse
  sourceLabel?: string
  theme: 'light' | 'dark'
  fontSize?: number
  busy: boolean
  overrides: Record<string, string>
  overridesVerified: boolean
  onOverridesChange: (next: Record<string, string>) => void
  onOverridesVerifiedChange: (verified: boolean) => void
  onAccept: (
    acceptedFiles?: string[],
    fileOverrides?: Record<string, string>,
    force?: boolean,
  ) => Promise<void>
  onReject: () => Promise<void>
  onToast?: (msg: string) => void
}

const READONLY_STATUS_LABEL: Record<string, string> = {
  accepted: '已接受（历史快照）',
  partially_accepted: '部分已接受（历史快照）',
  rejected: '已放弃（历史快照）',
  undone: '已撤回（历史快照）',
  superseded: '已被连续叠加修改合并（历史快照）',
  cancelled: '已取消（历史快照）',
  expired: 'Staging 已过期（只读）',
  completed: '已完成（只读）',
  failed: '执行失败（只读）',
}

export function DiffPane({
  diff,
  sourceLabel,
  theme,
  fontSize = 13,
  busy,
  overrides,
  overridesVerified,
  onOverridesChange,
  onOverridesVerifiedChange,
  onAccept,
  onReject,
  onToast,
}: DiffPaneProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const diffEditorRef = useRef<any>(null)
  const diffModelsRef = useRef<{ original?: any; modified?: any } | null>(null)
  const overridesRef = useRef(overrides)
  overridesRef.current = overrides
  const onAcceptRef = useRef(onAccept)
  onAcceptRef.current = onAccept
  const onRejectRef = useRef(onReject)
  onRejectRef.current = onReject
  const busyRef = useRef(busy)
  busyRef.current = busy

  const [activeFile, setActiveFile] = useState(diff.files[0]?.file || '')
  const [showBuildLog, setShowBuildLog] = useState(false)
  const [viewMode, setViewMode] = useState<'inline' | 'split'>('inline')
  const [userChoseMode, setUserChoseMode] = useState(false)
  const [verifying, setVerifying] = useState(false)
  const [buildStatus, setBuildStatus] = useState(diff.build_status)
  const [buildSummary, setBuildSummary] = useState(diff.build_summary)

  const isPendingReview = diff.status === 'pending_review'
  const isPendingReviewRef = useRef(isPendingReview)
  isPendingReviewRef.current = isPendingReview

  const current = diff.files.find((f) => f.file === activeFile) || diff.files[0]
  const activeFileRef = useRef(current?.file || '')
  activeFileRef.current = current?.file || ''
  const currentAfterContentRef = useRef(current?.after_content ?? '')
  currentAfterContentRef.current = current?.after_content ?? ''
  const editorKey = `${diff.turn_id}:${diff.status}:${current?.file || ''}:${viewMode}`

  // Detach DiffEditor widget model BEFORE disposing TextModels to avoid Monaco disposal crash
  useEffect(() => {
    return () => {
      const ed = diffEditorRef.current
      const models = diffModelsRef.current
      diffEditorRef.current = null
      diffModelsRef.current = null
      try {
        ed?.setModel(null)
      } catch {
        // ignore already disposed editor
      }
      try {
        if (models?.original && !models.original.isDisposed?.()) models.original.dispose()
      } catch {
        // ignore
      }
      try {
        if (models?.modified && !models.modified.isDisposed?.()) models.modified.dispose()
      } catch {
        // ignore
      }
    }
  }, [editorKey])

  useEffect(() => {
    setActiveFile((prev) => (diff.files.some((f) => f.file === prev) ? prev : diff.files[0]?.file || ''))
    setBuildStatus(diff.build_status)
    setBuildSummary(diff.build_summary)
  }, [diff.turn_id, diff.files, diff.build_status, diff.build_summary])

  // Auto-default to Inline on narrow panes (<760px) to prevent cramped split diffs
  useEffect(() => {
    const el = containerRef.current
    if (!el || userChoseMode) return
    const checkWidth = () => {
      setViewMode(el.clientWidth < 760 ? 'inline' : 'split')
    }
    checkWidth()
    const ro = new ResizeObserver(checkWidth)
    ro.observe(el)
    return () => ro.disconnect()
  }, [userChoseMode])

  const stableModifiedRef = useRef<{ key: string; value: string }>({ key: '', value: '' })
  if (!current) {
    return (
      <div className="h-full flex items-center justify-center text-sm text-[var(--pw-text-muted)] bg-[var(--pw-bg-surface)]">
        <span>当前轮次无文件差异。</span>
        {isPendingReview && (
          <button type="button" className="ml-3 underline" disabled={busy} onClick={onReject}>
            放弃剩余提案
          </button>
        )}
      </div>
    )
  }

  const currentModified = isPendingReview ? (overrides[current.file] ?? current.after_content) : current.after_content
  if (stableModifiedRef.current.key !== editorKey) {
    stableModifiedRef.current = { key: editorKey, value: currentModified }
  }
  const editorInitialModified = stableModifiedRef.current.value
  const hasManualEdits =
    isPendingReview &&
    diff.files.some((f) => overrides[f.file] !== undefined && overrides[f.file] !== f.after_content)
  const isUnverified = buildStatus === 'unverified'
  const needsReverify = hasManualEdits && !overridesVerified
  const buildOk = buildStatus === 'ok' && !needsReverify

  const handleVerifyStagingCompile = async () => {
    if (!isPendingReview) return
    setVerifying(true)
    try {
      const res = await api.verifyTurnCompile(diff.turn_id, overrides)
      if (overridesRef.current !== overrides) return
      setBuildStatus(res.ok ? 'ok' : 'error')
      setBuildSummary(res.summary_text)
      onOverridesVerifiedChange(res.ok)
      if (!res.ok) setShowBuildLog(true)
      onToast?.(
        res.ok
          ? `Staging 验证编译通过（${res.page_count} 页 · ${res.duration_ms}ms）`
          : `Staging 验证编译报错：${res.errors[0]?.message || '请展开日志查看'}`,
      )
    } catch (err) {
      onToast?.(`Staging 验证编译失败: ${err}`)
    } finally {
      setVerifying(false)
    }
  }

  const readonlyBadgeText = READONLY_STATUS_LABEL[diff.status] || `${diff.status}（只读）`

  return (
    <div ref={containerRef} className="h-full flex flex-col bg-[var(--pw-bg-surface)]">
      {/* Minimalist Zinc Diff Header */}
      <div className="shrink-0 bg-[var(--pw-bg-subtle)] border-b border-[var(--pw-border)] px-3.5 py-2.5 space-y-2">
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2 text-sm flex-wrap">
            <span className="font-semibold text-[var(--pw-text-primary)]">
              {isPendingReview ? 'Diff 审阅' : '历史 Diff 记录'}
            </span>
            {sourceLabel && (
              <span className="px-2.5 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-xs text-[var(--pw-text-secondary)]">
                {sourceLabel}
              </span>
            )}
            {!isPendingReview ? (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-[12.5px] text-[var(--pw-text-secondary)]">
                <Lock className="w-3.5 h-3.5" />
                <span>{readonlyBadgeText}</span>
              </span>
            ) : (
              <button
                onClick={() => setShowBuildLog((v) => !v)}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] text-[var(--pw-text-secondary)]"
              >
                <span
                  className={`w-2 h-2 rounded-full ${
                    needsReverify || isUnverified
                      ? 'bg-amber-500'
                      : buildOk
                        ? 'bg-emerald-500'
                        : 'bg-rose-500'
                  }`}
                />
                <span>
                  {needsReverify
                    ? '待重新编译验证'
                    : isUnverified
                      ? '未验证编译（局部保留）'
                      : buildOk
                        ? 'Staging 编译通过'
                        : 'Staging 编译报错'}
                </span>
              </button>
            )}

            {/* Inline vs Split View Toggle */}
            <div className="inline-flex bg-[var(--pw-bg-surface)] p-0.5 rounded-full border border-[var(--pw-border)] text-[12.5px]">
              <button
                type="button"
                onClick={() => {
                  setUserChoseMode(true)
                  setViewMode('inline')
                }}
                className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full transition-colors ${
                  viewMode === 'inline'
                    ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] font-medium'
                    : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                }`}
                title="行内视图（适合窄栏审阅）"
              >
                <Rows2 className="w-3.5 h-3.5" />
                <span>行内</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setUserChoseMode(true)
                  setViewMode('split')
                }}
                className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full transition-colors ${
                  viewMode === 'split'
                    ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] font-medium'
                    : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
                }`}
                title="左右并排对比视图"
              >
                <Columns2 className="w-3.5 h-3.5" />
                <span>并排</span>
              </button>
            </div>
          </div>

          {isPendingReview && (
            <div className="flex items-center gap-1.5 text-[13px] flex-wrap">
              {(hasManualEdits || buildStatus === 'error' || isUnverified) && (
                <button
                  type="button"
                  onClick={handleVerifyStagingCompile}
                  disabled={verifying || busy}
                  className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] font-medium disabled:opacity-45"
                  title="先在 Staging 副本中编译验证修改，确认无误后再 Accept 写回"
                >
                  {verifying ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                  <span>Staging 验证编译</span>
                </button>
              )}
              {diff.files.length > 1 && (
                <button
                  onClick={() => onAccept([current.file], overrides, false)}
                  disabled={busy}
                  className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] font-medium disabled:opacity-45"
                >
                  <Check className="w-3.5 h-3.5" />
                  <span>仅接受此文件</span>
                </button>
              )}
              <button
                onClick={() => onAccept(undefined, overrides, false)}
                disabled={busy}
                className="inline-flex items-center gap-1.5 h-[34px] px-3.5 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium disabled:opacity-45"
              >
                {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                <span>{diff.files.length > 1 ? '全部接受写回' : '接受并写回'}</span>
              </button>
              <button
                onClick={onReject}
                disabled={busy}
                className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] hover:text-rose-600 dark:hover:text-rose-400 hover:bg-[var(--pw-bg-hover)] font-medium disabled:opacity-45"
              >
                <X className="w-3.5 h-3.5" />
                <span>放弃</span>
              </button>
            </div>
          )}
        </div>

        {isPendingReview && isUnverified && !needsReverify && (
          <div className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg border border-amber-500/35 bg-amber-500/10 text-xs text-amber-800 dark:text-amber-200">
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span className="truncate">
                当前 Diff 为中止或超时后保留的局部修改，尚未验证编译；可先点击「Staging 验证编译」或在右侧继续叠加改稿后再写回。
              </span>
            </div>
          </div>
        )}

        {isPendingReview && buildStatus === 'error' && !needsReverify && (
          <div className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg border border-rose-500/35 bg-rose-500/10 text-xs text-rose-600 dark:text-rose-300">
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span className="truncate">
                Staging 编译未通过，默认门禁已阻止直接写回。请先修正右侧源码并验证编译，或显式强制写回。
              </span>
            </div>
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                if (window.confirm('当前 Staging 编译存在报错。确定要忽略编译错误并强制写回真实源码吗？')) {
                  onAccept(undefined, overrides, true)
                }
              }}
              className="shrink-0 px-2.5 py-1 rounded-md border border-rose-500/40 bg-[var(--pw-bg-surface)] hover:bg-rose-500/15 font-medium"
            >
              强制写回
            </button>
          </div>
        )}

        {showBuildLog && buildSummary && (
          <pre className="p-2.5 rounded-lg bg-[var(--pw-bg-app)] border border-[var(--pw-border)] text-[var(--pw-text-secondary)] text-xs font-mono overflow-x-auto max-h-32 whitespace-pre-wrap">
            {buildSummary}
          </pre>
        )}

        {/* File Tabs with +/- counts */}
        <div className="flex items-center gap-1.5 overflow-x-auto">
          {diff.files.map((f) => {
            const isSelected = f.file === current.file
            const edited =
              isPendingReview && overrides[f.file] !== undefined && overrides[f.file] !== f.after_content
            return (
              <button
                key={f.file}
                onClick={() => setActiveFile(f.file)}
                className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-mono border transition-colors ${
                  isSelected
                    ? 'bg-[var(--pw-bg-surface)] border-[var(--pw-border-strong)] text-[var(--pw-text-primary)] font-medium'
                    : 'bg-transparent border-transparent text-[var(--pw-text-muted)] hover:bg-[var(--pw-bg-hover)] hover:text-[var(--pw-text-primary)]'
                }`}
              >
                <FileCode2 className="w-3.5 h-3.5 shrink-0" />
                <span>{f.file}</span>
                <span className="text-emerald-600 dark:text-emerald-400">+{f.added_lines}</span>
                <span className="text-rose-600 dark:text-rose-400">-{f.removed_lines}</span>
                {edited && <span className="text-xs text-amber-500">· 已微调</span>}
              </button>
            )
          })}
        </div>
      </div>

      {/* Editable (or Read-Only Historical) Monaco DiffEditor */}
      <div className="flex-1 min-h-0">
        <DiffEditor
          key={editorKey}
          original={current.before_content}
          modified={editorInitialModified}
          language="latex"
          theme={theme === 'dark' ? 'vs-dark' : 'vs'}
          keepCurrentOriginalModel={true}
          keepCurrentModifiedModel={true}
          onMount={(editor, monaco) => {
            diffEditorRef.current = editor
            const modelPair = editor.getModel()
            diffModelsRef.current = modelPair
              ? { original: modelPair.original, modified: modelPair.modified }
              : null

            const mod = editor.getModifiedEditor()
            // Bind Ctrl+Shift+Enter & Ctrl+Shift+Backspace directly inside Monaco so focused editor never swallows them
            mod.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyMod.Shift | monaco.KeyCode.Enter, () => {
              if (isPendingReviewRef.current && !busyRef.current) {
                onAcceptRef.current(undefined, overridesRef.current, false)
              }
            })
            mod.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyMod.Shift | monaco.KeyCode.Backspace, () => {
              if (isPendingReviewRef.current && !busyRef.current) {
                onRejectRef.current()
              }
            })

            if (!isPendingReview) return
            mod.onDidChangeModelContent((ev) => {
              // Ignore programmatic flush events from Monaco setValue() on mount/prop sync
              if (ev?.isFlush) return
              const targetFile = activeFileRef.current
              if (!targetFile || !isPendingReviewRef.current) return
              const val = mod.getValue()
              const prevEffective = overridesRef.current[targetFile] ?? currentAfterContentRef.current
              if (val === prevEffective) return
              const nextOverrides = { ...overridesRef.current, [targetFile]: val }
              onOverridesChange(nextOverrides)
              onOverridesVerifiedChange(false)
            })
          }}
          options={{
            readOnly: !isPendingReview,
            originalEditable: false,
            renderSideBySide: viewMode === 'split',
            wordWrap: 'on',
            minimap: { enabled: false },
            fontSize,
            scrollBeyondLastLine: false,
            automaticLayout: true,
          }}
        />
      </div>
    </div>
  )
}
