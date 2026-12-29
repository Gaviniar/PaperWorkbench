import { useEffect, useMemo, useRef, useState } from 'react'
import {
  FileCode2,
  FolderOpen,
  ListTree,
  Play,
  RotateCcw,
  Search,
  Settings,
  ShieldCheck,
  SlidersHorizontal,
  SunMoon,
  PanelLeft,
  PanelRight,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import type { DocumentBlockView, ProjectInfo, WorkspaceProjectItem } from '../types'

interface PaletteItem {
  id: string
  group: string
  label: string
  subtitle?: string
  icon: any
  run: () => void
}

interface CommandPaletteProps {
  open: boolean
  project: ProjectInfo | null
  blocks: DocumentBlockView[]
  workspaces: WorkspaceProjectItem[]
  canUndo: boolean
  lang?: UiLanguage
  onClose: () => void
  onJumpToBlock: (blk: DocumentBlockView) => void
  onOpenProject: (dir: string) => void
  onSwitchMainTex: (texFile: string) => void
  onCompile: () => void
  onRunCheck: () => void
  onUndoLastTurn: () => void
  onOpenSettings: () => void
  onOpenProjectSettings: () => void
  onToggleTheme: () => void
  onToggleSidebar: () => void
  onToggleMcp: () => void
}

export function CommandPalette({
  open,
  project,
  blocks,
  workspaces,
  canUndo,
  lang = 'zh',
  onClose,
  onJumpToBlock,
  onOpenProject,
  onSwitchMainTex,
  onCompile,
  onRunCheck,
  onUndoLastTurn,
  onOpenSettings,
  onOpenProjectSettings,
  onToggleTheme,
  onToggleSidebar,
  onToggleMcp,
}: CommandPaletteProps) {
  const [query, setQuery] = useState('')
  const [idx, setIdx] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (open) {
      setQuery('')
      setIdx(0)
      window.setTimeout(() => inputRef.current?.focus(), 15)
    }
  }, [open])

  const items = useMemo<PaletteItem[]>(() => {
    const out: PaletteItem[] = [
      {
        id: 'act-compile',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteCompile'),
        subtitle: 'Ctrl+B · latexmk + PDF + SyncTeX',
        icon: Play,
        run: onCompile,
      },
      {
        id: 'act-check',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteRunCheck'),
        subtitle: lang === 'en' ? 'Zero-token static scan + read-only Agent consistency audit' : '零 Token 静态扫描 + Agent 只读一致性核查',
        icon: ShieldCheck,
        run: onRunCheck,
      },
      {
        id: 'act-settings',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteSettings'),
        subtitle: 'Ctrl+,',
        icon: Settings,
        run: onOpenSettings,
      },
      {
        id: 'act-proj-settings',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteProjectSettings'),
        subtitle: 'main.tex / compiler / -shell-escape / page limit / PAPER_SUMMARY',
        icon: SlidersHorizontal,
        run: onOpenProjectSettings,
      },
      {
        id: 'act-sidebar',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteSidebar'),
        subtitle: 'Ctrl+Shift+E',
        icon: PanelLeft,
        run: onToggleSidebar,
      },
      {
        id: 'act-mcp',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteMcp'),
        subtitle: 'Ctrl+\\',
        icon: PanelRight,
        run: onToggleMcp,
      },
      {
        id: 'act-theme',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteTheme'),
        icon: SunMoon,
        run: onToggleTheme,
      },
    ]

    if (canUndo) {
      out.splice(2, 0, {
        id: 'act-undo',
        group: t(lang, 'paletteGroupActions'),
        label: t(lang, 'paletteUndo'),
        subtitle: lang === 'en' ? 'Restore pre-accept snapshot and rebuild' : '恢复源码快照并自动重编译',
        icon: RotateCcw,
        run: onUndoLastTurn,
      })
    }

    // Outline sections
    for (const blk of blocks) {
      if (blk.kind === 'heading' || blk.kind === 'title' || blk.kind === 'abstract') {
        const clean = (blk.translated_text || blk.skeleton_text || blk.raw_tex)
          .replace(/\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{?|\}/g, '')
          .trim()
        out.push({
          id: `sec-${blk.block_id}`,
          group: t(lang, 'paletteGroupSections'),
          label: blk.kind === 'abstract' ? 'Abstract' : clean.slice(0, 70),
          subtitle: `${blk.file}:${blk.start_line}`,
          icon: ListTree,
          run: () => onJumpToBlock(blk),
        })
      }
    }

    // Switch main_tex candidates
    for (const cand of project?.tex_candidates || []) {
      if (cand.has_documentclass && cand.file !== project?.main_tex) {
        out.push({
          id: `tex-${cand.file}`,
          group: t(lang, 'paletteGroupMainTex'),
          label: lang === 'en' ? `Switch main_tex to ${cand.file}` : `切换主文件为 ${cand.file}`,
          subtitle: '\\documentclass',
          icon: FileCode2,
          run: () => onSwitchMainTex(cand.file),
        })
      }
    }

    // Workspaces
    for (const w of workspaces) {
      if (w.exists) {
        out.push({
          id: `ws-${w.path}`,
          group: t(lang, 'paletteGroupWorkspaces'),
          label: w.alias || w.name,
          subtitle: w.path,
          icon: FolderOpen,
          run: () => onOpenProject(w.path),
        })
      }
    }

    return out
  }, [
    blocks,
    canUndo,
    lang,
    onCompile,
    onJumpToBlock,
    onOpenProject,
    onOpenProjectSettings,
    onOpenSettings,
    onRunCheck,
    onSwitchMainTex,
    onToggleMcp,
    onToggleSidebar,
    onToggleTheme,
    onUndoLastTurn,
    project?.main_tex,
    project?.tex_candidates,
    workspaces,
  ])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return items.slice(0, 18)
    return items
      .filter(
        (it) =>
          it.label.toLowerCase().includes(q) ||
          (it.subtitle || '').toLowerCase().includes(q) ||
          it.group.toLowerCase().includes(q),
      )
      .slice(0, 20)
  }, [items, query])

  useEffect(() => {
    setIdx(0)
  }, [query])

  if (!open) return null

  const runSelected = (item?: PaletteItem) => {
    if (!item) return
    onClose()
    item.run()
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-start justify-center pt-[12vh] px-4"
      onClick={onClose}
    >
      <div
        className="w-[600px] max-w-[94vw] rounded-2xl border border-[var(--pw-border-strong)] bg-[var(--pw-bg-elevated)] shadow-2xl overflow-hidden text-sm"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-[var(--pw-border)] flex items-center gap-2.5">
          <Search className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                e.preventDefault()
                onClose()
              } else if (e.key === 'ArrowDown') {
                e.preventDefault()
                setIdx((i) => (filtered.length ? (i + 1) % filtered.length : 0))
              } else if (e.key === 'ArrowUp') {
                e.preventDefault()
                setIdx((i) => (filtered.length ? (i - 1 + filtered.length) % filtered.length : 0))
              } else if (e.key === 'Enter') {
                e.preventDefault()
                runSelected(filtered[idx])
              }
            }}
            placeholder={t(lang, 'palettePlaceholder')}
            className="flex-1 bg-transparent text-sm text-[var(--pw-text-primary)] placeholder:text-[var(--pw-text-muted)] focus:outline-none"
          />
          <kbd className="px-2 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-muted)]">
            Esc
          </kbd>
        </div>

        <div className="max-h-[400px] overflow-y-auto p-1.5 space-y-0.5">
          {filtered.length === 0 ? (
            <div className="py-10 text-center text-[var(--pw-text-muted)]">{t(lang, 'paletteNoMatch')}</div>
          ) : (
            filtered.map((item, i) => {
              const Icon = item.icon
              const active = i === idx
              return (
                <button
                  key={item.id}
                  type="button"
                  onMouseEnter={() => setIdx(i)}
                  onClick={() => runSelected(item)}
                  className={`w-full text-left px-3 py-2.5 rounded-lg flex items-center justify-between gap-3 transition-colors ${
                    active
                      ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                      : 'text-[var(--pw-text-secondary)]'
                  }`}
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <Icon className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
                    <div className="min-w-0">
                      <div className="truncate font-medium text-sm text-[var(--pw-text-primary)]">
                        {item.label}
                      </div>
                      {item.subtitle && (
                        <div className="truncate text-xs font-mono text-[var(--pw-text-muted)]">
                          {item.subtitle}
                        </div>
                      )}
                    </div>
                  </div>
                  <span className="shrink-0 text-xs px-2 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] text-[var(--pw-text-muted)]">
                    {item.group}
                  </span>
                </button>
              )
            })
          )}
        </div>
      </div>
    </div>
  )
}
