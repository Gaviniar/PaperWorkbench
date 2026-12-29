import type { ActiveTurnState, TurnDiffResponse } from '../types'

export type ReconciledTurnAction =
  | { kind: 'open_diff'; turnId: string; sourceLabel: string; running: boolean }
  | { kind: 'clear_stale_pending_diff'; running: boolean }
  | { kind: 'noop'; running: boolean }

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
