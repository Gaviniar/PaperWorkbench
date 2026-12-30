import { memo, useMemo, useState } from 'react'
import {
  FileCode2,
  FolderTree,
  History,
  Image as ImageIcon,
  ListTree,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RotateCcw,
  Trash2,
  X,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import type {
  ChatSessionMeta,
  DocumentBlockView,
  MarkItem,
  ProjectFigureAsset,
  UndoableTurnInfo,
  WorkspaceProjectItem,
} from '../types'

export type SidebarTab = 'outline' | 'history' | 'files'

interface LeftSidebarProps {
  open: boolean
  activeTab: SidebarTab
  blocks: DocumentBlockView[]
  marks: MarkItem[]
  activeBlockId: string
  workspaces: WorkspaceProjectItem[]
  currentProjectRoot: string
  sessions: ChatSessionMeta[]
  activeSessionId: string
  undoableTurn: UndoableTurnInfo | null
  undoBusy: boolean
  sourceFiles: string[]
  figures: ProjectFigureAsset[]
  lang?: UiLanguage
  onToggleOpen: () => void
  onChangeTab: (tab: SidebarTab) => void
  onJumpToBlock: (blk: DocumentBlockView) => void
  onOpenProject: (dir: string) => Promise<void>
  onLoadSession: (sessionId: string) => Promise<void>
  onDeleteSession: (sessionId: string) => Promise<void>
  onNewSession: () => void
  onUndoLastTurn: () => Promise<void>
  onOpenSourceFile: (file: string) => void
}

interface OutlineItem {
  block: DocumentBlockView
  label: string
  level: number
  openMarksCount: number
}

export const LeftSidebar = memo(function LeftSidebar({
  open,
  activeTab,
  blocks,
  marks,
  activeBlockId,
  workspaces,
  currentProjectRoot,
  sessions,
  activeSessionId,
  undoableTurn,
  undoBusy,
  sourceFiles,
  figures,
  lang = 'zh',
  onToggleOpen,
  onChangeTab,
  onJumpToBlock,
  onOpenProject,
  onLoadSession,
  onDeleteSession,
  onNewSession,
  onUndoLastTurn,
  onOpenSourceFile,
}: LeftSidebarProps) {
  const [previewFig, setPreviewFig] = useState<ProjectFigureAsset | null>(null)

  // Build hierarchical section outline with live open #Mark counts per section
  const outlineItems = useMemo<OutlineItem[]>(() => {
    const openMarks = marks.filter((m) => m.status === 'open' || m.status === 'in_review')
    const headings = blocks
      .map((blk, index) => ({ blk, index }))
      .filter(({ blk }) => blk.kind === 'title' || blk.kind === 'abstract' || blk.kind === 'heading')

    return headings.map((item, hIdx) => {
      const nextIndex = hIdx + 1 < headings.length ? headings[hIdx + 1].index : blocks.length
      const sectionBlockIds = new Set<string>()
      let minLine = item.blk.start_line
      let maxLine = item.blk.end_line
      for (let i = item.index; i < nextIndex; i++) {
        const b = blocks[i]
        sectionBlockIds.add(b.block_id)
        if (b.file === item.blk.file) {
          minLine = Math.min(minLine, b.start_line)
          maxLine = Math.max(maxLine, b.end_line)
        }
      }

      const count = openMarks.filter(
        (m) =>
          (m.block_id && sectionBlockIds.has(m.block_id)) ||
          (!m.block_id && m.file === item.blk.file && m.start_line >= minLine && m.start_line <= maxLine),
      ).length

      const rawLabel = (item.blk.translated_text || item.blk.skeleton_text || item.blk.raw_tex)
        .replace(/\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{?|\}/g, '')
        .trim()
      const label =
        item.blk.kind === 'abstract'
          ? 'Abstract · 摘要'
          : rawLabel.slice(0, 64) || item.blk.kind
      return {
        block: item.blk,
        label,
        level: item.blk.kind === 'title' ? 0 : item.blk.kind === 'abstract' ? 1 : Math.max(1, item.blk.level),
        openMarksCount: count,
      }
    })
  }, [blocks, marks])

  const handleRailClick = (tab: SidebarTab) => {
    if (open && activeTab === tab) {
      onToggleOpen()
    } else {
      onChangeTab(tab)
      if (!open) onToggleOpen()
    }
  }

  return (
    <aside className="shrink-0 flex h-full border-r border-[var(--pw-border)] bg-[var(--pw-bg-surface)] select-none">
      {/* 38px Always-Visible Minimalist Icon Rail */}
      <div className="w-[38px] shrink-0 flex flex-col items-center justify-between py-2 border-r border-[var(--pw-border)]/70 bg-[var(--pw-bg-subtle)]/50">
        <div className="flex flex-col items-center gap-1">
          <button
            type="button"
            onClick={() => handleRailClick('outline')}
            title={t(lang, 'sidebarOutlineTooltip')}
            className={`w-7 h-7 rounded-lg flex items-center justify-center transition-colors ${
              open && activeTab === 'outline'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs border border-[var(--pw-border)]'
                : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]'
            }`}
          >
            <ListTree className="w-4 h-4" />
          </button>

          <button
            type="button"
            onClick={() => handleRailClick('history')}
            title={t(lang, 'sidebarHistoryTooltip')}
            className={`w-7 h-7 rounded-lg flex items-center justify-center transition-colors relative ${
              open && activeTab === 'history'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs border border-[var(--pw-border)]'
                : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]'
            }`}
          >
            <History className="w-4 h-4" />
            {undoableTurn && (
              <span className="absolute top-1 right-1 w-1.5 h-1.5 rounded-full bg-emerald-500" />
            )}
          </button>

          <button
            type="button"
            onClick={() => handleRailClick('files')}
            title={t(lang, 'sidebarFilesTooltip')}
            className={`w-7 h-7 rounded-lg flex items-center justify-center transition-colors ${
              open && activeTab === 'files'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs border border-[var(--pw-border)]'
                : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]'
            }`}
          >
            <FolderTree className="w-4 h-4" />
          </button>
        </div>

        <button
          type="button"
          onClick={onToggleOpen}
          title={open ? t(lang, 'sidebarCollapse') : t(lang, 'sidebarExpand')}
          className="w-7 h-7 rounded-lg flex items-center justify-center text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]"
        >
          {open ? <PanelLeftClose className="w-3.5 h-3.5" /> : <PanelLeftOpen className="w-3.5 h-3.5" />}
        </button>
      </div>

      {/* 260px Collapsible Drawer */}
      {open && (
        <div className="w-[260px] shrink-0 flex flex-col h-full bg-[var(--pw-bg-surface)] text-sm">
          {/* Drawer Header */}
          <div className="h-11 shrink-0 px-3.5 border-b border-[var(--pw-border)] flex items-center justify-between">
            <span className="font-semibold text-[var(--pw-text-primary)] text-sm">
              {activeTab === 'outline'
                ? t(lang, 'sidebarOutline')
                : activeTab === 'history'
                  ? t(lang, 'sidebarHistory')
                  : t(lang, 'sidebarFiles')}
            </span>
            {activeTab === 'history' && (
              <button
                type="button"
                onClick={onNewSession}
                title={t(lang, 'historyNewTooltip')}
                className="p-1.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
              >
                <Plus className="w-4 h-4" />
              </button>
            )}
          </div>

          {/* Drawer Content */}
          <div className="flex-1 overflow-y-auto p-2.5 space-y-2.5">
            {activeTab === 'outline' && (
              <div className="space-y-0.5">
                {outlineItems.length === 0 && (
                  <div className="text-[13px] text-[var(--pw-text-muted)] text-center py-8 px-2">
                    {t(lang, 'outlineEmpty')}
                  </div>
                )}
                {outlineItems.map((item) => {
                  const isActive = item.block.block_id === activeBlockId
                  const indent =
                    item.level === 0
                      ? 'pl-2.5 font-semibold'
                      : item.level === 1
                        ? 'pl-2.5 font-medium'
                        : item.level === 2
                          ? 'pl-5'
                          : 'pl-8 text-[13px]'
                  return (
                    <button
                      key={item.block.block_id}
                      type="button"
                      onClick={() => onJumpToBlock(item.block)}
                      className={`w-full text-left pr-2.5 py-2 rounded-md flex items-center justify-between gap-1.5 transition-colors ${indent} ${
                        isActive
                          ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                          : 'text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-subtle)] hover:text-[var(--pw-text-primary)]'
                      }`}
                      title={`${item.label} (${item.block.file}:${item.block.start_line})`}
                    >
                      <span className="truncate text-sm">{item.label}</span>
                      {item.openMarksCount > 0 && (
                        <span className="shrink-0 px-1.5 py-0.5 rounded-full bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-primary)]">
                          #{item.openMarksCount}
                        </span>
                      )}
                    </button>
                  )
                })}
              </div>
            )}

            {activeTab === 'history' && (
              <div className="space-y-3.5">
                {/* Undo Last Accepted Turn Card */}
                <div className="rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)]/70 p-3 space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-[13px] font-medium text-[var(--pw-text-primary)]">
                      {t(lang, 'undoCardTitle')}
                    </span>
                    <span className="w-2 h-2 rounded-full bg-emerald-500" />
                  </div>
                  {undoableTurn ? (
                    <>
                      <div className="text-[12.5px] text-[var(--pw-text-muted)] line-clamp-2 leading-5">
                        {undoableTurn.user_prompt || t(lang, 'undoLastTurnBtn')}
                      </div>
                      <div className="text-xs font-mono text-[var(--pw-text-muted)] truncate">
                        {undoableTurn.files.join(', ')}
                      </div>
                      <button
                        type="button"
                        disabled={undoBusy}
                        onClick={onUndoLastTurn}
                        className="w-full inline-flex items-center justify-center gap-1.5 h-[34px] px-3 rounded-md border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[13px] font-medium text-[var(--pw-text-primary)] disabled:opacity-45"
                      >
                        <RotateCcw className={`w-4 h-4 ${undoBusy ? 'animate-spin' : ''}`} />
                        <span>{undoBusy ? t(lang, 'undoRestoring') : t(lang, 'undoLastTurnBtn')}</span>
                      </button>
                    </>
                  ) : (
                    <div className="text-[12.5px] text-[var(--pw-text-muted)]">
                      {t(lang, 'undoEmpty')}
                    </div>
                  )}
                </div>

                {/* Historical Short Sessions */}
                <div className="space-y-1">
                  <div className="px-1 text-xs uppercase tracking-wider text-[var(--pw-text-muted)]">
                    {t(lang, 'historySessions')} ({sessions.length})
                  </div>
                  {sessions.length === 0 ? (
                    <div className="px-2 py-3 text-[12.5px] text-[var(--pw-text-muted)]">
                      {t(lang, 'historyEmpty')}
                    </div>
                  ) : (
                    sessions.map((s) => {
                      const active = s.session_id === activeSessionId
                      return (
                        <div
                          key={s.session_id}
                          className={`group flex items-start justify-between gap-1 rounded-md px-2.5 py-2 transition-colors ${
                            active
                              ? 'bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)]'
                              : 'hover:bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)]'
                          }`}
                        >
                          <button
                            type="button"
                            onClick={() => onLoadSession(s.session_id)}
                            className="flex-1 min-w-0 text-left space-y-0.5"
                          >
                            <div className="flex items-center gap-1.5">
                              <MessageSquare className="w-3.5 h-3.5 text-[var(--pw-text-muted)] shrink-0" />
                              <span className="truncate text-[13px] font-medium text-[var(--pw-text-primary)]">
                                {s.title}
                              </span>
                            </div>
                            <div className="text-xs font-mono text-[var(--pw-text-muted)] truncate">
                              {s.provider || 'agent'} · {s.message_count} {t(lang, 'messagesUnit')}
                            </div>
                          </button>
                          <button
                            type="button"
                            onClick={() => onDeleteSession(s.session_id)}
                            className="opacity-0 group-hover:opacity-100 p-1 rounded hover:bg-[var(--pw-bg-surface)] text-[var(--pw-text-muted)] hover:text-rose-500"
                            title="Delete"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      )
                    })
                  )}
                </div>

                {/* Quick Workspace Switcher */}
                {workspaces.length > 0 && (
                  <div className="space-y-1 pt-2 border-t border-[var(--pw-border)]/70">
                    <div className="px-1 text-xs uppercase tracking-wider text-[var(--pw-text-muted)]">
                      {t(lang, 'quickSwitchProject')}
                    </div>
                    {workspaces.slice(0, 6).map((w) => {
                      const isCur = w.path.toLowerCase() === currentProjectRoot.toLowerCase()
                      return (
                        <button
                          key={w.path}
                          type="button"
                          onClick={() => !isCur && onOpenProject(w.path)}
                          className={`w-full text-left px-2.5 py-1.5 rounded-md flex items-center justify-between gap-1 text-[13px] ${
                            isCur
                              ? 'bg-[var(--pw-bg-subtle)] text-[var(--pw-text-primary)] font-medium'
                              : 'text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-subtle)]'
                          }`}
                        >
                          <span className="truncate">{w.alias || w.name}</span>
                          {w.open_marks_count > 0 && (
                            <span className="font-mono text-xs text-[var(--pw-text-muted)]">
                              #{w.open_marks_count}
                            </span>
                          )}
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>
            )}

            {activeTab === 'files' && (
              <div className="space-y-3.5">
                <div className="space-y-0.5">
                  <div className="px-1 text-xs uppercase tracking-wider text-[var(--pw-text-muted)]">
                    {t(lang, 'sourceFilesTitle')} ({sourceFiles.length})
                  </div>
                  {sourceFiles.map((f) => (
                    <button
                      key={f}
                      type="button"
                      onClick={() => onOpenSourceFile(f)}
                      className="w-full text-left px-2.5 py-1.5 rounded-md hover:bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] flex items-center gap-2 font-mono text-[13px]"
                      title={f}
                    >
                      <FileCode2 className="w-4 h-4 shrink-0 text-[var(--pw-text-muted)]" />
                      <span className="truncate">{f}</span>
                    </button>
                  ))}
                </div>

                <div className="space-y-1.5 pt-2 border-t border-[var(--pw-border)]/70">
                  <div className="px-1 text-xs uppercase tracking-wider text-[var(--pw-text-muted)]">
                    {t(lang, 'figuresTitle')} ({figures.length})
                  </div>
                  {figures.length === 0 ? (
                    <div className="px-2 text-[12.5px] text-[var(--pw-text-muted)]">
                      {t(lang, 'figuresEmpty')}
                    </div>
                  ) : (
                    <div className="grid grid-cols-2 gap-1.5">
                      {figures.map((fig) => (
                        <button
                          key={fig.file}
                          type="button"
                          onClick={() => setPreviewFig(fig)}
                          className="group rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-app)] hover:border-[var(--pw-border-strong)] p-1.5 text-left space-y-1 overflow-hidden"
                          title={fig.file}
                        >
                          <div className="h-14 rounded bg-[var(--pw-bg-subtle)] flex items-center justify-center overflow-hidden">
                            {fig.is_image ? (
                              <img
                                src={fig.url}
                                alt={fig.name}
                                className="max-h-full max-w-full object-contain"
                                loading="lazy"
                              />
                            ) : (
                              <div className="flex flex-col items-center text-[var(--pw-text-muted)]">
                                <ImageIcon className="w-4 h-4" />
                                <span className="font-mono text-xs uppercase">{fig.ext}</span>
                              </div>
                            )}
                          </div>
                          <div className="font-mono text-xs text-[var(--pw-text-secondary)] truncate">
                            {fig.name}
                          </div>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* Figure Preview Lightbox */}
      {previewFig && (
        <div
          className="fixed inset-0 z-50 bg-black/60 backdrop-blur-[1px] flex items-center justify-center p-6"
          onClick={() => setPreviewFig(null)}
        >
          <div
            className="max-w-[78vw] max-h-[82vh] rounded-2xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] shadow-2xl p-4 flex flex-col gap-3"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-4 text-xs">
              <span className="font-mono font-medium text-[var(--pw-text-primary)] truncate">
                {previewFig.file}
              </span>
              <button
                type="button"
                onClick={() => setPreviewFig(null)}
                className="p-1 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="flex-1 min-h-0 flex items-center justify-center overflow-auto bg-[var(--pw-bg-app)] rounded-lg p-3">
              {previewFig.is_image ? (
                <img
                  src={previewFig.url}
                  alt={previewFig.name}
                  className="max-w-full max-h-[68vh] object-contain"
                />
              ) : (
                <div className="text-xs text-[var(--pw-text-muted)] p-8 text-center space-y-2">
                  <p className="font-mono">{previewFig.file}</p>
                  <p>矢量 PDF/EPS 资源（{(previewFig.size / 1024).toFixed(1)} KB）</p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </aside>
  )
})
