import { useLayoutEffect, useRef, type RefObject } from 'react'

interface ReadingState {
  anchor?: string
  fraction?: number
  top?: number
  left?: number
  scale?: number
  fitWidth?: boolean
  session?: string
  pending?: string
  provider?: string
  model?: string
  effort?: string
}

// Workspace IDs and the localhost port change on restart. Only use stable identifiers.
// A JSON tuple with a dedicated prefix cannot collide with an absolute source draft path.
export function readingKey(kind: 'pdf' | 'translation' | 'chat' | 'model', root?: string, main?: string) {
  return root ? 'pw:reading:v1:' + JSON.stringify([kind, root, main]) : ''
}

export function readState(key: string): ReadingState {
  if (!key) return {}
  try {
    const raw = window.paperDesktop?.drafts ? window.paperDesktop.drafts(key) : localStorage.getItem(key)
    const data = typeof raw === 'string' && raw && JSON.parse(raw)
    return data && typeof data === 'object' ? data : {}
  } catch {
    return {}
  }
}

export function saveState(key: string, value: ReadingState) {
  if (!key) return
  try {
    const data = JSON.stringify(value)
    if (window.paperDesktop?.drafts) window.paperDesktop.drafts(key, data)
    else localStorage.setItem(key, data)
  } catch {
    // A disabled or full storage backend must not interrupt reading.
  }
}

interface ReadingPane {
  key: string
  container: RefObject<HTMLDivElement | null>
  count: number
  at: (index: number) => string
  find: (id: string) => HTMLElement | undefined
  suppressSyncUntil: RefObject<number>
  scale?: number
  fitWidth?: boolean
}

// Use the page/paragraph at the top of the viewport and its relative offset.
// Avoid layout reads and synchronous desktop IPC during continuous wheel events.
export function useReadingPosition(pane: ReadingPane) {
  const { key, container, count, suppressSyncUntil, scale, fitWidth } = pane
  const ready = count > 0
  const latest = useRef(pane)
  const schedule = useRef<(() => void) | null>(null)
  useLayoutEffect(() => { latest.current = pane })
  useLayoutEffect(() => {
    const root = container.current
    if (!key || !root || !ready) return
    const saved = readState(key)
    const restore = () => {
      if (!root.clientHeight) return
      const el = typeof saved.anchor === 'string' && latest.current.find(saved.anchor)
      suppressSyncUntil.current = Date.now() + 350
      if (el && Number.isFinite(saved.fraction)) {
        const rect = el.getBoundingClientRect()
        const dy = rect.top - root.getBoundingClientRect().top + rect.height * saved.fraction!
        root.scrollTop += dy * root.offsetHeight / root.getBoundingClientRect().height
      } else if (Number.isFinite(saved.top)) {
        root.scrollTop = saved.top!
      }
      if (Number.isFinite(saved.left)) root.scrollLeft = saved.left!
    }
    let frame = 0
    if (saved.anchor || saved.top) {
      restore()
      // Chromium measures content-visibility paragraphs as they enter the viewport.
      frame = requestAnimationFrame(() => { frame = requestAnimationFrame(restore) })
    }
    let timer: number | undefined
    const flush = () => {
      clearTimeout(timer)
      timer = undefined
      if (!root.clientHeight || !latest.current.count) return
      const { count, at, find, scale, fitWidth } = latest.current
      const y = root.getBoundingClientRect().top
      let lo = 0, hi = count - 1
      while (lo < hi) {
        const mid = (lo + hi) >>> 1
        if ((find(at(mid))?.getBoundingClientRect().bottom ?? 0) <= y) lo = mid + 1
        else hi = mid
      }
      const anchor = at(lo)
      const rect = find(anchor)?.getBoundingClientRect()
      if (!rect?.height) return
      saveState(key, { anchor, fraction: (y - rect.top) / rect.height,
        top: root.scrollTop, left: root.scrollLeft, scale, fitWidth })
    }
    const changed = () => {
      clearTimeout(timer)
      timer = window.setTimeout(flush, 200)
    }
    const cancelRestore = () => cancelAnimationFrame(frame)
    schedule.current = changed
    root.addEventListener('scroll', changed, { passive: true })
    root.addEventListener('wheel', cancelRestore, { passive: true })
    root.addEventListener('pointerdown', cancelRestore)
    window.addEventListener('pagehide', flush)
    return () => {
      cancelRestore()
      if (timer !== undefined) flush()
      schedule.current = null
      root.removeEventListener('scroll', changed)
      root.removeEventListener('wheel', cancelRestore)
      root.removeEventListener('pointerdown', cancelRestore)
      window.removeEventListener('pagehide', flush)
    }
  }, [key, ready, container, suppressSyncUntil])
  useLayoutEffect(() => { schedule.current?.() }, [scale, fitWidth])
}
