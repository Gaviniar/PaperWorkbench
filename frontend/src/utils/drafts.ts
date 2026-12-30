import { useCallback, useLayoutEffect, useRef } from 'react'
import type { SourceDraftEntry } from '../components/SourcePane'

type Drafts = Record<string, SourceDraftEntry>

function persist(root: string, data?: string) {
  if (window.paperDesktop?.drafts) return window.paperDesktop.drafts(root, data)
  const key = 'pw:source:' + root
  if (data === undefined) return sessionStorage.getItem(key) ?? ''
  if (data) sessionStorage.setItem(key, data)
  else sessionStorage.removeItem(key)
  return true
}

export function useDraftRecovery(root: string, owner: string, drafts: Drafts,
  setDrafts: (d: Drafts) => void, toast: (s: string) => void) {
  const pending = useRef<Drafts>({})
  const saved = useRef(true)
  const healthy = useRef(true)
  const flush = useCallback(() => {
    if (!root || saved.current || !healthy.current) return
    try {
      const data = Object.keys(pending.current).length ? JSON.stringify(pending.current) : ''
      saved.current = persist(root, data) === true
    } catch { saved.current = false }
    if (!saved.current) toast('无法备份源码草稿，请在离开前手动保存。')
  }, [root, toast])

  useLayoutEffect(() => {
    if (!root || !owner) return
    healthy.current = true
    saved.current = true
    pending.current = {}
    try {
      const data = persist(root)
      if (typeof data !== 'string') throw Error()
      const recovered: Drafts = JSON.parse(data || '{}')
      for (const entry of Object.values(recovered)) {
        if (entry.projectRoot !== root || !entry.loaded || !entry.baseSha256 ||
            typeof entry.content !== 'string' || typeof entry.baseContent !== 'string') throw Error()
        entry.workspaceId = owner
      }
      pending.current = recovered
      setDrafts(recovered)
      if (Object.keys(recovered).length) toast('已恢复未保存的源码草稿。保存时将核对磁盘版本。')
    } catch {
      healthy.current = false
      toast('无法读取草稿备份，已暂停自动备份。请手动保存源码。')
    }
    const guard = (event: BeforeUnloadEvent) => {
      flush()
      if (!Object.keys(pending.current).length) return
      event.preventDefault()
      event.returnValue = true
    }
    window.addEventListener('beforeunload', guard)
    return () => {
      flush()
      window.removeEventListener('beforeunload', guard)
    }
  }, [root, owner, flush, setDrafts, toast])

  useLayoutEffect(() => {
    if (!owner || !root) return
    const entries = Object.entries(drafts).filter(([, d]) => d.workspaceId === owner &&
      d.projectRoot === root && d.loaded && d.content !== d.baseContent)
    if (!entries.length && (!Object.keys(pending.current).length || !Object.keys(drafts).length)) return
    pending.current = Object.fromEntries(entries)
    saved.current = false
    if (!entries.length) return flush()
    const timer = setTimeout(flush, 300)
    return () => clearTimeout(timer)
  }, [owner, root, drafts, flush])

  return useCallback(() => {
    flush()
    if (!Object.keys(pending.current).length) return true
    return window.confirm(saved.current && healthy.current
      ? '有未保存的源码草稿，已在本机暂存。确定继续吗？'
      : '源码草稿备份失败，离开可能丢失修改。确定继续吗？')
  }, [flush])
}
