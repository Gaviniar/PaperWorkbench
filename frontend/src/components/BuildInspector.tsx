import { useEffect, useState } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  FolderOpen,
  Loader2,
  RefreshCw,
  Ruler,
  Sparkles,
  X,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import type { CompileResult, ProjectInfo, StaticCheckReport } from '../types'

interface BuildInspectorProps {
  open: boolean
  project: ProjectInfo | null
  lastCompile: CompileResult | null
  lang?: UiLanguage
  onClose: () => void
  onRevealPdf?: () => void
  onJumpToLocation: (file: string, line: number) => void
  onAgentFix: (diagnosticPrompt: string) => void
}

export function BuildInspector({
  open,
  project,
  lastCompile,
  lang = 'zh',
  onClose,
  onRevealPdf,
  onJumpToLocation,
  onAgentFix,
}: BuildInspectorProps) {
  const [report, setReport] = useState<StaticCheckReport | null>(null)
  const [loading, setLoading] = useState(false)

  const loadReport = async () => {
    setLoading(true)
    try {
      const rep = await api.getStaticCheck()
      setReport(rep)
    } catch {
      // ignore
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (open) {
      loadReport()
    }
  }, [open, lastCompile])

  if (!open) return null

  const errors = lastCompile?.errors || []
  const staticCiteRef = (report?.findings || []).filter((f) =>
    ['undefined_cite', 'undefined_ref', 'duplicate_label', 'orphan_float'].includes(f.category),
  )
  const overfulls = report?.overfull || []
  const pageCount = lastCompile?.page_count || 0
  const pageLimit = project?.page_limit || null
  const pagePct = pageLimit && pageLimit > 0 ? Math.min(130, (pageCount / pageLimit) * 100) : 0
  const overLimit = Boolean(pageLimit && pageCount > pageLimit)

  const handleQuickFix = () => {
    const lines: string[] = ['/fix']
    if (errors.length) {
      lines.push('编译错误：' + errors.slice(0, 5).map((e) => `${e.file}:${e.line} ${e.message}`).join('；'))
    }
    if (staticCiteRef.length) {
      lines.push(
        '引用/标签问题：' +
          staticCiteRef.slice(0, 5).map((f) => `${f.file}:${f.start_line} ${f.title}`).join('；'),
      )
    }
    if (overfulls.length) {
      lines.push(
        '排版出界：' + overfulls.slice(0, 5).map((o) => `L${o.line} (${o.pt.toFixed(1)}pt)`).join('，'),
      )
    }
    onClose()
    onAgentFix(lines.join('\n'))
  }

  const hasAnyIssue = errors.length > 0 || staticCiteRef.length > 0 || overfulls.length > 0 || overLimit

  return (
    <>
      <div className="fixed inset-0 z-40" onClick={onClose} />
      <div className="fixed left-14 top-13 z-50 w-[490px] max-w-[92vw] max-h-[76vh] rounded-2xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl flex flex-col overflow-hidden text-sm text-[var(--pw-text-primary)]">
        {/* Header */}
        <div className="px-4 py-3 border-b border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span
              className={`w-2 h-2 rounded-full ${
                !lastCompile ? 'bg-zinc-400' : lastCompile.ok ? 'bg-emerald-500' : 'bg-rose-500'
              }`}
            />
            <span className="font-semibold text-sm">{t(lang, 'buildInspectorTitle')}</span>
            {lastCompile && (
              <span className="font-mono text-xs text-[var(--pw-text-muted)]">
                {lastCompile.engine} · {lastCompile.duration_ms}ms
              </span>
            )}
          </div>
          <div className="flex items-center gap-1">
            {onRevealPdf && project?.pdf_ready && (
              <button
                type="button"
                onClick={onRevealPdf}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)] text-xs text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
                title={t(lang, 'revealPdf')}
              >
                <FolderOpen className="w-3.5 h-3.5" />
                <span>{t(lang, 'revealPdf')}</span>
              </button>
            )}
            <button
              type="button"
              onClick={loadReport}
              disabled={loading}
              className="p-1.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)]"
              title="重新扫描"
            >
              <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)]"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-4 space-y-3.5">
          {/* Page Budget Bar */}
          <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-3.5 space-y-1.5">
            <div className="flex items-center justify-between text-[13px]">
              <span className="font-medium text-[var(--pw-text-secondary)]">{t(lang, 'pageBudget')}</span>
              <span className={`font-mono ${overLimit ? 'text-amber-600 dark:text-amber-400 font-semibold' : ''}`}>
                {pageCount} {t(lang, 'pageLimitUnit')}
                {pageLimit ? ` / ${pageLimit}` : ''}
              </span>
            </div>
            {pageLimit && pageLimit > 0 && (
              <div className="h-1.5 w-full rounded-full bg-[var(--pw-bg-subtle)] overflow-hidden">
                <div
                  className={`h-full rounded-full ${
                    overLimit ? 'bg-rose-500' : pagePct >= 90 ? 'bg-amber-500' : 'bg-emerald-500'
                  }`}
                  style={{ width: `${Math.min(100, pagePct)}%` }}
                />
              </div>
            )}
          </div>

          {loading && !report && (
            <div className="py-6 flex items-center justify-center gap-2 text-[var(--pw-text-muted)] text-sm">
              <Loader2 className="w-4 h-4 animate-spin" />
              <span>{t(lang, 'scanningStatic')}</span>
            </div>
          )}

          {/* Errors */}
          {errors.length > 0 && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[13px] font-semibold text-rose-600 dark:text-rose-400">
                <AlertCircle className="w-4 h-4" />
                <span>{t(lang, 'compileErrors')} ({errors.length})</span>
              </div>
              <div className="space-y-1.5">
                {errors.map((err, i) => (
                  <button
                    key={i}
                    type="button"
                    onClick={() => err.file && onJumpToLocation(err.file, err.line || 1)}
                    className="w-full text-left rounded-lg border border-rose-500/30 bg-rose-500/5 hover:bg-rose-500/10 p-2.5 space-y-1 transition-colors"
                  >
                    <div className="font-mono text-xs text-rose-600 dark:text-rose-400">
                      {err.file ? `${err.file}:${err.line}` : '编译器日志'}
                    </div>
                    <div className="text-[13px] text-[var(--pw-text-primary)] leading-5 break-all">
                      {err.message}
                    </div>
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Undefined Cites / Refs / Duplicate Labels / Orphan Floats */}
          {staticCiteRef.length > 0 && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[13px] font-semibold text-amber-600 dark:text-amber-400">
                <AlertTriangle className="w-4 h-4" />
                <span>{t(lang, 'refsAndFloats')} ({staticCiteRef.length})</span>
              </div>
              <div className="space-y-1.5">
                {staticCiteRef.map((f) => (
                  <button
                    key={f.id}
                    type="button"
                    onClick={() => f.file && onJumpToLocation(f.file, f.start_line)}
                    className="w-full text-left rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] p-2.5 space-y-1 transition-colors"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium text-[13px] text-[var(--pw-text-primary)]">
                        {f.title}
                      </span>
                      {f.file && (
                        <span className="font-mono text-xs text-[var(--pw-text-muted)] shrink-0">
                          {f.file}:{f.start_line}
                        </span>
                      )}
                    </div>
                    <div className="text-[12.5px] text-[var(--pw-text-muted)] leading-5">
                      {f.detail}
                    </div>
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Overfull \hbox */}
          {overfulls.length > 0 && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[13px] font-semibold text-[var(--pw-text-primary)]">
                <Ruler className="w-4 h-4 text-amber-500" />
                <span>{t(lang, 'overfullHbox')} ({overfulls.length})</span>
              </div>
              <div className="space-y-1">
                {overfulls.map((ov, i) => (
                  <button
                    key={i}
                    type="button"
                    onClick={() =>
                      onJumpToLocation(ov.file || project?.main_tex || 'main.tex', ov.line || 1)
                    }
                    className="w-full text-left rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] px-3 py-2 flex items-center justify-between gap-2"
                  >
                    <span className="text-[13px] text-[var(--pw-text-secondary)] truncate">
                      {ov.message}
                    </span>
                    <div className="flex items-center gap-1.5 shrink-0 font-mono text-xs">
                      {ov.pt > 0 && (
                        <span className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-600 dark:text-amber-400">
                          +{ov.pt.toFixed(1)}pt
                        </span>
                      )}
                      {ov.line > 0 && <span className="text-[var(--pw-text-muted)]">L{ov.line}</span>}
                    </div>
                  </button>
                ))}
              </div>
            </div>
          )}

          {!loading && !hasAnyIssue && (
            <div className="py-6 text-center space-y-2 text-[var(--pw-text-muted)]">
              <CheckCircle2 className="w-7 h-7 text-emerald-500 mx-auto" />
              <div className="font-medium text-sm text-[var(--pw-text-primary)]">
                {t(lang, 'allChecksPassed')}
              </div>
              <div className="text-[12.5px]">
                {lang === 'en'
                  ? `Scanned ${report?.counts.bib_entries ?? 0} bib entries and ${report?.counts.labels ?? 0} labels with zero errors or overfull boxes.`
                  : `共扫描 ${report?.counts.bib_entries ?? 0} 条文献、${report?.counts.labels ?? 0} 个标签，未发现错误或超宽溢出。`}
              </div>
            </div>
          )}
        </div>

        {/* Footer with One-Click Agent Fix */}
        {hasAnyIssue && (
          <div className="px-4 py-3 border-t border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-end">
            <button
              type="button"
              onClick={handleQuickFix}
              className="inline-flex items-center gap-1.5 h-[34px] px-3.5 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium text-[13px]"
            >
              <Sparkles className="w-4 h-4" />
              <span>{t(lang, 'oneClickAgentFix')}</span>
            </button>
          </div>
        )}
      </div>
    </>
  )
}
