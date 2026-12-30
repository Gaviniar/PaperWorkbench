import type { ActiveTurnState, ChatMessageItem, TurnDiffResponse } from '../types'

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
