import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { memo, useEffect, useState } from 'react'
import {
  AlertTriangle,
  ArrowUpCircle,
  BookOpen,
  Bookmark,
  Check,
  ChevronDown,
  Code2,
  ExternalLink,
  FolderOpen,
  GitCompare,
  Languages,
  Loader2,
  Lock,
  Moon,
  PanelRightClose,
  PanelRightOpen,
  Pencil,
  Pin,
  PinOff,
  Play,
  Search,
  Settings,
  SlidersHorizontal,
  Sun,
  Trash2,
  Unlock,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import type {
  ActiveSelectionState,
  CompileResult,
  MarkItem,
  ProjectInfo,
  UpdateCheckResponse,
  WorkspaceProjectItem,
} from '../types'
import { MarksQueue } from './MarksQueue'
import { SelectMenu } from './ui/SelectMenu'

interface TopBarProps {
  project: ProjectInfo | null
  workspaces: WorkspaceProjectItem[]
  compiling: boolean
  translating: boolean
  lastCompile: CompileResult | null
  middleMode: 'translation' | 'diff' | 'source'
  hasPendingDiff: boolean
  mcpMode: boolean
  lockedSelection: ActiveSelectionState | null
  marks: MarkItem[]
  activeMarkId: number | null
  theme: 'light' | 'dark'
  lang: UiLanguage
  settingsShortcut?: string
  availableUpdate?: UpdateCheckResponse | null
  onOpenUpdateModal?: () => void
  onOpenProject: (dir: string) => Promise<void>
  onPatchWorkspace: (path: string, patch: { alias?: string; pinned?: boolean }) => Promise<void>
  onRemoveWorkspace: (dir: string) => Promise<void>
  onOpenProjectSettings: () => void
  onOpenGlobalSettings: () => void
  onOpenBuildInspector: () => void
  onRevealPdf: () => void
  onOpenCommandPalette: () => void
  onCompile: (compiler?: string) => Promise<void>
  onTranslateAll: () => Promise<void>
  onChangeMiddleMode: (mode: 'translation' | 'diff' | 'source') => void
  onOpenGlossary: () => void
  onToggleMcpMode: () => void
  onUnlockSelection: () => void
  onToggleTheme: () => void
  onToggleMark: (markId: number, selected: boolean) => Promise<void>
  onToggleAllMarks: (selected: boolean) => Promise<void>
  onEditMarkInstruction: (markId: number, instruction: string) => Promise<void>
  onDeleteMark: (markId: number) => Promise<void>
  onJumpToMark: (mark: MarkItem) => void
}

const COMPILER_OPTIONS = [
  { value: 'auto', label: 'auto', description: '按导言区自动选择引擎' },
  { value: 'pdflatex', label: 'pdflatex', description: '标准英文论文快速编译' },
  { value: 'xelatex', label: 'xelatex', description: '中文 / fontspec 模板' },
  { value: 'lualatex', label: 'lualatex', description: '现代 LuaTeX 引擎' },
]

export const TopBar = memo(function TopBar({
  project,
  workspaces,
  compiling,
  translating,
  lastCompile,
  middleMode,
  hasPendingDiff,
  mcpMode,
  lockedSelection,
  marks,
  activeMarkId,
  theme,
  lang,
  settingsShortcut = 'Ctrl+,',
  availableUpdate = null,
  onOpenUpdateModal,
  onOpenProject,
  onPatchWorkspace,
  onRemoveWorkspace,
  onOpenProjectSettings,
  onOpenGlobalSettings,
  onOpenBuildInspector,
  onRevealPdf,
  onOpenCommandPalette,
  onCompile,
  onTranslateAll,
  onChangeMiddleMode,
  onOpenGlossary,
  onToggleMcpMode,
  onUnlockSelection,
  onToggleTheme,
  onToggleMark,
  onToggleAllMarks,
  onEditMarkInstruction,
  onDeleteMark,
  onJumpToMark,
}: TopBarProps) {
  const [showBrowserFallbackDialog, setShowBrowserFallbackDialog] = useState(false)
  const [showMcpMarksPopover, setShowMcpMarksPopover] = useState(false)
  const [dirInput, setDirInput] = useState('')
  const [compilerChoice, setCompilerChoice] = useState(project?.compiler || 'auto')
  const [editingAliasPath, setEditingAliasPath] = useState<string | null>(null)
  const [aliasDraft, setAliasDraft] = useState('')

  useEffect(() => {
    if (project?.compiler) {
      setCompilerChoice(project.compiler)
    }
  }, [project?.compiler])

  const openMarks = marks.filter((m) => m.status === 'open')
  const checkedOpenCount = openMarks.filter((m) => m.selected).length

  const isDesktop = Boolean(window.paperDesktop?.isDesktop)
  const isWinDesktop = isDesktop && window.paperDesktop?.platform === 'win32'
  const isMacDesktop = isDesktop && window.paperDesktop?.platform === 'darwin'

  const handleBrowseFolder = async () => {
    if (window.paperDesktop?.openFolderDialog) {
      const picked = await window.paperDesktop.openFolderDialog()
      if (picked) {
        await onOpenProject(picked)
      }
      return
    }
    setDirInput(project?.root_dir || '')
    setShowBrowserFallbackDialog(true)
  }

  const handleFallbackOpen = async () => {
    if (!dirInput.trim()) return
    await onOpenProject(dirInput.trim())
    setShowBrowserFallbackDialog(false)
  }

  const activeWorkspace = workspaces.find(
    (w) => project && w.path.toLowerCase() === project.root_dir.toLowerCase(),
  )
  const projectDisplayName =
    activeWorkspace?.alias || (project ? project.root_dir.split(/[\\/]/).pop() : '加载中...')

  const pageLimit = project?.page_limit ?? null
  const overPageLimit = Boolean(
    lastCompile?.ok && pageLimit && pageLimit > 0 && lastCompile.page_count > pageLimit,
  )

  return (
    <header
      className={`pw-titlebar-drag h-12 shrink-0 bg-[var(--pw-bg-surface)] border-b border-[var(--pw-border)] px-3 flex items-center justify-between gap-2 text-sm select-none ${
        isWinDesktop ? 'pr-[142px]' : ''
      } ${isMacDesktop ? 'pl-[76px]' : ''}`}
    >
      {/* Left: Workspace Project Switcher + Project Settings + Build Controls */}
      <div className="pw-titlebar-no-drag flex items-center gap-1.5 min-w-0">
        <div className="flex items-center gap-1.5 font-semibold text-[var(--pw-text-primary)] tracking-tight pr-2 border-r border-[var(--pw-border)] shrink-0">
          <span className="w-2 h-2 rounded-full bg-[var(--pw-text-primary)]" />
          <span>Paper Workbench</span>
        </div>

        {/* Workspace Switcher Dropdown */}
        <DropdownMenu.Root
          onOpenChange={(open) => {
            if (!open) setEditingAliasPath(null)
          }}
        >
          <DropdownMenu.Trigger asChild>
            <button
              type="button"
              title={project?.root_dir || '选择论文工作区'}
              className="inline-flex items-center gap-1.5 h-[34px] px-2.5 rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] max-w-[260px] transition-colors focus:outline-none text-sm"
            >
              <FolderOpen className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
              <span className="truncate font-medium">
                {project ? `${projectDisplayName} / ${project.main_tex}` : '加载中...'}
              </span>
              {project && (
                <span className="text-xs px-1.5 py-0.5 rounded bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)] text-[var(--pw-text-muted)] font-mono shrink-0">
                  r{project.doc_revision}
                </span>
              )}
              <ChevronDown className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
            </button>
          </DropdownMenu.Trigger>

          <DropdownMenu.Portal>
            <DropdownMenu.Content
              align="start"
              sideOffset={6}
              className="z-50 w-[390px] rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] p-1.5 shadow-xl text-sm text-[var(--pw-text-primary)]"
            >
              <DropdownMenu.Item
                onSelect={handleBrowseFolder}
                className="flex items-center gap-2 rounded-lg px-2.5 py-2 font-medium cursor-pointer outline-none data-[highlighted]:bg-[var(--pw-bg-hover)]"
              >
                <FolderOpen className="w-4 h-4 text-[var(--pw-text-secondary)]" />
                <span>{isDesktop ? t(lang, 'addWorkspace') : t(lang, 'addWorkspaceBrowser')}</span>
              </DropdownMenu.Item>

              {workspaces.length > 0 && (
                <>
                  <DropdownMenu.Separator className="my-1 h-px bg-[var(--pw-border)]" />
                  <div className="px-2.5 py-1 text-xs uppercase tracking-wider text-[var(--pw-text-muted)] flex items-center justify-between">
                    <span>{t(lang, 'workspaces')}</span>
                    <span className="font-mono">{workspaces.length}</span>
                  </div>
                  <div className="max-h-[300px] overflow-y-auto space-y-0.5">
                    {workspaces.map((item) => {
                      const isCurrent =
                        project && item.path.toLowerCase() === project.root_dir.toLowerCase()
                      const isEditing = editingAliasPath === item.path
                      return (
                        <div
                          key={item.path}
                          className={`group flex items-center justify-between gap-1 rounded-lg pr-1 transition-colors ${
                            isCurrent
                              ? 'bg-[var(--pw-bg-subtle)] border border-[var(--pw-border)]'
                              : 'hover:bg-[var(--pw-bg-hover)] border border-transparent'
                          }`}
                        >
                          {isEditing ? (
                            <div
                              className="flex-1 flex items-center gap-1 px-2 py-1.5"
                              onClick={(e) => e.stopPropagation()}
                              onKeyDown={(e) => e.stopPropagation()}
                            >
                              <input
                                type="text"
                                value={aliasDraft}
                                onChange={(e) => setAliasDraft(e.target.value)}
                                onKeyDown={async (e) => {
                                  if (e.key === 'Enter') {
                                    await onPatchWorkspace(item.path, { alias: aliasDraft })
                                    setEditingAliasPath(null)
                                  } else if (e.key === 'Escape') {
                                    setEditingAliasPath(null)
                                  }
                                }}
                                autoFocus
                                className="flex-1 min-w-0 px-2 py-0.5 rounded border border-[var(--pw-border-strong)] bg-[var(--pw-bg-surface)] text-xs focus:outline-none"
                              />
                              <button
                                type="button"
                                onClick={async () => {
                                  await onPatchWorkspace(item.path, { alias: aliasDraft })
                                  setEditingAliasPath(null)
                                }}
                                className="p-1 rounded bg-[var(--pw-accent)] text-[var(--pw-accent-fg)]"
                                title="保存别名"
                              >
                                <Check className="w-3 h-3" />
                              </button>
                            </div>
                          ) : (
                            <DropdownMenu.Item
                              disabled={!item.exists}
                              onSelect={() => onOpenProject(item.path)}
                              className="flex-1 min-w-0 px-2.5 py-1.5 cursor-pointer outline-none data-[disabled]:opacity-45"
                            >
                              <div className="flex items-center gap-1.5 min-w-0">
                                {item.pinned && (
                                  <Pin className="w-2.5 h-2.5 text-[var(--pw-text-secondary)] shrink-0" />
                                )}
                                <span className="font-medium truncate text-[var(--pw-text-primary)]">
                                  {item.alias || item.name}
                                </span>
                                {item.open_marks_count > 0 && (
                                  <span
                                    className="px-1.5 py-0.5 rounded-full bg-[var(--pw-bg-surface)] border border-[var(--pw-border)] font-mono text-xs text-[var(--pw-text-secondary)] shrink-0"
                                    title={`${item.open_marks_count} 条待处理批注`}
                                  >
                                    #{item.open_marks_count}
                                  </span>
                                )}
                                {!item.exists && (
                                  <span className="text-xs text-rose-500 shrink-0">目录缺失</span>
                                )}
                              </div>
                              <div className="text-xs text-[var(--pw-text-muted)] font-mono truncate">
                                {item.path}
                              </div>
                            </DropdownMenu.Item>
                          )}

                          {!isEditing && (
                            <div className="opacity-0 group-hover:opacity-100 flex items-center gap-0.5 shrink-0 transition-opacity">
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  onPatchWorkspace(item.path, { pinned: !item.pinned })
                                }}
                                className="p-1 rounded hover:bg-[var(--pw-bg-surface)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                                title={item.pinned ? '取消置顶' : '置顶工作区'}
                              >
                                {item.pinned ? (
                                  <PinOff className="w-3 h-3" />
                                ) : (
                                  <Pin className="w-3 h-3" />
                                )}
                              </button>
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  setEditingAliasPath(item.path)
                                  setAliasDraft(item.alias || item.name)
                                }}
                                className="p-1 rounded hover:bg-[var(--pw-bg-surface)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
                                title="自定义别名"
                              >
                                <Pencil className="w-3 h-3" />
                              </button>
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  onRemoveWorkspace(item.path)
                                }}
                                className="p-1 rounded hover:bg-[var(--pw-bg-surface)] text-[var(--pw-text-muted)] hover:text-rose-500"
                                title="从工作区列表移除"
                              >
                                <Trash2 className="w-3 h-3" />
                              </button>
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                </>
              )}
            </DropdownMenu.Content>
          </DropdownMenu.Portal>
        </DropdownMenu.Root>

        {/* Project Settings Drawer Trigger */}
        <button
          type="button"
          onClick={onOpenProjectSettings}
          className="h-[34px] w-[34px] inline-flex items-center justify-center rounded-md hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors"
          title={t(lang, 'projectSettings') + '（主文件 / 编译器 / shell-escape / 页数限制 / PAPER_SUMMARY）'}
        >
          <SlidersHorizontal className="w-4 h-4" />
        </button>

        {/* Browser-only fallback dialog when not running inside Electron */}
        {showBrowserFallbackDialog && (
          <div className="fixed inset-0 z-50 bg-black/40 backdrop-blur-[1px] flex items-start justify-center pt-20">
            <div className="bg-[var(--pw-bg-elevated)] rounded-xl shadow-2xl border border-[var(--pw-border)] w-[500px] p-4 space-y-3">
              <div className="font-semibold text-sm text-[var(--pw-text-primary)]">
                打开本地 LaTeX 论文目录
              </div>
              <input
                type="text"
                value={dirInput}
                onChange={(e) => setDirInput(e.target.value)}
                placeholder="例如: /path/to/my-latex-paper"
                className="w-full px-3 py-2 text-xs rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--pw-ring)] font-mono"
                onKeyDown={(e) => e.key === 'Enter' && handleFallbackOpen()}
                autoFocus
              />
              <div className="flex justify-end gap-2">
                <button
                  onClick={() => setShowBrowserFallbackDialog(false)}
                  className="px-3 py-1.5 rounded-lg border border-[var(--pw-border)] text-[var(--pw-text-secondary)] hover:bg-[var(--pw-bg-hover)]"
                >
                  取消
                </button>
                <button
                  onClick={handleFallbackOpen}
                  className="px-3 py-1.5 rounded-lg bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] font-medium hover:opacity-90"
                >
                  打开工程
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Compiler Capsule & Build */}
        <div className="flex items-center gap-1.5 pl-2 border-l border-[var(--pw-border)]">
          <SelectMenu
            value={compilerChoice}
            options={COMPILER_OPTIONS}
            onChange={(v) => setCompilerChoice(v)}
            title="选择 LaTeX 编译器"
          />

          <button
            onClick={() => onCompile(compilerChoice)}
            disabled={compiling}
            className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-50 text-sm font-medium transition-opacity"
          >
            {compiling ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
            <span>{t(lang, 'compile')}</span>
          </button>

          {lastCompile && (
            <button
              type="button"
              onClick={onOpenBuildInspector}
              className={`inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border text-[12.5px] transition-colors hover:opacity-85 ${
                overPageLimit
                  ? 'border-amber-500/50 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                  : 'border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-[var(--pw-text-secondary)]'
              }`}
              title={
                overPageLimit
                  ? `${t(lang, 'pageLimitExceeded')}：当前 ${lastCompile.page_count} 页，超过目标上限 ${pageLimit} 页（点击展开编译与排版检查器）`
                  : `点击展开《编译与排版检查器》\n${lastCompile.summary_text}`
              }
            >
              {overPageLimit ? (
                <AlertTriangle className="w-4 h-4 text-amber-500 shrink-0" />
              ) : (
                <span
                  className={`w-2 h-2 rounded-full ${
                    lastCompile.ok ? 'bg-emerald-500' : 'bg-rose-500'
                  }`}
                />
              )}
              <span className="font-mono text-[12.5px]">
                {lastCompile.ok
                  ? pageLimit
                    ? `${lastCompile.page_count}/${pageLimit}p · ${lastCompile.duration_ms}ms`
                    : `${lastCompile.page_count}p · ${lastCompile.duration_ms}ms`
                  : `${lastCompile.errors.length} err`}
              </span>
            </button>
          )}

          {project?.pdf_ready && (
            <button
              type="button"
              onClick={onRevealPdf}
              className="h-[34px] w-[34px] inline-flex items-center justify-center rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors"
              title="在文件夹中显示最新生成的 PDF"
            >
              <ExternalLink className="w-4 h-4" />
            </button>
          )}
        </div>
      </div>

      {/* Center: Segmented Middle Mode Switcher + Translation & Glossary */}
      <div className="pw-titlebar-no-drag flex items-center gap-1.5">
        <div className="inline-flex items-center bg-[var(--pw-bg-subtle)] p-0.5 rounded-full border border-[var(--pw-border)]">
          <button
            onClick={() => onChangeMiddleMode('translation')}
            className={`px-3 py-1 rounded-full flex items-center gap-1.5 text-sm font-medium transition-colors ${
              middleMode === 'translation'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
            }`}
          >
            <Languages className="w-4 h-4" />
            <span>{t(lang, 'translation')}</span>
          </button>

          <button
            onClick={() => onChangeMiddleMode('diff')}
            disabled={!hasPendingDiff}
            className={`px-3 py-1 rounded-full flex items-center gap-1.5 text-sm font-medium transition-colors ${
              middleMode === 'diff'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                : hasPendingDiff
                  ? 'text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]'
                  : 'text-[var(--pw-text-muted)] opacity-45 cursor-not-allowed'
            }`}
          >
            <GitCompare className="w-4 h-4" />
            <span>{t(lang, 'diff')}</span>
            {hasPendingDiff && <span className="w-2 h-2 rounded-full bg-amber-500" />}
          </button>

          <button
            onClick={() => onChangeMiddleMode('source')}
            className={`px-3 py-1 rounded-full flex items-center gap-1.5 text-sm font-medium transition-colors ${
              middleMode === 'source'
                ? 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] shadow-2xs'
                : 'text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]'
            }`}
          >
            <Code2 className="w-4 h-4" />
            <span>{t(lang, 'source')}</span>
          </button>
        </div>

        <button
          onClick={onTranslateAll}
          disabled={translating || !project?.translation_configured}
          title={
            project?.translation_configured
              ? `使用 ${project.translation_model} 增量翻译未缓存段落`
              : '请在设置 → 同步翻译与隐私 中配置 API Key 或切换 Ollama'
          }
          className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] disabled:opacity-45 text-sm font-medium transition-colors"
        >
          {translating ? (
            <Loader2 className="w-4 h-4 animate-spin" />
          ) : (
            <Languages className="w-4 h-4 text-[var(--pw-text-muted)]" />
          )}
          <span>{t(lang, 'incrementalTranslate')}</span>
        </button>

        <button
          onClick={onOpenGlossary}
          className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-primary)] text-sm font-medium transition-colors"
        >
          <BookOpen className="w-4 h-4 text-[var(--pw-text-muted)]" />
          <span>
            {t(lang, 'glossary')} ({project?.stats.glossary_terms ?? 0})
          </span>
        </button>
      </div>

      {/* Right: MCP Marks Counter, MCP Lock Pill, Theme, Settings Gear, Dual-Screen MCP */}
      <div className="pw-titlebar-no-drag flex items-center gap-1.5 relative">
        {(mcpMode || openMarks.length > 0) && (
          <div className="relative">
            <button
              type="button"
              onClick={() => setShowMcpMarksPopover((v) => !v)}
              className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[13px] text-[var(--pw-text-primary)] font-medium transition-colors"
              title="查看或勾选待办批注（外部 T3 Code 可通过 paper_list_marks 一键读取已勾选批注）"
            >
              <span
                className={`w-2 h-2 rounded-full ${
                  checkedOpenCount > 0 ? 'bg-emerald-500' : 'bg-zinc-400'
                }`}
              />
              <Bookmark className="w-4 h-4 text-[var(--pw-text-muted)]" />
              <span className="font-mono text-[12.5px]">
                {mcpMode ? 'MCP ' : ''}
                {checkedOpenCount}/{openMarks.length}
              </span>
            </button>

            {showMcpMarksPopover && (
              <>
                <div
                  className="fixed inset-0 z-40"
                  onClick={() => setShowMcpMarksPopover(false)}
                />
                <div className="absolute right-0 top-10 z-50 w-[380px]">
                  {openMarks.length > 0 || marks.some((m) => m.status === 'in_review') ? (
                    <MarksQueue
                      marks={marks}
                      activeMarkId={activeMarkId}
                      compact
                      onToggleMark={onToggleMark}
                      onToggleAll={onToggleAllMarks}
                      onEditInstruction={onEditMarkInstruction}
                      onDeleteMark={onDeleteMark}
                      onJumpToMark={(m) => {
                        onJumpToMark(m)
                        setShowMcpMarksPopover(false)
                      }}
                    />
                  ) : (
                    <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] p-4 text-center text-[13px] text-[var(--pw-text-muted)] shadow-xl">
                      暂无待办批注。在 PDF 划字、按住 Alt 框选图表，或在译文悬停点击「+ Mark」即可暂存批注。
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        )}

        {lockedSelection && (
          <div className="inline-flex items-center gap-1.5 h-[34px] px-2.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-[var(--pw-text-primary)] max-w-[200px]">
            <span className="w-2 h-2 rounded-full bg-emerald-500 shrink-0" />
            <Lock className="w-3.5 h-3.5 text-[var(--pw-text-muted)] shrink-0" />
            <span className="truncate font-mono text-xs">
              {lockedSelection.file}:{lockedSelection.start_line}-{lockedSelection.end_line}
            </span>
            <button
              onClick={onUnlockSelection}
              className="text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)]"
              title="解除 MCP 选区锁定"
            >
              <Unlock className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {availableUpdate?.has_update && onOpenUpdateModal && (
          <button
            type="button"
            onClick={onOpenUpdateModal}
            className="inline-flex items-center gap-1.5 h-[34px] px-2.5 rounded-full border border-emerald-500/40 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 text-xs font-medium transition-colors"
            title={`发现新版本 v${availableUpdate.latest_version}，点击查看更新详情`}
          >
            <ArrowUpCircle className="w-3.5 h-3.5 shrink-0" />
            <span className="font-mono">v{availableUpdate.latest_version}</span>
          </button>
        )}

        <button
          type="button"
          onClick={onOpenCommandPalette}
          className="inline-flex items-center gap-1.5 h-[34px] px-2.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] text-xs font-mono transition-colors"
          title="全局命令面板 (Ctrl+K)"
        >
          <Search className="w-3.5 h-3.5" />
          <span>Ctrl+K</span>
        </button>

        <button
          onClick={onToggleTheme}
          className="h-[34px] w-[34px] inline-flex items-center justify-center rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors"
          title={theme === 'dark' ? '切换浅色主题' : '切换深色主题'}
        >
          {theme === 'dark' ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
        </button>

        <button
          type="button"
          onClick={onOpenGlobalSettings}
          className="h-[34px] w-[34px] inline-flex items-center justify-center rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] transition-colors"
          title={`${t(lang, 'settings')} (${settingsShortcut})`}
        >
          <Settings className="w-4 h-4" />
        </button>

        <button
          onClick={onToggleMcpMode}
          className={`inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full border text-[13px] font-medium transition-colors ${
            mcpMode
              ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
              : 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-primary)] border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]'
          }`}
          title="折叠右侧内嵌对话框，进入双栏宽屏配合 T3 Code MCP 联动"
        >
          {mcpMode ? (
            <>
              <PanelRightOpen className="w-4 h-4" />
              <span>{t(lang, 'mcpDualScreen')}</span>
            </>
          ) : (
            <>
              <PanelRightClose className="w-4 h-4" />
              <span>{t(lang, 'mcpDualScreen')}</span>
            </>
          )}
        </button>
      </div>
    </header>
  )
})
