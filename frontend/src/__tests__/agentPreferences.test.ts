import { expect, it, vi } from 'vitest'
import type { ChatSessionMeta, NotificationsSettings, ProviderInfo } from '../types'
import { rememberChoice, resolveChoice, restoredChoice } from '../utils/agentChoice'
import { dispatchTaskNotification } from '../utils/notifications'

it('restores the right conversation regardless of provider order, falling back to old chat metadata', () => {
  const providers = ['codex', 'agy'].map(id => ({
    id, available: true, authenticated: true, default_model: id + '1',
    models: [1, 2].map(n => ({ id: id + n, supported_efforts: [{ effort: 'high' }, { effort: 'low' }], default_effort: 'low' })),
  })) as ProviderInfo[]
  const chat = { session_id: 'sid', provider: 'agy', model: 'agy2' } as ChatSessionMeta
  expect(resolveChoice(providers, restoredChoice('legacy', chat)).provider).toBe('agy')
  const choice = { provider: 'agy', model: 'agy2', effort: 'high' }
  rememberChoice('A', 'sid', choice)
  rememberChoice('A', 'other', { provider: 'codex', model: 'codex2', effort: 'low' })
  expect(resolveChoice(providers, restoredChoice('A', chat))).toEqual(choice)
  expect(restoredChoice('A')?.provider).toBe('codex')
  expect(restoredChoice('B')).toBeUndefined()
  expect(resolveChoice(providers, { ...choice, model: 'removed' })).toEqual({ ...choice, model: 'agy1', effort: 'low' })
  expect(resolveChoice(providers.slice(0, 1), choice)).toEqual(choice)
})

it('approvals are independent of completion settings, honor opt-out and alert while focused', async () => {
  const showNotification = vi.fn(async () => ({ ok: true }))
  const settings = { trigger_mode: 'unfocused', notify_agent_done: false, sound_enabled: false } as NotificationsSettings
  const dispatch = () => dispatchTaskNotification({ event: 'permission', title: 'waiting', body: 'check', settings })
  vi.stubGlobal('paperDesktop', { showNotification, isWindowFocused: async () => true })
  try {
    expect((await dispatch()).toasted).toBe(true)
    settings.notify_permission = false
    expect((await dispatch()).toasted).toBe(false)
    settings.notify_permission = true
    settings.trigger_mode = 'off'
    expect((await dispatch()).toasted).toBe(false)
    expect(showNotification).toHaveBeenCalledOnce()
  } finally { vi.unstubAllGlobals() }
})
