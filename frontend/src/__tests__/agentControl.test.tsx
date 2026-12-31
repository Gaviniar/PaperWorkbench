import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { AgentPane } from '../components/AgentPane'
import { SettingsModal } from '../components/SettingsModal'
import { api } from '../services/api'
import {
  canDispatchQueuedMessage,
  dispatchQueueHead,
  acknowledgeQueueHead,
  findRetryUserMessageIndex,
  findTruncatedPendingTurnId,
  resetBranchBeforeResend,
} from '../utils/turnSync'
import type { ChatMessageItem, QueuedAgentMessage, TurnDiffResponse } from '../types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('AgentPane Live Steer & Queued Messages', () => {
  it('unlocks composer during running turns for Queue (Enter), Steer (Alt+Enter), and declined/steered badges', async () => {
    const onSendMock = vi.fn(() => true)
    const onEnqueueMock = vi.fn()
    const onSteerMock = vi.fn(async () => true)
    const onEditQueuedMock = vi.fn()
    const onRemoveQueuedMock = vi.fn()
    const onSteerQueuedMock = vi.fn(async () => {})

    render(
      <AgentPane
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
        running={true}
        messages={[
          {
            id: 'm1',
            role: 'user',
            text: '只改公式 2',
            steered: true,
          },
          {
            id: 'm2',
            role: 'assistant',
            text: '正在修改',
            tools: [{ name: 'edit_file', status: 'declined', detail: '拒绝越界路径 ../../secret.tex' }],
            status: 'streaming',
          },
        ]}
        queuedMessages={[
          {
            id: 'q1',
            workspaceId: 'ws_1',
            sessionId: 'sess_1',
            provider: 'codex',
            model: 'gpt-test',
            effort: 'medium',
            permissionMode: 'workspace-auto',
            prompt: '改完后顺便润色摘要',
            mode: 'edit',
            contextChip: null,
            markIds: [],
            markNos: [],
            createdAt: 1,
          },
        ]}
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
        onEnqueue={onEnqueueMock}
        onSteer={onSteerMock}
        onEditQueued={onEditQueuedMock}
        onRemoveQueued={onRemoveQueuedMock}
        onSteerQueued={onSteerQueuedMock}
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
      />,
    )

    expect(screen.getByText('实时引导 Steer')).toBeInTheDocument()
    expect(screen.getByText('已拦截')).toBeInTheDocument()
    expect(screen.getByText(/拒绝越界路径/)).toBeInTheDocument()
    expect(screen.getByTestId('agent-queued-messages')).toBeInTheDocument()
    expect(screen.getByText('改完后顺便润色摘要')).toBeInTheDocument()

    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement
    // Enter while running -> enqueues (NOT onSend)
    fireEvent.change(textarea, { target: { value: '下一轮压缩导言字数' } })
    fireEvent.keyDown(textarea, { key: 'Enter', shiftKey: false })
    expect(onEnqueueMock).toHaveBeenCalledWith('下一轮压缩导言字数', [])
    expect(onSendMock).not.toHaveBeenCalled()
    expect(textarea.value).toBe('')

    // Alt+Enter while running -> steers active turn
    fireEvent.change(textarea, { target: { value: '优先保留定理 1 原有符号' } })
    fireEvent.keyDown(textarea, { key: 'Enter', altKey: true, shiftKey: false })
    await waitFor(() => {
      expect(onSteerMock).toHaveBeenCalledWith('优先保留定理 1 原有符号', [])
    })
    expect(textarea.value).toBe('')

    // One-click steer on queued message
    fireEvent.click(screen.getByRole('button', { name: /立即引导/ }))
    await waitFor(() => {
      expect(onSteerQueuedMock).toHaveBeenCalledWith('q1')
    })
  })

  it('renders thinking timer, structured tool timeline with file jump, Edit & Resend, Retry, and Ctrl+V paste images', async () => {
    const onSendMock = vi.fn(() => true)
    const onEditAndResendMock = vi.fn(async () => {})
    const onRetryMock = vi.fn(async () => {})
    const onJumpMock = vi.fn()
    const onUploadMock = vi.fn(async (_dataUrl: string, filename: string) => ({
      id: 'att_0123456789abcdef.png',
      name: filename || 'paste.png',
      mime_type: 'image/png',
      size: 68,
      url: '/api/attachments/att_0123456789abcdef.png',
    }))

    render(
      <AgentPane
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
        messages={[
          {
            id: 'u1',
            role: 'user',
            text: '请润色引言第一段',
          },
          {
            id: 'a1',
            role: 'assistant',
            text: '处理失败，请重试。',
            thoughts: '先核对公式符号一致性再润色段落。',
            thoughtStartedAt: Date.now() - 3200,
            thoughtDurationMs: 3200,
            thoughtDone: true,
            tools: [
              {
                call_id: 'tc_1',
                name: 'read_file',
                kind: 'read',
                file: 'sections/intro.tex',
                status: 'done',
                duration_ms: 180,
              },
              {
                call_id: 'tc_2',
                name: 'edit_file',
                kind: 'permission',
                detail: 'blocked path escaping staging workspace',
                status: 'declined',
                duration_ms: 2400,
              },
            ],
            status: 'error',
          },
        ]}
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
        onEditAndResend={onEditAndResendMock}
        onRetryMessage={onRetryMock}
        onJumpToLocation={onJumpMock}
        onUploadAttachment={onUploadMock}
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
      />,
    )

    // 1. Thinking block shows finished timer (`已思考 3.2s`) and expands on click
    const thinkingBtn = screen.getByRole('button', { name: /已思考 3\.2s/ })
    expect(thinkingBtn).toBeInTheDocument()
    fireEvent.click(thinkingBtn)
    expect(screen.getByText(/先核对公式符号一致性/)).toBeInTheDocument()

    // 2. Structured ToolTimeline group with clickable file jump, duration, and amber declined badge
    expect(screen.getByTestId('tool-timeline-group')).toBeInTheDocument()
    expect(screen.getByText('180ms')).toBeInTheDocument()
    expect(screen.getByText('2.4s')).toBeInTheDocument()
    expect(screen.getByText('2.6s')).toBeInTheDocument()
    expect(screen.getByText('已拦截')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'sections/intro.tex' }))
    expect(onJumpMock).toHaveBeenCalledWith('sections/intro.tex', 1)

    // 3. Assistant Retry button triggers onRetryMessage('a1')
    fireEvent.click(screen.getByRole('button', { name: /重试本轮/ }))
    await waitFor(() => {
      expect(onRetryMock).toHaveBeenCalledWith('a1')
    })

    // 4. User Edit & Resend opens inline editor and submits truncated branch prompt
    fireEvent.click(screen.getByRole('button', { name: /编辑并重发/ }))
    const editBox = screen.getByTestId('edit-resend-textarea') as HTMLTextAreaElement
    fireEvent.change(editBox, { target: { value: '改为精简引言第一段并保留公式' } })
    fireEvent.click(screen.getByRole('button', { name: '确认重发' }))
    await waitFor(() => {
      expect(onEditAndResendMock).toHaveBeenCalledWith('u1', '改为精简引言第一段并保留公式')
    })

    // 5. Ctrl+V paste image uploads attachment, shows thumbnail strip, and sends attachment with prompt
    const composer = screen.getByRole('textbox') as HTMLTextAreaElement
    const fakePng = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], 'clip.png', {
      type: 'image/png',
    })
    fireEvent.paste(composer, {
      clipboardData: {
        items: [
          {
            kind: 'file',
            type: 'image/png',
            getAsFile: () => fakePng,
          },
        ],
      },
    })
    await waitFor(() => {
      expect(onUploadMock).toHaveBeenCalledTimes(1)
      expect(screen.getByTestId('composer-attachments-strip')).toBeInTheDocument()
    })

    fireEvent.change(composer, { target: { value: '请核对这张截图里的坐标轴' } })
    fireEvent.keyDown(composer, { key: 'Enter', shiftKey: false })
    expect(onSendMock).toHaveBeenCalledWith('请核对这张截图里的坐标轴', [], [
      {
        id: 'att_0123456789abcdef.png',
        name: 'clip.png',
        mime_type: 'image/png',
        size: 68,
        url: '/api/attachments/att_0123456789abcdef.png',
      },
    ])
  })

  it('displays live backend URL and packaged --mcp JSON config in SettingsModal', async () => {
    vi.spyOn(api, 'getRuntimeMcpConfig').mockResolvedValue({
      backend_url: 'http://127.0.0.1:49210',
      runtime_json_path: 'C:\\Users\\Test\\.paper-workbench\\runtime.json',
      packaged: true,
      command: 'C:\\App\\paper-workbench-backend.exe',
      args: ['--mcp'],
      cwd: '',
      mcp_config: {
        mcpServers: {
          'paper-workbench': {
            command: 'C:\\App\\paper-workbench-backend.exe',
            args: ['--mcp'],
          },
        },
      },
      mcp_config_json: JSON.stringify(
        {
          mcpServers: {
            'paper-workbench': {
              command: 'C:\\App\\paper-workbench-backend.exe',
              args: ['--mcp'],
            },
          },
        },
        null,
        2,
      ),
    })

    render(
      <SettingsModal
        open={true}
        initialTab="general"
        settings={{
          general: {
            ui_language: 'zh',
            agent_reply_language: 'zh',
            translation_target_language: 'zh',
            restore_last_project: true,
            auto_translate_on_accept: true,
          },
          appearance: {
            theme: 'light',
            translation_font: 'sans',
            translation_font_size: 17,
            translation_line_height: 1.85,
            diff_font_size: 13,
            pdf_dark_filter: false,
          },
          providers: {
            codex_bin: 'codex',
            agy_bin: 'agy',
            agy_app_data_dir: '',
            custom_api_base_url: 'https://api.deepseek.com',
            custom_api_key: '',
            custom_api_model: 'deepseek-chat',
          },
          translation: {
            provider: 'deepseek',
            base_url: 'https://api.deepseek.com',
            api_key: '',
            api_key_env: 'DEEPSEEK_API_KEY',
            model: 'deepseek-chat',
            concurrency: 3,
            timeout_seconds: 45,
            auto_cloud_translation: true,
            auto_viewport_lazy_translate: false,
          },
          latex: {
            latexmk_bin: 'latexmk',
            synctex_bin: 'synctex',
            sync_pdf_to_root: true,
          },
          commands: {
            global_rules: '',
            quick_mark_tags: [],
            slash_commands: [],
          },
          notifications: {
            trigger_mode: 'unfocused',
            notify_agent_done: true,
            notify_mcp_diff: true,
            notify_errors: true,
            sound_enabled: true,
            sound_volume: 0.45,
            sound_tone: 'chime',
          },
          shortcuts: {},
        }}
        providers={[]}
        quotas={{}}
        onCacheCleared={async () => {}}
        onClose={() => {}}
        onSaveSettings={async (p) => p as any}
        onRefreshProviders={async () => {}}
        onRefreshQuota={async () => {}}
        onToast={() => {}}
      />,
    )

    await waitFor(() => {
      expect(screen.getByTestId('settings-mcp-config-card')).toBeInTheDocument()
      expect(screen.getByText('http://127.0.0.1:49210')).toBeInTheDocument()
      expect(screen.getByText('打包版零依赖 (.exe --mcp)')).toBeInTheDocument()
      expect(screen.getByText(/paper-workbench-backend\.exe/)).toBeInTheDocument()
    })
  })

  it('detects truncated pending_review diff for rollback and preserves user markIds on Retry / Edit & Resend', () => {
    const messages: ChatMessageItem[] = [
      { id: 'u1', role: 'user', text: '第一轮提问', mode: 'ask' },
      { id: 'a1', role: 'assistant', text: '第一轮回答', turnId: 'turn_1', status: 'done' },
      {
        id: 'u2',
        role: 'user',
        text: '批量处理 2 条批注：#1 #2',
        rawPrompt: '',
        mode: 'edit',
        markIds: [11, 12],
      },
      {
        id: 'a2',
        role: 'assistant',
        text: '已完成两处批注修改',
        turnId: 'turn_2',
        diffSummary: {
          turn_id: 'turn_2',
          build_status: 'ok',
          build_summary: 'ok',
          file_count: 1,
          files: ['sections/intro.tex'],
        },
        status: 'done',
      },
    ]

    const activePending: TurnDiffResponse = {
      turn_id: 'turn_2',
      status: 'pending_review',
      build_status: 'ok',
      build_summary: 'ok',
      files: [],
    }

    // 1. Retrying a2 locates u2 (preserving markIds [11, 12] and rawPrompt '') and flags turn_2 for rejectTurn
    const retryUserIdx = findRetryUserMessageIndex(messages, 3)
    expect(retryUserIdx).toBe(2)
    expect(messages[retryUserIdx].markIds).toEqual([11, 12])
    expect(messages[retryUserIdx].rawPrompt).toBe('')
    expect(findTruncatedPendingTurnId(messages.slice(retryUserIdx), activePending)).toBe('turn_2')

    // 2. Editing u1 truncates [u1, a1, u2, a2], which ALSO contains turn_2 -> must roll back turn_2!
    expect(findTruncatedPendingTurnId(messages.slice(0), activePending)).toBe('turn_2')

    // 3. If pending diff belongs to an earlier/external turn NOT in dropped messages, or is already accepted -> null!
    expect(
      findTruncatedPendingTurnId(messages.slice(2), { ...activePending, turn_id: 'turn_ext_99' }),
    ).toBeNull()
    expect(
      findTruncatedPendingTurnId(messages.slice(2), { ...activePending, status: 'accepted' }),
    ).toBeNull()
  })

  it('renders interactive permission approval card, switches permission mode, and deduplicates tool timeline rows', async () => {
    const onReplyPermissionMock = vi.fn(async () => {})
    const onChangePermModeMock = vi.fn()

    render(
      <AgentPane
        providers={[
          {
            id: 'agy',
            name: 'Antigravity',
            protocol: 'acp-jsonrpc-2.0',
            available: true,
            authenticated: true,
            status_message: 'ok',
            models: [
              {
                id: 'Gemini 4 Neon',
                label: 'Gemini 4 Neon',
                supported_efforts: [{ effort: 'high', label: 'High' }],
                context_window: 1000000,
              },
            ],
            default_model: 'Gemini 4 Neon',
            supports_login: true,
            supports_quota: true,
          },
        ]}
        selectedProvider="agy"
        selectedModel="Gemini 4 Neon"
        effort="high"
        mode="edit"
        permissionMode="workspace-auto"
        pendingPermissions={[
          {
            request_id: 'perm_abc123',
            turn_id: 'turn_99',
            provider: 'agy',
            tool_name: 'run_command',
            kind: 'execute',
            detail: 'python scripts/check_tables.py',
            file: 'scripts/check_tables.py',
            reason: 'blocked shell/command/network permission',
            options: ['allow_once', 'allow_session', 'reject'],
          },
        ]}
        running={true}
        messages={[
          {
            id: 'a_dedup',
            role: 'assistant',
            text: '正在读取主文档',
            tools: [
              {
                call_id: 'tc_dup_1',
                name: 'File',
                kind: 'read',
                file: 'main.tex',
                detail: 'File /C:/Users/demo/paper/main.tex',
              },
              {
                call_id: 'tc_dup_1',
                name: 'File',
                kind: 'read',
                file: 'main.tex',
                detail: 'File main.tex',
                status: 'completed',
                duration_ms: 42,
              },
            ],
            status: 'streaming',
          },
        ]}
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
        onChangePermissionMode={onChangePermModeMock}
        onReplyPermission={onReplyPermissionMock}
        onClearContext={() => {}}
        onNewSession={() => {}}
        onSend={() => true}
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
      />,
    )

    // 1. ToolTimeline deduplicates duplicate call_id rows and suppresses redundant path detail
    const timelineItems = screen.getAllByTestId('tool-timeline-item')
    expect(timelineItems).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'main.tex' })).toBeInTheDocument()
    expect(screen.queryByText('File main.tex')).not.toBeInTheDocument()
    expect(screen.queryByText('/C:/Users/demo/paper/main.tex')).not.toBeInTheDocument()

    // 2. Permission approval card renders detail/reason and wires all 3 approval buttons
    expect(screen.getByTestId('permission-approval-card')).toBeInTheDocument()
    expect(screen.getByText('命令执行审批')).toBeInTheDocument()
    expect(screen.getByText('python scripts/check_tables.py')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '允许一次' }))
    await waitFor(() => {
      expect(onReplyPermissionMock).toHaveBeenCalledWith('perm_abc123', 'allow_once', 'turn_99')
    })

    fireEvent.click(screen.getByRole('button', { name: '本会话允许' }))
    await waitFor(() => {
      expect(onReplyPermissionMock).toHaveBeenCalledWith('perm_abc123', 'allow_session', 'turn_99')
    })

    fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
    await waitFor(() => {
      expect(onReplyPermissionMock).toHaveBeenCalledWith('perm_abc123', 'reject', 'turn_99')
    })

    // 3. Permission mode selector opens (Radix DropdownMenu) and switches to strict-auto
    const permModeBtn = screen.getByTitle('切换权限审批策略（智能审批 / 严格沙盒）')
    expect(permModeBtn).toHaveTextContent('智能审批')
    fireEvent.pointerDown(permModeBtn, { button: 0, ctrlKey: false })
    await waitFor(() => {
      expect(screen.getByText('严格沙盒')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByText('严格沙盒'))
    expect(onChangePermModeMock).toHaveBeenCalledWith('strict-auto')
  })

  it('P1-4: renders full untruncated long command, cwd, target_paths, redacted badge, expand/copy, and strict protocol options', async () => {
    const onReplyPermissionMock = vi.fn(async () => {})
    const writeTextMock = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: writeTextMock },
    })

    const tailMarker = '--final-target=sections/appendix_proofs.tex'
    const longCmd =
      'python scripts/audit.py --token [REDACTED] ' +
      Array.from({ length: 40 }, (_, i) => `--arg-${i}=val_${i}`).join(' ') +
      ' ' +
      tailMarker

    render(
      <AgentPane
        providers={[
          {
            id: 'agy',
            name: 'Antigravity',
            protocol: 'acp-jsonrpc-2.0',
            available: true,
            authenticated: true,
            status_message: 'ok',
            models: [
              {
                id: 'Gemini 4 Neon',
                label: 'Gemini 4 Neon',
                supported_efforts: [{ effort: 'high', label: 'High' }],
                context_window: 1000000,
              },
            ],
            default_model: 'Gemini 4 Neon',
            supports_login: true,
            supports_quota: false,
          },
        ]}
        selectedProvider="agy"
        selectedModel="Gemini 4 Neon"
        effort="high"
        mode="edit"
        permissionMode="workspace-auto"
        pendingPermissions={[
          {
            request_id: 'perm_long_1',
            turn_id: 'turn_long',
            provider: 'agy',
            tool_name: 'run_command',
            kind: 'execute',
            cwd: '/tmp/paper/.paper-workbench/staging/turn_long',
            command: longCmd,
            target_paths: ['sections/intro.tex', 'sections/appendix_proofs.tex'],
            detail: longCmd,
            reason: 'command requires confirmation',
            sensitive_redacted: true,
            options: ['reject'],
          },
        ]}
        running={true}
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
        onReplyPermission={onReplyPermissionMock}
        onClearContext={() => {}}
        onNewSession={() => {}}
        onSend={() => true}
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
      />,
    )

    // Full untruncated detail, cwd, all target paths, and redaction badge rendered
    expect(screen.getByTestId('permission-redacted-badge')).toHaveTextContent('敏感信息已脱敏')
    expect(screen.getByTestId('permission-cwd')).toHaveTextContent('/tmp/paper/.paper-workbench/staging/turn_long')
    expect(screen.getByTestId('permission-target-paths')).toHaveTextContent('sections/intro.tex')
    expect(screen.getByTestId('permission-target-paths')).toHaveTextContent('sections/appendix_proofs.tex')
    expect(screen.getByTestId('permission-full-detail')).toHaveTextContent(tailMarker)

    // Expand / collapse toggle works on long command
    const expandBtn = screen.getByTestId('permission-expand-toggle')
    expect(expandBtn).toHaveTextContent('展开全部')
    fireEvent.click(expandBtn)
    expect(expandBtn).toHaveTextContent('收起')

    // Copy button copies full redacted command
    fireEvent.click(screen.getByTestId('permission-copy-btn'))
    await waitFor(() => {
      expect(writeTextMock).toHaveBeenCalledWith(longCmd)
    })

    // Strictly protocol-driven buttons: options=['reject'] MUST NOT render allow buttons!
    expect(screen.queryByRole('button', { name: '允许一次' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '本会话允许' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
    await waitFor(() => {
      expect(onReplyPermissionMock).toHaveBeenCalledWith('perm_long_1', 'reject', 'turn_long')
    })
  })

  it('P2-7 & P2-10: guards queued dispatch across workspace/session switches and fails closed when resetSessionProvider errors', async () => {
    const frozenItem: QueuedAgentMessage = {
      id: 'q_frozen',
      workspaceId: 'ws_paperA',
      sessionId: 'sess_1',
      provider: 'codex',
      model: 'gpt-5',
      effort: 'high',
      permissionMode: 'strict-auto',
      prompt: 'Polish theorem 1',
      mode: 'edit',
      contextChip: null,
      markIds: [],
      markNos: [],
      createdAt: 100,
    }

    // Same workspace + same session -> allowed
    expect(canDispatchQueuedMessage(frozenItem, 'ws_paperA', 'sess_1')).toBe(true)
    // Workspace switched -> blocked!
    expect(canDispatchQueuedMessage(frozenItem, 'ws_paperB', 'sess_1')).toBe(false)
    // Session switched or reset -> blocked!
    expect(canDispatchQueuedMessage(frozenItem, 'ws_paperA', 'sess_2')).toBe(false)
    expect(canDispatchQueuedMessage(frozenItem, 'ws_paperA', '')).toBe(false)

    const queue = [frozenItem, { ...frozenItem, id: 'second' }]
    const send = vi.fn(() => false)
    const dispatch = (busy = false, ws = 'ws_paperA', sid = 'sess_1') =>
      dispatchQueueHead(queue, ws, sid, busy, send)
    expect(dispatch(true)).toBe(false)
    expect(dispatch(false, 'ws_other')).toBe(false)
    expect(dispatch(false, 'ws_paperA', 'other')).toBe(false)
    expect(send).not.toHaveBeenCalled()
    expect(dispatch()).toBe(false)
    expect(queue[0]).toBe(frozenItem)
    send.mockReturnValue(true)
    expect(dispatch()).toBe(true)
    expect(send).toHaveBeenLastCalledWith(frozenItem)
    expect(queue).toHaveLength(2)
    const rest = acknowledgeQueueHead(queue, frozenItem.id)
    expect(rest.map((item) => item.id)).toEqual(['second'])
    expect(acknowledgeQueueHead(rest, frozenItem.id)).toBe(rest)

    // P2-10: resetBranchBeforeResend fails closed on rejection or ok=false so caller preserves history & never sends
    const failingReset = vi.fn(async () => {
      throw new Error('HTTP 500 backend reset failed')
    })
    const resErr = await resetBranchBeforeResend({
      sessionId: 'sess_1',
      truncatedMessages: [{ id: 'u1', role: 'user', text: 'first' }],
      fallbackTitle: 'edited',
      provider: 'codex',
      model: 'gpt-5',
      resetFn: failingReset,
    })
    expect(resErr.ok).toBe(false)
    expect(resErr.error).toContain('重置原生会话失败')

    const falseReset = vi.fn(async () => ({ ok: false }))
    const resFalse = await resetBranchBeforeResend({
      sessionId: 'sess_1',
      truncatedMessages: [],
      fallbackTitle: 'edited',
      provider: 'codex',
      model: 'gpt-5',
      resetFn: falseReset,
    })
    expect(resFalse.ok).toBe(false)

    const okReset = vi.fn(async () => ({ ok: true }))
    const resOk = await resetBranchBeforeResend({
      sessionId: 'sess_1',
      truncatedMessages: [{ id: 'u1', role: 'user', text: 'first' }],
      fallbackTitle: 'edited',
      provider: 'codex',
      model: 'gpt-5',
      resetFn: okReset,
    })
    expect(resOk.ok).toBe(true)
    expect(okReset).toHaveBeenCalledWith('sess_1', {
      messages: [{ id: 'u1', role: 'user', text: 'first' }],
      title: 'first',
      provider: 'codex',
      model: 'gpt-5',
    })
  })

  it('uses real-time context_used_tokens instead of cumulative turn input_tokens for context window occupancy', () => {
    render(
      <AgentPane
        providers={[
          {
            id: 'agy',
            name: 'Antigravity',
            protocol: 'acp-jsonrpc-2.0',
            available: true,
            authenticated: true,
            status_message: 'ready',
            models: [
              {
                id: 'gemini-4-carbon-high',
                label: 'Gemini Carbon (High)',
                description: '',
                is_default: true,
                default_effort: '',
                supported_efforts: [],
                context_window: 1000000,
              },
            ],
            default_model: 'gemini-4-carbon-high',
            supports_login: true,
            supports_quota: true,
          },
        ]}
        selectedProvider="agy"
        selectedModel="gemini-4-carbon-high"
        effort=""
        mode="edit"
        running={false}
        messages={[{ id: 'u1', role: 'user', text: 'Summarize 11 papers' }]}
        contextChip={null}
        marks={[]}
        activeMarkId={null}
        providerUsage={{
          provider_id: 'agy',
          input_tokens: 2600000,
          output_tokens: 9000,
          context_used_tokens: 160000,
          context_window: 1000000,
        }}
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
        onSend={() => true}
        onInterrupt={() => {}}
        onOpenDiff={() => {}}
        onToggleMark={async () => {}}
        onToggleAllMarks={async () => {}}
        onEditMarkInstruction={async () => {}}
        onDeleteMark={async () => {}}
        onJumpToMark={() => {}}
        onRefreshQuota={async () => {}}
        onOpenProviderSettings={() => {}}
        onSummarySaved={() => {}}
      />,
    )

    // Bottom context ring must display real-time occupancy (160k / 1.0M = 16%), NOT cumulative 2.6M / 1.0M (100%)
    const ctxBtn = screen.getByText(/160k \/ 1\.0M \(16%\)/)
    expect(ctxBtn).toBeInTheDocument()
    expect(screen.queryByText(/2\.6M \/ 1\.0M/)).not.toBeInTheDocument()

    // Opening the popover separates real-time context occupancy from cumulative per-turn input
    fireEvent.click(ctxBtn)
    expect(screen.getByText('Provider 实时上下文占用')).toBeInTheDocument()
    expect(screen.getByText('160k')).toBeInTheDocument()
    expect(screen.getByText('上轮累计输入（含多步工具调用）')).toBeInTheDocument()
    expect(screen.getByText('2.6M')).toBeInTheDocument()
  })
})
