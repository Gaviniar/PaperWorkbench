import { useEffect, useState } from 'react'
import { Check, FileText, Loader2, RotateCcw, ShieldAlert, X } from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import type { CompileResult, ProjectInfo, ProjectSettingsUpdate } from '../types'
import { SelectMenu } from './ui/SelectMenu'

interface ProjectSettingsModalProps {
  open: boolean
  project: ProjectInfo | null
  lang?: UiLanguage
  onClose: () => void
  onUpdated: (info: ProjectInfo) => void
  onCleanRebuildDone: (res: CompileResult) => Promise<void>
  onSummarySaved: (content: string) => void
  onToast: (msg: string) => void
}

const COMPILER_OPTIONS = [
  { value: 'auto', label: 'auto（自动探测）', description: '按导言区自动选择 pdflatex / xelatex' },
  { value: 'pdflatex', label: 'pdflatex', description: '标准英文 IEEE / ACM 模板' },
  { value: 'xelatex', label: 'xelatex', description: '中文 / fontspec / ctex 模板' },
  { value: 'lualatex', label: 'lualatex', description: 'LuaTeX 现代引擎' },
]

const SUMMARY_TEMPLATES: { label: string; content: string }[] = [
  {
    label: 'IEEE / ACM 期刊与会议',
    content: `# Paper Summary & Style Conventions
- 目标会议/期刊：IEEE / ACM Transactions or Conference
- 行文风格：平实、客观、因果明确，优先锚定真实系统约束；避免空泛修饰词
- 符号与宏约定：
  - 系统名称：\\sysname{}
  - 向量/矩阵：\\vect{x}, \\mat{W}
- 不可修改项：表 1 与表 2 的实测基准数值、所有既有 \\label{}`,
  },
  {
    label: 'NeurIPS / ICML 机器学习',
    content: `# Paper Summary & Style Conventions
- 目标会议：NeurIPS / ICML / ICLR
- 行文风格：结构清晰、定理假设与证明步骤严谨、实验消融结论与指标严格对应
- 符号约定：样本 x \\in \\mathbb{R}^d，参数 \\theta，损失函数 \\mathcal{L}(\\theta)
- 审稿注意：避免过度宣称 SOTA，明确适用前提与计算复杂度代价`,
  },
  {
    label: '中文期刊 / 学位论文',
    content: `# 论文写作约定（PAPER_SUMMARY）
- 文风要求：平实自然的理工科中文表述，杜绝翻译腔与夸张口语
- 数据表达：百分比与倍数使用阿拉伯数字（如 38.6%、约 80%）
- 术语规范：首次出现英文缩写时给出中文释义，全文保持一致`,
  },
  {
    label: 'Rebuttal 审稿回复',
    content: `# Rebuttal Style Conventions
- 目标：逐条回应审稿人关切，先直接给出结论或新增实验证据，再简述修改位置
- 语气：客观、礼貌、克制，不争辩动机，严格锚定具体章节/页码/表格编号`,
  },
]

export function ProjectSettingsModal({
  open,
  project,
  lang = 'zh',
  onClose,
  onUpdated,
  onCleanRebuildDone,
  onSummarySaved,
  onToast,
}: ProjectSettingsModalProps) {
  const [mainTex, setMainTex] = useState('')
  const [compiler, setCompiler] = useState('auto')
  const [shellEscape, setShellEscape] = useState(false)
  const [pageLimitStr, setPageLimitStr] = useState('')
  const [summaryText, setSummaryText] = useState('')
  const [saving, setSaving] = useState(false)
  const [rebuilding, setRebuilding] = useState(false)

  useEffect(() => {
    if (!open || !project) return
    setMainTex(project.main_tex)
    setCompiler(project.compiler || 'auto')
    setShellEscape(Boolean(project.shell_escape))
    setPageLimitStr(project.page_limit ? String(project.page_limit) : '')
    api
      .getSummary()
      .then((res) => setSummaryText(res.content || ''))
      .catch(() => {})
  }, [open, project])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open || !project) return null

  const texOptions = (project.tex_candidates?.length
    ? project.tex_candidates
    : [{ file: project.main_tex, has_documentclass: true }]
  ).map((c) => ({
    value: c.file,
    label: c.file,
    description: c.has_documentclass ? '包含 \\documentclass（可作主入口）' : '子章节文件',
    dotClass: c.has_documentclass ? 'bg-emerald-500' : 'bg-zinc-400',
  }))

  const handleSave = async () => {
    setSaving(true)
    try {
      const parsedLimit = pageLimitStr.trim() ? Number.parseInt(pageLimitStr.trim(), 10) : null
      const patch: ProjectSettingsUpdate = {
        main_tex: mainTex,
        compiler,
        shell_escape: shellEscape,
        page_limit: parsedLimit && parsedLimit > 0 ? parsedLimit : undefined,
        clear_page_limit: !parsedLimit || parsedLimit <= 0,
      }
      const [updated] = await Promise.all([
        api.updateProjectSettings(patch),
        api.saveSummary(summaryText),
      ])
      onUpdated(updated)
      onSummarySaved(summaryText)
      onToast('项目配置与 PAPER_SUMMARY.md 已保存')
      onClose()
    } catch (err) {
      onToast(`保存项目配置失败: ${err}`)
    } finally {
      setSaving(false)
    }
  }

  const handleCleanRebuild = async () => {
    setRebuilding(true)
    try {
      const res = await api.cleanRebuild()
      await onCleanRebuildDone(res)
      if (res.ok) {
        onToast(`清理缓存并完整重编译成功（${res.page_count} 页 · ${res.duration_ms}ms）`)
      } else {
        onToast(`重编译报错：${res.errors[0]?.message || '请查看编译日志'}`)
      }
    } catch (err) {
      onToast(`清理重编译异常: ${err}`)
    } finally {
      setRebuilding(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        className="w-[680px] max-w-[94vw] max-h-[88vh] rounded-2xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] shadow-2xl flex flex-col overflow-hidden text-sm text-[var(--pw-text-primary)]"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="h-14 shrink-0 px-5 border-b border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-between">
          <div className="min-w-0">
            <div className="font-semibold text-[15px]">{t(lang, 'projectSettingsTitle')}</div>
            <div className="text-xs font-mono text-[var(--pw-text-muted)] truncate">
              {project.root_dir}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-4 py-1 divide-y divide-[var(--pw-border)]/70">
            {/* main_tex switcher */}
            <div className="py-3 flex items-center justify-between gap-4">
              <div>
                <div className="font-medium text-sm">{t(lang, 'mainTexLabel')}</div>
                <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                  {t(lang, 'mainTexDesc')}
                </div>
              </div>
              <SelectMenu
                value={mainTex}
                options={texOptions}
                onChange={setMainTex}
                maxLabelWidth="max-w-[170px]"
              />
            </div>

            {/* compiler */}
            <div className="py-3 flex items-center justify-between gap-4">
              <div>
                <div className="font-medium text-sm">{t(lang, 'compilerEngineLabel')}</div>
                <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                  {t(lang, 'compilerEngineDesc')}
                </div>
              </div>
              <SelectMenu
                value={compiler}
                options={COMPILER_OPTIONS}
                onChange={setCompiler}
                maxLabelWidth="max-w-[150px]"
              />
            </div>

            {/* -shell-escape */}
            <div className="py-3 flex items-start justify-between gap-4">
              <div>
                <div className="font-medium text-sm flex items-center gap-1.5">
                  <span>{t(lang, 'shellEscapeLabel')}</span>
                  {shellEscape && <ShieldAlert className="w-4 h-4 text-amber-500" />}
                </div>
                <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                  {t(lang, 'shellEscapeDesc')}
                </div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={shellEscape}
                onClick={() => setShellEscape((v) => !v)}
                className={`relative inline-flex h-5 w-9 shrink-0 rounded-full border transition-colors ${
                  shellEscape
                    ? 'bg-[var(--pw-accent)] border-transparent'
                    : 'bg-[var(--pw-bg-subtle)] border-[var(--pw-border-strong)]'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 rounded-full shadow-xs transform transition-transform mt-[1px] ${
                    shellEscape
                      ? 'translate-x-[17px] bg-[var(--pw-accent-fg)]'
                      : 'translate-x-[1px] bg-[var(--pw-text-muted)]'
                  }`}
                />
              </button>
            </div>

            {/* Target page limit */}
            <div className="py-3 flex items-center justify-between gap-4">
              <div>
                <div className="font-medium text-sm">{t(lang, 'pageLimitLabel')}</div>
                <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                  {t(lang, 'pageLimitDesc')}
                </div>
              </div>
              <div className="flex items-center gap-1.5">
                <input
                  type="number"
                  min={1}
                  max={500}
                  value={pageLimitStr}
                  onChange={(e) => setPageLimitStr(e.target.value)}
                  placeholder="—"
                  className="w-20 h-[34px] px-2.5 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] font-mono text-sm text-center focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                />
                <span className="text-[13px] text-[var(--pw-text-muted)]">{t(lang, 'pageLimitUnit')}</span>
              </div>
            </div>

            {/* Clean Aux & Rebuild */}
            <div className="py-3 flex items-center justify-between gap-4">
              <div>
                <div className="font-medium text-sm">{t(lang, 'buildCacheLabel')}</div>
                <div className="text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                  {t(lang, 'buildCacheDesc')}
                </div>
              </div>
              <button
                type="button"
                onClick={handleCleanRebuild}
                disabled={rebuilding}
                className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[13px] font-medium shrink-0"
              >
                {rebuilding ? (
                  <Loader2 className="w-4 h-4 animate-spin" />
                ) : (
                  <RotateCcw className="w-4 h-4" />
                )}
                <span>Clean Aux &amp; Rebuild</span>
              </button>
            </div>
          </div>

          {/* Integrated PAPER_SUMMARY.md Editor */}
          <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-4 space-y-2.5">
            <div className="flex items-center gap-1.5 font-medium text-sm">
              <FileText className="w-4 h-4 text-[var(--pw-text-muted)]" />
              <span>{t(lang, 'summaryEditorTitle')}</span>
            </div>
            <p className="text-[12.5px] text-[var(--pw-text-muted)]">
              {t(lang, 'summaryEditorDesc')}
            </p>
            <div className="flex items-center gap-1.5 flex-wrap">
              {SUMMARY_TEMPLATES.map((tpl) => (
                <button
                  key={tpl.label}
                  type="button"
                  onClick={() =>
                    setSummaryText((cur) => (cur.trim() ? `${cur.trim()}\n\n${tpl.content}` : tpl.content))
                  }
                  className="px-2.5 py-1 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-xs text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)]"
                >
                  + {tpl.label}
                </button>
              ))}
            </div>
            <textarea
              value={summaryText}
              onChange={(e) => setSummaryText(e.target.value)}
              rows={7}
              placeholder="例：目标期刊 IEEE TCAD（限 12 页）；系统简称 \sysname；向量使用 \vect{x}；请勿改动表 1 实测基准数据..."
              className="w-full rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] p-3 font-mono text-[13px] leading-6 focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
            />
          </div>
        </div>

        {/* Footer */}
        <div className="h-14 shrink-0 px-5 border-t border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="h-[36px] px-4 rounded-full border border-[var(--pw-border)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)] text-sm"
          >
            {t(lang, 'cancel')}
          </button>
          <button
            type="button"
            onClick={handleSave}
            disabled={saving}
            className="inline-flex items-center gap-1.5 h-[36px] px-4 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-40 font-medium text-sm"
          >
            {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Check className="w-4 h-4" />}
            <span>{t(lang, 'saveProjectSettings')}</span>
          </button>
        </div>
      </div>
    </div>
  )
}
