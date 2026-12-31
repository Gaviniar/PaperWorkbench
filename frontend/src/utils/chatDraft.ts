import { useLayoutEffect, useState } from 'react'

// Stable across backend restarts. The empty session ID belongs to the project's
// unsent first message. Only text goes here, never queued actions or attachments.
export function chatDraftKey(root: string, session: string) {
  return root ? 'pw:composer:v1:' + JSON.stringify([root, session]) : ''
}

// Pending values survive a quick remount. Deleting a session invalidates its
// pending write before the old composer unmounts and tries to flush it.
const pending = new Map<string, string>()

function readDraft(key?: string) {
  if (!key) return ''
  if (pending.has(key)) return pending.get(key)!
  try {
    const desktop = window.paperDesktop
    const value = desktop ? desktop.drafts?.(key) : localStorage.getItem(key) ?? ''
    if (typeof value === 'string') return value
  } catch { /* report once the component is mounted */ }
  return null
}

function flush(key: string) {
  const text = pending.get(key)
  if (text === undefined) return true
  try {
    const desktop = window.paperDesktop
    if (desktop) {
      if (desktop.drafts?.(key, text) !== true) return false
    } else if (text) localStorage.setItem(key, text)
    else localStorage.removeItem(key)
    pending.delete(key)
    return true
  } catch {
    return false
  }
}

export function discardChatDraft(key: string) {
  if (!key) return true
  pending.set(key, '')
  return flush(key)
}

// The caller keys the composer by the draft key so input, image uploads and
// late steer responses cannot be transferred to another conversation.
export function useChatDraft(key?: string, notify?: (message: string) => void) {
  const [initial] = useState(() => readDraft(key))
  const [input, setInput] = useState(initial ?? '')
  useLayoutEffect(() => {
    if (!key) return
    if (initial === null) {
      notify?.('聊天草稿读取失败，已暂停保存，避免覆盖原文。')
      return
    }
    const save = () => {
      if (!flush(key)) notify?.('聊天草稿未能保存，请在离开前复制文字。')
    }
    window.addEventListener('pagehide', save)
    window.addEventListener('beforeunload', save)
    return () => {
      window.removeEventListener('pagehide', save)
      window.removeEventListener('beforeunload', save)
      save()
    }
  }, [key, initial, notify])

  useLayoutEffect(() => {
    if (!key || !pending.has(key)) return
    const timer = window.setTimeout(() => {
      if (!flush(key)) notify?.('聊天草稿未能保存，请在离开前复制文字。')
    }, 250)
    return () => window.clearTimeout(timer)
  }, [input, key, notify])

  const change = (text: string) => {
    setInput(text)
    if (!key || initial === null) return
    pending.set(key, text)
    // A first send can assign a session ID and unmount us in the same update.
    if (!text && !flush(key)) notify?.('聊天草稿清除失败，重新打开时可能仍会显示。')
  }
  return [input, change] as const
}
