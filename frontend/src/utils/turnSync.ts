import type {
  ActiveTurnState,
  ChatMessageItem,
  QueuedAgentMessage,
  TurnDiffResponse,
} from '../types'

export type ReconciledTurnAction =
  | { kind: 'open_diff'; turnId: string; sourceLabel: string; running: boolean }
  | { kind: 'clear_stale_pending_diff'; running: boolean }
  | { kind: 'noop'; running: boolean }

/**
 * Check whether truncating `droppedMessages` (i.e. `messages.slice(cutIdx)`) discards the turn
 * currently held in `currentPendingDiff` (with status === 'pending_review').
 * Returns that `turn_id` when rollback via `api.rejectTurn` is required before resending, else null.
 */
export function findTruncatedPendingTurnId(
  droppedMessages: readonly ChatMessageItem[],
  currentPendingDiff: TurnDiffResponse | null,
): string | null {
  if (!currentPendingDiff || currentPendingDiff.status !== 'pending_review') {
    return null
  }
  const activeTid = currentPendingDiff.turn_id
  if (!activeTid) return null
  const hit = droppedMessages.some(
    (m) => m.turnId === activeTid || m.diffSummary?.turn_id === activeTid,
  )
  return hit ? activeTid : null
}

/**
 * Find the preceding user message index corresponding to an assistant message when clicking Retry.
 */
export function findRetryUserMessageIndex(
  messages: readonly ChatMessageItem[],
  assistantIdx: number,
): number {
  for (let i = assistantIdx - 1; i >= 0; i--) {
    if (messages[i].role === 'user' && !messages[i].steered) {
      return i
    }
  }
  for (let i = assistantIdx - 1; i >= 0; i--) {
    if (messages[i].role === 'user') {
      return i
    }
  }
  return -1
}

/**
 * Pure state-reconciliation helper invoked on boot, project switch, and every WebSocket reconnect.
 * Ensures:
 * 1) Any live pending_review turn on the backend is opened automatically;
 * 2) If another tab/window already resolved the pending_review turn (backend reports none),
 *    any stale local pendingDiff in 'pending_review' is immediately cleared so stale Accept buttons disappear.
 */
export function reconcileActiveTurnState(
  state: ActiveTurnState,
  currentPendingDiff: TurnDiffResponse | null,
): ReconciledTurnAction {
  const running = Boolean(state.has_running)
  if (state.has_pending_review && state.pending_turn) {
    const targetId = state.pending_turn.turn_id
    if (
      !currentPendingDiff ||
      currentPendingDiff.turn_id !== targetId ||
      currentPendingDiff.status !== 'pending_review'
    ) {
      const sourceLabel = state.pending_turn.source === 'external-mcp' ? '外部 MCP' : '内嵌 Agent'
      return { kind: 'open_diff', turnId: targetId, sourceLabel, running }
    }
    return { kind: 'noop', running }
  }

  if (currentPendingDiff && currentPendingDiff.status === 'pending_review') {
    return { kind: 'clear_stale_pending_diff', running }
  }
  return { kind: 'noop', running }
}

/**
 * Guard queued follow-up dispatch against workspace or session switches (P2-7).
 */
export function canDispatchQueuedMessage(
  item: QueuedAgentMessage,
  currentWorkspaceId: string,
  currentSessionId: string,
): boolean {
  if (!item.workspaceId || item.workspaceId !== currentWorkspaceId) {
    return false
  }
  if (!item.sessionId || currentSessionId !== item.sessionId) {
    return false
  }
  return true
}

// Read the live head when the timer fires. Edits and cancellations during
// the delay must take effect; only a server admission removes this item.
export function dispatchQueueHead(
  queue: readonly QueuedAgentMessage[], workspace: string, session: string,
  busy: boolean, send: (item: QueuedAgentMessage) => boolean,
): boolean {
  const item = queue[0]
  if (!item || busy || !canDispatchQueuedMessage(item, workspace, session)) return false
  return send(item)
}

export function acknowledgeQueueHead(queue: QueuedAgentMessage[], id: string) {
  return queue[0]?.id === id ? queue.slice(1) : queue
}

/**
 * Fail-closed native provider reset required BEFORE mutating frontend messages or re-sending
 * on Edit & Resend / Retry (P2-10).
 */
export async function resetBranchBeforeResend(params: {
  sessionId: string
  truncatedMessages: ChatMessageItem[]
  fallbackTitle: string
  provider: string
  model: string
  resetFn: (
    sessionId: string,
    payload: {
      messages: ChatMessageItem[]
      title: string
      provider: string
      model: string
    },
  ) => Promise<{ ok: boolean }>
}): Promise<{ ok: boolean; error?: string }> {
  if (!params.sessionId) {
    return { ok: true }
  }
  try {
    const res = await params.resetFn(params.sessionId, {
      messages: params.truncatedMessages,
      title:
        params.truncatedMessages.find((m) => m.role === 'user')?.text?.slice(0, 60) ||
        params.fallbackTitle.slice(0, 60),
      provider: params.provider,
      model: params.model,
    })
    if (!res || !res.ok) {
      return { ok: false, error: '重置原生会话失败，已中止重发以保持对话分支一致。' }
    }
    return { ok: true }
  } catch (err) {
    return { ok: false, error: `重置原生会话失败，已中止重发：${err}` }
  }
}
