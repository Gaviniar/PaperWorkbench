import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { chatDraftKey, useChatDraft } from '../utils/chatDraft'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('debounces desktop draft writes and flushes the last edit before closing', () => {
  vi.useFakeTimers()
  const key = chatDraftKey('paper', '')
  const drafts = vi.fn((_key: string, value?: string) => value === undefined ? 'saved' : true)
  vi.stubGlobal('paperDesktop', { drafts })
  const { result } = renderHook(() => useChatDraft(key))
  expect(result.current[0]).toBe('saved')
  act(() => result.current[1]('first'))
  act(() => result.current[1]('second'))
  expect(drafts).toHaveBeenCalledTimes(1)
  act(() => vi.advanceTimersByTime(300))
  expect(drafts).toHaveBeenLastCalledWith(key, 'second')
  act(() => result.current[1]('latest'))
  window.dispatchEvent(new Event('beforeunload'))
  window.dispatchEvent(new Event('pagehide'))
  expect(drafts).toHaveBeenCalledTimes(3)
  expect(drafts).toHaveBeenLastCalledWith(key, 'latest')
  expect(localStorage.getItem(key)).toBeNull()
})

it('does not overwrite unreadable desktop drafts or fall back to plaintext', () => {
  const key = chatDraftKey('paper', 'unreadable')
  const drafts = vi.fn(() => null)
  const notify = vi.fn()
  vi.stubGlobal('paperDesktop', { drafts })
  const { result, unmount } = renderHook(() => useChatDraft(key, notify))
  expect(notify).toHaveBeenCalledWith(expect.stringContaining('读取失败'))
  act(() => result.current[1]('temporary'))
  unmount()
  expect(drafts).toHaveBeenCalledTimes(1)
  expect(localStorage.getItem(key)).toBeNull()
})
