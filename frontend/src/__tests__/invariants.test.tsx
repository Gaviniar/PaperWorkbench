import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { SourcePane, type SourceDraftEntry } from '../components/SourcePane'
import { chatDraftKey, discardChatDraft } from '../utils/chatDraft'
import { AgentPane } from '../components/AgentPane'
import { UpdateModal } from '../components/UpdateModal'
import { api } from '../services/api'
import { reconcileActiveTurnState } from '../utils/turnSync'
import type { TurnDiffResponse } from '../types'

// Lightweight deterministic Monaco mock backed by a real textarea respecting readOnly & onChange(val, ev)
let lastMockOnChange: ((v: string, ev?: { isFlush?: boolean }) => void) | null = null
vi.mock('@monaco-editor/react', () => ({
  default: ({ value, defaultValue, onChange, options }: any) => {
    lastMockOnChange = onChange ?? null
    return (
      <textarea
        data-testid="mock-monaco-editor"
        defaultValue={value ?? defaultValue ?? ''}
        readOnly={Boolean(options?.readOnly)}
        onChange={(e) => {
          if (!options?.readOnly) {
            onChange?.(e.target.value, { isFlush: false })
          }
        }}
      />
    )
  },
}))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function SourcePaneHarness({
  initialDrafts = {},
  files = ['main.tex', 'other.tex'],
  jumpTarget = null,
}: {
  initialDrafts?: Record<string, SourceDraftEntry>
  files?: string[]
  jumpTarget?: { file: string; line: number; seq: number } | null
}) {
  const [drafts, setDrafts] = useState<Record<string, SourceDraftEntry>>(initialDrafts)
  return (
    <SourcePane
      workspaceId="test-session"
      projectRoot="/tmp/paper"
      files={files}
      defaultFile={files[0]}
      jumpTarget={jumpTarget}
      theme="light"
      lockedReadOnly={false}
      drafts={drafts}
      onDraftsChange={setDrafts}
      onSaved={async () => {}}
      onRequestMark={() => {}}
    />
  )
}

describe('Frontend State & Safety Invariants', () => {
  it('1. locks SourcePane readOnly and disables Save/Ctrl+S while loading, then unlocks with baseline sha256', async () => {
    let resolveRead!: (v: Awaited<ReturnType<typeof api.readFile>>) => void
    const readSpy = vi.spyOn(api, 'readFile').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRead = resolve
        }),
    )
    const saveSpy = vi.spyOn(api, 'saveFile').mockResolvedValue({
      ok: true,
      file: 'main.tex',
      sha256: 'sha_new',
      doc_revision: 2,
    })

    render(<SourcePaneHarness />)

    // While loading: overlay visible, Monaco strictly readOnly, Save disabled, Ctrl+S ignored
    expect(screen.getByTestId('source-loading-overlay')).toBeInTheDocument()
    const editor = screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement
    expect(editor.readOnly).toBe(true)
    const saveBtn = screen.getByRole('button', { name: /保存并编译/ }) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(true)

    fireEvent.keyDown(window, { key: 's', ctrlKey: true })
    expect(saveSpy).not.toHaveBeenCalled()
    expect(readSpy).toHaveBeenCalledWith('main.tex', '/tmp/paper', 'test-session')

    // Resolve initial load -> unlocks editor and enables saving with valid baseline sha256
    await act(async () => resolveRead({
      workspace_id: "test-session", project_root: "/tmp/paper",
      file: 'main.tex',
      content: '\\section{Intro}\nOriginal text',
      sha256: 'sha_orig_123',
      doc_revision: 1,
    }))

    await waitFor(() => {
      expect(screen.queryByTestId('source-loading-overlay')).not.toBeInTheDocument()
      expect((screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement).readOnly).toBe(false)
    })

    // A programmatic Monaco flush event (ev.isFlush === true) MUST be ignored and MUST NOT wipe content!
    lastMockOnChange?.('', { isFlush: true })
    expect((screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement).value).toBe(
      '\\section{Intro}\nOriginal text',
    )
    expect(saveBtn.disabled).toBe(true)

    fireEvent.change(screen.getByTestId('mock-monaco-editor'), {
      target: { value: '\\section{Intro}\nEdited safely' },
    })
    await waitFor(() => expect(saveBtn.disabled).toBe(false))
    fireEvent.click(saveBtn)

    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith(
        'main.tex',
        '\\section{Intro}\nEdited safely',
        true,
        'sha_orig_123',
        false,
        false,
        '/tmp/paper',
        'test-session',
      )
    })
  })

  it('2. prevents a delayed readFile response from overwriting an already-loaded dirty draft', async () => {
    const readSpy = vi.spyOn(api, 'readFile').mockResolvedValue({
      workspace_id: 'test-session', project_root: '/tmp/paper',
      file: 'main.tex',
      content: 'Stale disk content from delayed read',
      sha256: 'sha_disk',
      doc_revision: 1,
    })

    render(
      <SourcePaneHarness
        initialDrafts={{
          'main.tex': {
            workspaceId: 'test-session', projectRoot: '/tmp/paper',
            content: 'User actively edited draft content',
            baseContent: 'Original loaded content',
            baseSha256: 'sha_base',
            loaded: true,
            editVersion: 3,
          },
        }}
      />,
    )

    await waitFor(() => {
      const editor = screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement
      expect(editor.value).toBe('User actively edited draft content')
      expect(editor.readOnly).toBe(false)
    })
    // Should preserve existing loaded dirty draft without clobbering it from disk
    expect(readSpy).not.toHaveBeenCalled()
  })

  it('3. keeps AgentPane textarea content intact when onSend returns false (WS disconnected)', () => {
    const onSendMock = vi.fn(() => false)
    const renderChat = (root: string, sid: string) => (
      <AgentPane
        draftKey={chatDraftKey(root, sid)}
        providers={[
          {
            id: 'codex',
            name: 'Codex',
            protocol: 'codex-app-server',
            available: true,
            authenticated: true,
            status_message: 'ok',
            models: [
              {
                id: 'gpt-test',
                label: 'GPT Test',
                supported_efforts: [{ effort: 'medium', label: 'Medium' }],
                context_window: 128000,
              },
            ],
            default_model: 'gpt-test',
            supports_login: true,
            supports_quota: false,
          },
        ]}
        selectedProvider="codex"
        selectedModel="gpt-test"
        effort="medium"
        mode="edit"
        running={false}
        messages={[]}
        contextChip={null}
        marks={[]}
        activeMarkId={null}
        slashCommands={[]}
        globalRules=""
        paperSummary=""
        lang="zh"
        onChangeProvider={() => {}}
        onChangeModel={() => {}}
        onChangeEffort={() => {}}
        onChangeMode={() => {}}
        onClearContext={() => {}}
        onNewSession={() => {}}
        onSend={onSendMock}
        onInterrupt={() => {}}
        onOpenDiff={() => {}}
        onRefreshQuota={async () => {}}
        onOpenProviderSettings={() => {}}
        onSummarySaved={() => {}}
        onToggleMark={async () => {}}
        onToggleAllMarks={async () => {}}
        onEditMarkInstruction={async () => {}}
        onDeleteMark={async () => {}}
        onJumpToMark={() => {}}
      />
    )
    const { rerender } = render(renderChat('paper A', 'thread'))

    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement
    fireEvent.change(textarea, { target: { value: '请把第二段公式推导补充完整' } })
    expect(textarea.value).toBe('请把第二段公式推导补充完整')

    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })
    expect(onSendMock).not.toHaveBeenCalled()

    // Press Enter to submit -> onSend returns false -> input MUST NOT be cleared!
    fireEvent.keyDown(textarea, { key: 'Enter', shiftKey: false })
    expect(onSendMock).toHaveBeenCalledWith('请把第二段公式推导补充完整', [])
    expect(textarea.value).toBe('请把第二段公式推导补充完整')
    rerender(renderChat('paper B', 'thread'))
    expect(screen.getByRole('textbox')).toHaveValue('')
    rerender(renderChat('paper A', 'thread'))
    expect(screen.getByRole('textbox')).toHaveValue('请把第二段公式推导补充完整')

    onSendMock.mockReturnValue(true)
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' })
    rerender(renderChat('paper A', 'other'))
    rerender(renderChat('paper A', 'thread'))
    expect(screen.getByRole('textbox')).toHaveValue('')

    // A delete while the debounce timer is pending must win over cleanup.
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'deleted' } })
    expect(discardChatDraft(chatDraftKey('paper A', 'thread'))).toBe(true)
    rerender(renderChat('paper A', 'other'))
    expect(localStorage.getItem(chatDraftKey('paper A', 'thread'))).toBeNull()
  })

  it('4. clears stale local pendingDiff on reconnect when another tab/window already resolved the turn', () => {
    const stalePendingDiff: TurnDiffResponse = {
      turn_id: 'turn_old_123',
      status: 'pending_review',
      build_status: 'ok',
      build_summary: 'ok',
      files: [],
    }

    // Backend reports NO pending_review after another window accepted/rejected -> MUST clear stale pendingDiff!
    const clearAction = reconcileActiveTurnState(
      {
        has_pending_review: false,
        pending_turn: null,
        has_running: false,
        running_turn_id: '',
      },
      stalePendingDiff,
    )
    expect(clearAction).toEqual({ kind: 'clear_stale_pending_diff', running: false })

    // If local diff is already a read-only historical snapshot (accepted), DO NOT clear it!
    const historyAction = reconcileActiveTurnState(
      {
        has_pending_review: false,
        pending_turn: null,
        has_running: false,
        running_turn_id: '',
      },
      { ...stalePendingDiff, status: 'accepted' },
    )
    expect(historyAction).toEqual({ kind: 'noop', running: false })

    // If backend has a newer pending_review turn, MUST open it!
    const openAction = reconcileActiveTurnState(
      {
        has_pending_review: true,
        pending_turn: {
          turn_id: 'turn_new_456',
          status: 'pending_review',
          provider: 'external-mcp',
          model: 'mcp',
          source: 'external-mcp',
          build_status: 'ok',
          build_summary: 'ok',
          user_prompt: 'MCP revision',
          files: ['main.tex'],
          created_at: '',
        },
        has_running: false,
        running_turn_id: '',
      },
      stalePendingDiff,
    )
    expect(openAction).toEqual({
      kind: 'open_diff',
      turnId: 'turn_new_456',
      sourceLabel: '外部 MCP',
      running: false,
    })
  })

  it('5. consumes jumpTarget only once per seq so user can freely switch back via dropdown', async () => {
    vi.spyOn(api, 'readFile').mockImplementation(async (file) => ({
      workspace_id: 'test-session', project_root: '/tmp/paper',
      file,
      content: `% content of ${file}`,
      sha256: `sha_${file}`,
      doc_revision: 1,
    }))

    render(
      <SourcePaneHarness
        files={['main.tex', 'other.tex']}
        jumpTarget={{ file: 'other.tex', line: 5, seq: 42 }}
      />,
    )

    // Initially jumps to other.tex
    await waitFor(() => {
      expect((screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement).value).toBe(
        '% content of other.tex',
      )
    })

    // User opens Radix SelectMenu dropdown via ArrowDown and clicks main.tex -> MUST stay on main.tex and NOT snap back!
    const trigger = screen.getByRole('button', { name: 'other.tex' })
    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    const mainItem = await screen.findByRole('menuitem', { name: 'main.tex' })
    fireEvent.click(mainItem)

    await waitFor(() => {
      expect((screen.getByTestId('mock-monaco-editor') as HTMLTextAreaElement).value).toBe(
        '% content of main.tex',
      )
    })
    expect(screen.getByRole('button', { name: 'main.tex' })).toBeInTheDocument()
  })

  it('6. renders UpdateModal release details and invokes apply/skip callbacks cleanly', () => {
    const onApply = vi.fn(async () => {})
    const onSkip = vi.fn(async () => {})
    const onClose = vi.fn()

    render(
      <UpdateModal
        confirmDrafts={() => true}
        open={true}
        info={{
          ok: true,
          current_version: '0.0.1',
          latest_version: '0.0.2',
          tag_name: 'v0.0.2',
          release_name: 'Paper Workbench v0.0.2',
          release_notes: '新增自动更新与多项稳定性修复',
          published_at: '2026-12-30T00:00:00Z',
          html_url: 'https://github.com/Gaviniar/PaperWorkbench/releases/tag/v0.0.2',
          has_update: true,
          github_repo: 'Gaviniar/PaperWorkbench',
          update_mode: 'git',
          can_auto_apply: true,
          assets: [],
        }}
        applying={false}
        applyResult={null}
        onClose={onClose}
        onApplyUpdate={onApply}
        onSkipVersion={onSkip}
      />,
    )

    expect(screen.getByText(/v0\.0\.1 → v0\.0\.2/)).toBeInTheDocument()
    expect(screen.getByText(/新增自动更新与多项稳定性修复/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /立即更新/ }))
    expect(onApply).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: '跳过此版本' }))
    expect(onSkip).toHaveBeenCalledWith('0.0.2')
  })
  it('rejects an installer when the digest or version changed', () => {
    const asset = { name: 'PaperWorkbench-Setup-0.0.2.exe', size: 1, download_url: '', digest: 'sha256:' + 'a'.repeat(64) }
    const info = { ok: true, current_version: '0.0.1', latest_version: '0.0.2', tag_name: 'v0.0.2',
      release_name: 'test', release_notes: '', published_at: '', html_url: '', has_update: true,
      github_repo: 'Gaviniar/PaperWorkbench', update_mode: 'installer' as const, can_auto_apply: false,
      assets: [asset], recommended_asset: asset }
    const result = { ...info, verified: true, installer_path: asset.name, file_name: asset.name, sha256: 'a'.repeat(64) }
    const props = { open: true, info, applying: false, applyResult: null, onClose: vi.fn(),
      confirmDrafts: () => false, onApplyUpdate: vi.fn(), onSkipVersion: vi.fn(), installerResult: result }
    const view = render(<UpdateModal {...props} />)
    expect(screen.getByText(/安装包下载完成且/)).toBeInTheDocument()
    view.rerender(<UpdateModal {...props} info={{ ...info, recommended_asset: { ...asset, digest: 'sha256:changed' } }} />)
    expect(screen.queryByText(/安装包下载完成且/)).not.toBeInTheDocument()
    view.rerender(<UpdateModal {...props} info={{ ...info, tag_name: 'v0.0.3', latest_version: '0.0.3' }} />)
    expect(screen.queryByText(/安装包下载完成且/)).not.toBeInTheDocument()
  })

})
