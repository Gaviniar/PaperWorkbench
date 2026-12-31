import { useLayoutEffect, useRef, useState } from 'react'

// Follow layout changes only while the reader is at the end. Streaming Markdown,
// expanding tools and a resized composer can all change the available height.
export function useChatScroll(conversation?: string) {
  const viewport = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const following = useRef(true)
  const lastScrollTop = useRef(0)
  const [paused, setPaused] = useState(false)

  const pinToBottom = (el: HTMLDivElement) => {
    el.scrollTop = el.scrollHeight
    lastScrollTop.current = el.scrollTop
  }

  const resume = () => {
    following.current = true
    setPaused(false)
    const el = viewport.current
    if (el) pinToBottom(el)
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
    const scroll = () => {
      const top = el.scrollTop
      const prev = lastScrollTop.current
      lastScrollTop.current = top
      if (atEnd()) {
        if (following.current || top > prev) follow(true)
      } else if (top < prev - 1) {
        follow(false)
      } else if (following.current) {
        // Streaming content grew between pinToBottom() and this queued scroll event.
        pinToBottom(el)
      }
    }
    const wheel = (event: WheelEvent) => {
      if (event.deltaY < 0 && el.scrollTop > 0) follow(false)
    }
    const resize = () => {
      if (following.current) pinToBottom(el)
      else if (el.scrollHeight <= el.clientHeight + 3) follow(true)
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
