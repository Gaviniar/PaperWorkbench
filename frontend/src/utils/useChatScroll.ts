import { useLayoutEffect, useRef, useState } from 'react'

// Follow layout changes only while the reader is at the end. Streaming Markdown,
// expanding tools and a resized composer can all change the available height.
export function useChatScroll(conversation?: string) {
  const viewport = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const following = useRef(true)
  const [paused, setPaused] = useState(false)

  const resume = () => {
    following.current = true
    setPaused(false)
    const el = viewport.current
    if (el) el.scrollTop = el.scrollHeight
  }

  useLayoutEffect(() => {
    const el = viewport.current
    if (!el || !content.current) return
    resume()
    const follow = (enabled: boolean) => {
      if (following.current === enabled) return
      following.current = enabled
      setPaused(!enabled)
    }
    const atEnd = () => el.scrollHeight - el.clientHeight - el.scrollTop <= 3
    const scroll = () => follow(atEnd())
    const wheel = (event: WheelEvent) => {
      if (event.deltaY < 0 && el.scrollTop > 0) follow(false)
    }
    const resize = () => {
      if (following.current) el.scrollTop = el.scrollHeight
      else if (atEnd()) follow(true)
    }
    el.addEventListener('wheel', wheel, { passive: true })
    el.addEventListener('scroll', scroll, { passive: true })
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(resize)
    observer?.observe(el)
    observer?.observe(content.current)
    return () => {
      observer?.disconnect()
      el.removeEventListener('wheel', wheel)
      el.removeEventListener('scroll', scroll)
    }
  }, [conversation])
  return { viewport, content, paused, resume }
}
