import type { ChatSessionMeta, ProviderInfo } from '../types'
import { readingKey, readState, saveState } from './readingState'

export interface AgentChoice { provider: string; model: string; effort: string }

export function resolveChoice(providers: ProviderInfo[], wanted?: Partial<AgentChoice>): AgentChoice {
  const provider = wanted?.provider
    ? providers.find(p => p.id === wanted.provider)
    : providers.find(p => p.authenticated) || providers.find(p => p.available) || providers[0]
  if (!provider) return {
    provider: wanted?.provider || 'codex', model: wanted?.model || '', effort: wanted?.effort || 'medium',
  }
  const exact = provider.models.find(m => m.id === wanted?.model)
  const item = exact || provider.models.find(m => m.id === provider.default_model) || provider.models[0]
  const options = item?.supported_efforts || []
  const effort = exact && wanted?.effort && (!options.length || options.some(o => o.effort === wanted.effort))
    ? wanted.effort : item?.default_effort || options[0]?.effort || 'medium'
  return { provider: provider.id, model: item?.id || provider.default_model || '', effort }
}

export function rememberChoice(root: string, sid: string, choice: AgentChoice) {
  if (!root || !choice.provider) return
  saveState(readingKey('model', root), choice)
  if (sid) saveState(readingKey('model', root, sid), choice)
}

export function restoredChoice(root: string, chat?: ChatSessionMeta): AgentChoice | undefined {
  const saved = readState(readingKey('model', root, chat?.session_id))
  if (typeof saved.provider === 'string' && saved.provider && typeof saved.model === 'string') {
    return { provider: saved.provider, model: saved.model, effort: typeof saved.effort === 'string' ? saved.effort : '' }
  }
  if (chat?.provider) return { provider: chat.provider, model: chat.model, effort: '' }
}
