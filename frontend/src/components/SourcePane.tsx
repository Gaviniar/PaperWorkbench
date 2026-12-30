import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import Editor from '@monaco-editor/react'
import { AlertTriangle, BookmarkPlus, Loader2, RefreshCw, Save } from 'lucide-react'
import { api } from '../services/api'
import type { MarkDraft } from '../types'
import { SelectMenu } from './ui/SelectMenu'

export interface SourceDraftEntry {
  projectRoot: string
  workspaceId: string
  content: string
  baseContent: string
  readonly?: boolean
  baseSha256: string
  loaded: boolean
  editVersion: number
}

interface SourcePaneProps {
  workspaceId: string
  projectRoot: string
  files: string[]
  defaultFile: string
  jumpTarget?: { file: string; line: number; seq: number } | null
  fontSize?: number
  theme: 'light' | 'dark'
  lockedReadOnly: boolean
  drafts: Record<string, SourceDraftEntry>
  onDraftsChange: Dispatch<SetStateAction<Record<string, SourceDraftEntry>>>
  onSaved: () => Promise<void>
  onRequestMark: (draft: MarkDraft) => void
}

interface EditorSelectionState {
  startLine: number
  endLine: number
  selectedText: string
  rawLinesText: string
}

function buildMonacoModelUri(projectRoot: string, file: string): string {
  const normRoot = projectRoot.replace(/\\/g, '/').replace(/^\/+/, '').replace(/\/+$/, '')
  const normFile = file.replace(/\\/g, '/').replace(/^\/+/, '')
  return `inmemory://paper-workbench/${encodeURI(normRoot)}/${encodeURI(normFile)}`
}

export function SourcePane({
  workspaceId,
  projectRoot,
  files,
  defaultFile,
  jumpTarget,
  fontSize = 13,
  theme,
  lockedReadOnly,
  drafts,
  onDraftsChange,
  onSaved,
  onRequestMark,
}: SourcePaneProps) {
  const editorRef = useRef<any>(null)
  const monacoRef = useRef<any>(null)
  const pendingLineRef = useRef<number | null>(null)
  const requestSeqRef = useRef<number>(0)
  const switchingModelRef = useRef<boolean>(false)
  const consumedJumpSeqRef = useRef<number>(-1)
  const draftsRef = useRef(drafts)
  draftsRef.current = drafts

  const [selectedFile, setSelectedFile] = useState(defaultFile || files[0] || '')
  const selectedFileRef = useRef(selectedFile)
  selectedFileRef.current = selectedFile
  const [loadingFile, setLoadingFile] = useState(false)
  const [diskLoadGen, setDiskLoadGen] = useState(0)
  const [saving, setSaving] = useState(false)
  const [statusMsg, setStatusMsg] = useState('')
  const [conflictMsg, setConflictMsg] = useState('')
  const [editorSel, setEditorSel] = useState<EditorSelectionState | null>(null)

  const selectFileSafely = useCallback((nextFile: string) => {
    if (nextFile !== selectedFileRef.current) {
      switchingModelRef.current = true
      editorRef.current = null
      setSelectedFile(nextFile)
    }
  }, [])

  // Reset selected file when switching projects
  useLayoutEffect(() => {
    switchingModelRef.current = true
    editorRef.current = null
    consumedJumpSeqRef.current = -1
    setSelectedFile(defaultFile || files[0] || '')
    setStatusMsg('')
    setConflictMsg('')
    setEditorSel(null)
  }, [projectRoot])

  // Consume each jumpTarget strictly once by seq so dropdown switching is never locked
  useEffect(() => {
    if (!jumpTarget || !jumpTarget.file) return
    if (jumpTarget.seq === consumedJumpSeqRef.current) return
    consumedJumpSeqRef.current = jumpTarget.seq
    pendingLineRef.current = jumpTarget.line || 1
    if (jumpTarget.file !== selectedFileRef.current) {
      selectFileSafely(jumpTarget.file)
    } else if (editorRef.current) {
      editorRef.current.revealLineInCenter(jumpTarget.line || 1)
      editorRef.current.setPosition({ lineNumber: jumpTarget.line || 1, column: 1 })
    }
  }, [jumpTarget, selectFileSafely])

  useEffect(() => {
    if ((!selectedFile || !files.includes(selectedFile)) && files.length) {
      selectFileSafely(defaultFile && files.includes(defaultFile) ? defaultFile : files[0])
    }
  }, [files, defaultFile, selectedFile, selectFileSafely])

  const loadFileFromDisk = useCallback(
    async (file: string, forceOverwriteDraft = false) => {
      if (!file) return
      const seq = ++requestSeqRef.current
      const existing = draftsRef.current[file]
      if (existing && (existing.workspaceId !== workspaceId || existing.projectRoot !== projectRoot)) return
      const hasLoadedDirtyDraft = Boolean(
        existing && existing.loaded && existing.editVersion > 0 && existing.content !== existing.baseContent,
      )
      if (!forceOverwriteDraft && hasLoadedDirtyDraft) {
        // Preserve user's loaded unsaved draft when revisiting file or switching back from Translation
        setLoadingFile(false)
        if (pendingLineRef.current && editorRef.current) {
          const ln = pendingLineRef.current
          pendingLineRef.current = null
          window.setTimeout(() => {
            editorRef.current?.revealLineInCenter(ln)
            editorRef.current?.setPosition({ lineNumber: ln, column: 1 })
          }, 50)
        }
        return
      }

      setLoadingFile(true)
      setStatusMsg('')
      setConflictMsg('')
      try {
        const res = await api.readFile(file, projectRoot, workspaceId)
        if (res.workspace_id !== workspaceId || res.project_root !== projectRoot) return
        // Drop stale out-of-order async responses when user switched files rapidly
        if (seq !== requestSeqRef.current) return
        const prevBeforeUpdate = draftsRef.current[file]
        const shouldRemountForDiskContent =
          forceOverwriteDraft ||
          Boolean(
            prevBeforeUpdate &&
              prevBeforeUpdate.loaded &&
              prevBeforeUpdate.content === prevBeforeUpdate.baseContent &&
              prevBeforeUpdate.content !== res.content,
          )
        onDraftsChange((prev) => {
          const latest = prev[file]
          // Hard invariant: a late read response MUST NEVER overwrite an already-loaded dirty user draft
          if (
            !forceOverwriteDraft &&
            latest &&
            latest.loaded &&
            latest.editVersion > 0 &&
            latest.content !== latest.baseContent
          ) {
            return prev
          }
          return {
            ...prev,
            [file]: {
              workspaceId, projectRoot,
              readonly: res.readonly,
              content: res.content,
              baseContent: res.content,
              baseSha256: res.sha256,
              loaded: true,
              editVersion: 0,
            },
          }
        })
        if (shouldRemountForDiskContent) {
          setDiskLoadGen((g) => g + 1)
        }
        if (pendingLineRef.current && editorRef.current) {
          const ln = pendingLineRef.current
          pendingLineRef.current = null
          window.setTimeout(() => {
            editorRef.current?.revealLineInCenter(ln)
            editorRef.current?.setPosition({ lineNumber: ln, column: 1 })
          }, 50)
        }
      } catch (err) {
        if (seq === requestSeqRef.current) {
          setStatusMsg(`读取失败: ${err}`)
        }
      } finally {
        if (seq === requestSeqRef.current) {
          setLoadingFile(false)
        }
      }
    },
    [onDraftsChange, projectRoot, workspaceId],
  )

  useEffect(() => {
    if (!selectedFile) return
    setEditorSel(null)
    setConflictMsg('')
    loadFileFromDisk(selectedFile, false)
    return () => { requestSeqRef.current += 1 }
  }, [selectedFile, projectRoot, loadFileFromDisk])

  const currentEntry = selectedFile ? drafts[selectedFile] : undefined
  const isLoaded = Boolean(
    currentEntry?.loaded && currentEntry.workspaceId === workspaceId && currentEntry.projectRoot === projectRoot,
  )
  const editorReadOnly = Boolean(currentEntry?.readonly) || lockedReadOnly || loadingFile || !isLoaded
  const editorReadOnlyRef = useRef(editorReadOnly)
  editorReadOnlyRef.current = editorReadOnly
  const content = isLoaded ? currentEntry!.content : ''
  const dirty = Boolean(isLoaded && currentEntry && currentEntry.content !== currentEntry.baseContent)
  const expectedModelUri = selectedFile ? buildMonacoModelUri(projectRoot, selectedFile) : ''

  // Enable real input in the same commit that makes the editor writable.
  useLayoutEffect(() => {
    if (isLoaded && !loadingFile) {
      switchingModelRef.current = false
    } else {
      switchingModelRef.current = true
    }
  }, [selectedFile, projectRoot, isLoaded, loadingFile])

  const handleSave = useCallback(
    async (force = false) => {
      if (!selectedFile || editorReadOnly || !currentEntry || !currentEntry.loaded) return
      if (!force && !currentEntry.baseSha256) {
        setConflictMsg('文件基线哈希尚未就绪，已拒绝无基线保存；请重新加载文件。')
        return
      }
      // Freeze the exact snapshot being saved so any characters typed during compile are NEVER overwritten
      const savedFile = selectedFile
      const savedContent = currentEntry.content
      const expectedSha = force ? undefined : currentEntry.baseSha256
      setSaving(true)
      setStatusMsg('')
      setConflictMsg('')
      try {
        const res = await api.saveFile(
          savedFile, savedContent, true, expectedSha, force, false, currentEntry.projectRoot, currentEntry.workspaceId,
        )
        onDraftsChange((prev) => {
          const latest = prev[savedFile]
          if (!latest || latest.workspaceId !== currentEntry.workspaceId) return prev
          const nextContent = latest.content
          return {
            ...prev,
            [savedFile]: {
              ...latest,
              content: nextContent,
              baseContent: savedContent,
              baseSha256: res.sha256 || currentEntry.baseSha256,
              loaded: true,
              editVersion: nextContent === savedContent ? 0 : (latest?.editVersion ?? 1),
            },
          }
        })
        setStatusMsg('已保存并重编译')
        await onSaved()
      } catch (err) {
        const msg = String(err)
        if (
          msg.includes('409') ||
          msg.includes('哈希不匹配') ||
          msg.includes('保存冲突') ||
          msg.includes('已被外部') ||
          msg.includes('基线哈希') ||
          msg.includes('工程已切换')
        ) {
          setConflictMsg(
            msg.includes('工程已切换')
              ? '工程已切换，已阻止跨工程保存。请先复制并保留当前草稿，再重新打开原工程。'
              : msg.includes('删除或重命名')
                ? '该文件已在外部被删除或重命名，已阻止静默重建。'
                : '该文件已被外部或 Agent 更新，当前草稿基于旧版本，已阻止静默覆盖。',
          )
        } else {
          setStatusMsg(`保存失败: ${msg}`)
        }
      } finally {
        setSaving(false)
      }
    },
    [currentEntry, editorReadOnly, onDraftsChange, onSaved, projectRoot, selectedFile],
  )

  const handleSaveRef = useRef(handleSave)
  handleSaveRef.current = handleSave
  const canSaveRef = useRef(false)
  canSaveRef.current = !saving && dirty && !editorReadOnly

  // Capture Ctrl+S inside SourcePane: strictly ignored while loading or read-only
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 's') {
        e.preventDefault()
        if (canSaveRef.current) {
          handleSaveRef.current(false)
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  return (
    <div className="h-full flex flex-col bg-[var(--pw-bg-surface)]">
      <div className="h-11 shrink-0 bg-[var(--pw-bg-surface)] border-b border-[var(--pw-border)] px-3.5 flex items-center justify-between gap-2 text-sm">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-[var(--pw-text-primary)]">源码</span>
          <SelectMenu
            value={selectedFile}
            options={files.map((f) => {
              const fd = drafts[f]
              const isDirtyFile = Boolean(fd && fd.loaded && fd.content !== fd.baseContent)
              return { value: f, label: isDirtyFile ? `${f} ●` : f }
            })}
            onChange={(v) => selectFileSafely(v)}
            maxLabelWidth="max-w-[180px]"
          />
          {editorSel && selectedFile && isLoaded && (
            <button
              type="button"
              onClick={(e) => {
                onRequestMark({
                  source: 'source',
                  file: selectedFile,
                  start_line: editorSel.startLine,
                  end_line: editorSel.endLine,
                  selected_text: editorSel.selectedText.slice(0, 120),
                  raw_tex: editorSel.rawLinesText,
                  confidence: 'exact',
                  confidence_reason: '源码编辑器精确行选区',
                  anchorX: e.clientX,
                  anchorY: e.clientY + 14,
                })
              }}
              className="inline-flex items-center gap-1.5 h-8 px-2.5 rounded-full border border-[var(--pw-border-strong)] bg-[var(--pw-bg-subtle)] hover:bg-[var(--pw-bg-hover)] text-[12.5px] font-medium text-[var(--pw-text-primary)]"
              title="将当前选中的源码行加入批注队列"
            >
              <BookmarkPlus className="w-3.5 h-3.5" />
              <span>
                Mark L{editorSel.startLine}
                {editorSel.endLine !== editorSel.startLine ? `-${editorSel.endLine}` : ''}
              </span>
            </button>
          )}
          {dirty && <span className="text-xs text-amber-500">● 草稿未保存</span>}
          {(loadingFile || !isLoaded) && selectedFile && (
            <span className="inline-flex items-center gap-1 text-xs text-[var(--pw-text-muted)]">
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
              <span>正在加载文件...</span>
            </span>
          )}
          {lockedReadOnly && (
            <span className="text-xs text-[var(--pw-text-muted)]">待审阅 Diff 期间暂只读</span>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {currentEntry?.readonly && <span className="text-xs text-amber-600">非 UTF-8，只读预览可能有乱码。请先备份并转换编码。</span>}
          {statusMsg && <span className="text-xs text-[var(--pw-text-muted)]">{statusMsg}</span>}
          <button
            type="button"
            onClick={() => {
              if (!selectedFile) return
              if (dirty && !window.confirm('当前有未保存修改，确定放弃草稿并重新加载磁盘最新版本吗？')) return
              loadFileFromDisk(selectedFile, true)
            }}
            disabled={!selectedFile || loadingFile}
            className="inline-flex items-center gap-1 h-[34px] px-2.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] text-xs"
            title="从磁盘重新加载最新文件内容"
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => handleSave(false)}
            disabled={saving || !dirty || editorReadOnly}
            className="inline-flex items-center gap-1.5 h-[34px] px-3 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-40 font-medium text-[13px]"
          >
            {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            <span>保存并编译</span>
          </button>
        </div>
      </div>

      {conflictMsg && (
        <div className="shrink-0 px-3.5 py-2 bg-amber-500/10 border-b border-amber-500/30 flex items-center justify-between gap-2 text-xs text-amber-700 dark:text-amber-300">
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{conflictMsg}</span>
          </div>
          {!conflictMsg.includes('工程已切换') && <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={() => selectedFile && loadFileFromDisk(selectedFile, true)}
              className="px-2.5 py-1 rounded-md border border-amber-500/40 bg-[var(--pw-bg-surface)] hover:bg-amber-500/15 font-medium"
            >
              加载磁盘最新版本
            </button>
            <button
              type="button"
              disabled={saving || editorReadOnly}
              onClick={() => {
                if (window.confirm('确定忽略外部冲突并强制覆盖保存当前草稿吗？')) {
                  handleSave(true)
                }
              }}
              className="px-2.5 py-1 rounded-md border border-rose-500/40 bg-[var(--pw-bg-surface)] text-rose-600 dark:text-rose-300 hover:bg-rose-500/15 font-medium"
            >
              强制覆盖保存
            </button>
          </div>}
        </div>
      )}

      <div className="relative flex-1 min-h-0">
        {(loadingFile || !isLoaded) && selectedFile && (
          <div
            data-testid="source-loading-overlay"
            className="absolute inset-0 z-10 flex items-center justify-center bg-[var(--pw-bg-surface)]/80 backdrop-blur-[1px] text-sm text-[var(--pw-text-secondary)]"
          >
            <div className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] shadow-sm">
              <Loader2 className="w-4 h-4 animate-spin" />
              <span>正在加载 {selectedFile}，加载完成前编辑器暂为只读…</span>
            </div>
          </div>
        )}
        <Editor
          key={`${projectRoot}::${selectedFile}::${isLoaded ? 'ready' : 'loading'}::${diskLoadGen}`}
          path={expectedModelUri || undefined}
          defaultValue={content}
          language="latex"
          theme={theme === 'dark' ? 'vs-dark' : 'vs'}
          onChange={(v, ev) => {
            // Layer 1: ignore programmatic setValue() flushes emitted by Monaco during load/model switch
            if (ev?.isFlush) return
            // Layer 2: ignore any event while switching files or while read-only/unloaded
            const activeFile = selectedFileRef.current
            if (
              switchingModelRef.current ||
              !activeFile ||
              activeFile !== selectedFile ||
              editorReadOnly ||
              editorReadOnlyRef.current
            ) {
              return
            }
            // Layer 3: if real Monaco model is mounted, verify its URI matches current projectRoot + selectedFile
            const modelUri = editorRef.current?.getModel?.()?.uri
            if (modelUri && expectedModelUri) {
              const expectedStr = monacoRef.current?.Uri?.parse?.(expectedModelUri)?.toString?.() ?? expectedModelUri
              if (modelUri.toString() !== expectedStr) {
                return
              }
            }
            const nextVal = v ?? ''
            onDraftsChange((prev) => {
              const cur = prev[activeFile]
              // Layer 4: never mutate or fabricate an unloaded draft entry
              if (!cur || !cur.loaded || cur.workspaceId !== workspaceId) return prev
              if (cur.content === nextVal) return prev
              return {
                ...prev,
                [activeFile]: {
                  ...cur,
                  content: nextVal,
                  editVersion: cur.editVersion + 1,
                },
              }
            })
          }}
          onMount={(editor, monaco) => {
            editorRef.current = editor
            monacoRef.current = monaco
            if (pendingLineRef.current) {
              const ln = pendingLineRef.current
              pendingLineRef.current = null
              editor.revealLineInCenter(ln)
              editor.setPosition({ lineNumber: ln, column: 1 })
            }
            editor.onDidChangeCursorSelection(() => {
              const sel = editor.getSelection()
              const model = editor.getModel()
              if (!sel || !model || sel.isEmpty()) {
                setEditorSel(null)
                return
              }
              const txt = model.getValueInRange(sel).trim()
              if (!txt) {
                setEditorSel(null)
                return
              }
              const startLine = sel.startLineNumber
              const endLine = sel.endLineNumber
              const linesArr: string[] = []
              for (let l = startLine; l <= endLine; l++) {
                linesArr.push(model.getLineContent(l))
              }
              setEditorSel({
                startLine,
                endLine,
                selectedText: txt,
                rawLinesText: linesArr.join('\n'),
              })
            })
          }}
          options={{
            readOnly: editorReadOnly,
            wordWrap: 'on',
            minimap: { enabled: false },
            fontSize,
            automaticLayout: true,
          }}
        />
      </div>
    </div>
  )
}
