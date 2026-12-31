import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { readingKey, readState, useReadingPosition } from '../utils/readingState'
import * as pdfjsLib from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import {
  ArrowRight,
  BookmarkPlus,
  Loader2,
  Lock,
  Maximize2,
  MessageSquare,
  Palette,
  Scan,
  Sparkles,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { t, type UiLanguage } from '../i18n'
import { api } from '../services/api'
import type {
  HighlightBox,
  MarkDraft,
  MarkItem,
  PdfColorMode,
  PrecisionLevel,
  SelectionContext,
} from '../types'
import { SelectMenu } from './ui/SelectMenu'

pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorkerUrl

interface PdfPaneProps {
  projectRoot: string
  mainTex?: string
  pdfVersion: number
  pdfReady: boolean
  compiling?: boolean
  theme?: 'light' | 'dark'
  pdfColorMode?: PdfColorMode
  darkFilter?: boolean
  highlightBoxes: HighlightBox[]
  scrollTarget?: { page: number; top: number; seq: number } | null
  marks: MarkItem[]
  activeMarkId: number | null
  lang?: UiLanguage
  scrollSyncLocked?: boolean
  onChangePdfColorMode?: (mode: PdfColorMode) => void
  onActivePageChange?: (page: number, totalPages: number, topPt?: number) => void
  onSelectForAgent: (ctx: SelectionContext, mode: 'edit' | 'ask') => void
  onLockMcpSelection: (ctx: SelectionContext) => void
  onRequestMark: (draft: MarkDraft) => void
  onClickMarkBadge: (mark: MarkItem) => void
  onJumpToBlock: (blockId: string) => void
}

interface FloatingBarState {
  x: number
  y: number
  context: SelectionContext
  pdfBoxes: HighlightBox[]
}

interface PageSizePt {
  width: number
  height: number
}

interface RegionDragState {
  page: number
  startX: number
  startY: number
  curX: number
  curY: number
}

const PRECISION_META: Record<PrecisionLevel, { label: string; dot: string }> = {
  exact: { label: '精确', dot: 'bg-emerald-500' },
  block: { label: '整块', dot: 'bg-amber-500' },
  ambiguous: { label: '待确认', dot: 'bg-rose-500' },
}

export const PdfPane = memo(function PdfPane({
  projectRoot,
  mainTex,
  pdfVersion,
  pdfReady,
  compiling = false,
  theme = 'light',
  pdfColorMode = 'auto',
  darkFilter = true,
  highlightBoxes,
  scrollTarget = null,
  marks,
  activeMarkId,
  lang = 'zh',
  scrollSyncLocked = false,
  onChangePdfColorMode,
  onActivePageChange,
  onSelectForAgent,
  onLockMcpSelection,
  onRequestMark,
  onClickMarkBadge,
  onJumpToBlock,
}: PdfPaneProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const key = readingKey('pdf', projectRoot, mainTex)
  const [saved] = useState(() => readState(key))
  const [fitWidth, setFitWidth] = useState(saved.fitWidth !== false)
  const [boxSelectMode, setBoxSelectMode] = useState(false)
  const [scale, setScale] = useState(typeof saved.scale === 'number' && saved.scale >= 0.55 && saved.scale <= 2.4 ? saved.scale : 1.15)
  const [numPages, setNumPages] = useState(0)
  const [currentPage, setCurrentPage] = useState(1)
  const [pageInput, setPageInput] = useState('1')
  const [pdfDoc, setPdfDoc] = useState<pdfjsLib.PDFDocumentProxy | null>(null)
  const [defaultPageSize, setDefaultPageSize] = useState<PageSizePt>({ width: 612, height: 792 })
  const [pageSizes, setPageSizes] = useState<Record<number, PageSizePt>>({})
  const [visiblePages, setVisiblePages] = useState<number[]>([1])
  const [loadError, setLoadError] = useState('')
  const [floating, setFloating] = useState<FloatingBarState | null>(null)
  const [dragBox, setDragBox] = useState<RegionDragState | null>(null)

  const pageRefs = useRef<Map<number, HTMLDivElement>>(new Map())
  const renderedSignatureRef = useRef<Map<number, string>>(new Map())
  const renderTasksRef = useRef<Map<number, pdfjsLib.RenderTask>>(new Map())
  const [paintScale, setPaintScale] = useState(scale)
  const [pixelRatio, setPixelRatio] = useState(() => window.devicePixelRatio || 1)
  useEffect(() => {
    const media = window.matchMedia(`(resolution: ${pixelRatio}dppx)`)
    const update = () => setPixelRatio(window.devicePixelRatio || 1)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [pixelRatio])
  const zoomAnchor = useRef<{ el: HTMLElement; x: number; y: number; fx: number; fy: number } | null>(null)
  const displayScale = useRef(scale)
  const drawQueue = useRef<number[]>([])
  const kickRenderer = useRef<() => void>(() => {})
  const programmaticScrollUntilRef = useRef<number>(0)
  useReadingPosition({
    key, container: containerRef, count: numPages, scale, fitWidth,
    at: i => String(i + 1), find: id => pageRefs.current.get(Number(id)),
    suppressSyncUntil: programmaticScrollUntilRef,
  })
  const scrollSyncLockedRef = useRef(scrollSyncLocked)
  scrollSyncLockedRef.current = scrollSyncLocked
  const onActivePageChangeRef = useRef(onActivePageChange)
  onActivePageChangeRef.current = onActivePageChange
  const scrollAnchorTimerRef = useRef<number | null>(null)

  const reportViewportAnchor = useCallback(
    (fallbackPage?: number) => {
      if (!scrollSyncLockedRef.current || Date.now() <= programmaticScrollUntilRef.current) return
      const root = containerRef.current
      if (!root || !numPages) return
      const view = root.getBoundingClientRect()
      const anchorY = view.top + 80
      let bestPage = fallbackPage ?? currentPage
      let bestTopPt = 0
      let matched = false
      for (let p = 1; p <= numPages; p++) {
        const el = pageRefs.current.get(p)
        if (!el) continue
        const rect = el.getBoundingClientRect()
        if (rect.bottom >= anchorY) {
          const zoom = rect.width / el.offsetWidth || 1
          bestPage = p
          bestTopPt = Math.max(0, (anchorY - rect.top) / (zoom * Math.max(0.1, displayScale.current)))
          matched = true
          break
        }
      }
      if (!matched && fallbackPage) {
        bestPage = fallbackPage
      }
      onActivePageChangeRef.current?.(bestPage, numPages, Number(bestTopPt.toFixed(1)))
    },
    [currentPage, numPages],
  )

  useEffect(() => {
    return () => {
      if (scrollAnchorTimerRef.current !== null) {
        window.clearTimeout(scrollAnchorTimerRef.current)
      }
    }
  }, [])

  // Wheel gestures resize the page boxes immediately. Rasterization waits for the gesture to settle.
  useLayoutEffect(() => {
    displayScale.current = scale
    const root = containerRef.current
    const anchor = zoomAnchor.current
    if (!root || !anchor) return
    zoomAnchor.current = null
    if (!root.contains(anchor.el)) return
    const rect = anchor.el.getBoundingClientRect()
    const cssZoom = rect.width / anchor.el.offsetWidth || 1
    root.scrollLeft += (rect.left + rect.width * anchor.fx - anchor.x) / cssZoom
    root.scrollTop += (rect.top + rect.height * anchor.fy - anchor.y) / cssZoom
  }, [scale])

  useEffect(() => {
    if (scale === paintScale) return
    const id = setTimeout(() => setPaintScale(scale), 180)
    return () => clearTimeout(id)
  }, [scale, paintScale])

  useEffect(() => {
    const root = containerRef.current
    if (!root || !pdfDoc) return
    let frame = 0, delta = 0, x = 0, y = 0
    let target: HTMLElement | null = null
    const preview = () => {
      frame = 0
      const el = target ?? pageRefs.current.get(currentPage)
      const next = Math.min(2.4, Math.max(0.55, displayScale.current * Math.exp(-delta * 0.0016)))
      delta = 0
      if (!el || next === displayScale.current) return
      const rect = el.getBoundingClientRect()
      if (!rect.width || !rect.height) return
      zoomAnchor.current = { el, x, y, fx: (x - rect.left) / rect.width, fy: (y - rect.top) / rect.height }
      programmaticScrollUntilRef.current = Date.now() + 350
      setFloating(null)
      setFitWidth(false)
      setScale(next)
    }
    function wheel(event: WheelEvent) {
      if (!(event.ctrlKey || event.metaKey) || !event.deltaY) return
      event.preventDefault()
      event.stopPropagation()
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 100 : 1
      delta += Math.max(-250, Math.min(250, event.deltaY * unit))
      x = event.clientX
      y = event.clientY
      target = (event.target as Element).closest<HTMLElement>('[data-page-number]')
      if (!frame) frame = requestAnimationFrame(preview)
    }
    root.addEventListener('wheel', wheel, { passive: false })
    return () => {
      cancelAnimationFrame(frame)
      root.removeEventListener('wheel', wheel)
    }
  }, [pdfDoc, currentPage])

  // Resolve visual PDF page color mode (Zotero 7 dark charcoal vs Sepia vs Original white)
  const effectivePdfClass =
    pdfColorMode === 'sepia'
      ? 'pw-pdf-mode-sepia'
      : pdfColorMode === 'original'
        ? ''
        : theme === 'dark' && darkFilter
          ? 'pw-pdf-mode-zotero-dark'
          : ''

  useEffect(() => {
    // Always clear previous project's render state immediately on projectRoot / pdfVersion change
    renderTasksRef.current.forEach((rt) => {
      try {
        rt.cancel()
      } catch {
        // ignore
      }
    })
    renderTasksRef.current.clear()
    renderedSignatureRef.current.clear()
    setFloating(null)
    setDragBox(null)

    if (!projectRoot || !pdfReady || pdfVersion <= 0) {
      setPdfDoc(null)
      setNumPages(0)
      setPageSizes({})
      setVisiblePages([1])
      setCurrentPage(1)
      setPageInput('1')
      return
    }
    let cancelled = false
    setLoadError('')
    setPdfDoc(null)
    setNumPages(0)
    setPageSizes({})
    const pdfUrl = `/api/pdf?project=${encodeURIComponent(projectRoot)}&v=${pdfVersion}`
    const task = pdfjsLib.getDocument(pdfUrl)
    task.promise
      .then(async (doc) => {
        if (cancelled) return
        renderedSignatureRef.current.clear()
        const p1 = await doc.getPage(1)
        if (cancelled) return
        const vp1 = p1.getViewport({ scale: 1 })
        setDefaultPageSize({ width: vp1.width, height: vp1.height })
        setPageSizes({ 1: { width: vp1.width, height: vp1.height } })
        // Pre-compute fitWidth scale synchronously before first render to avoid initial scale-change cancellation race
        if (fitWidth && containerRef.current && vp1.width > 0) {
          const avail = containerRef.current.clientWidth - 40
          if (avail > 140) {
            const initScale = Math.min(2.4, Math.max(0.55, Number((avail / vp1.width).toFixed(3))))
            setScale(initScale)
            setPaintScale(initScale)
          }
        }
        setPdfDoc(doc)
        setNumPages(doc.numPages)
        setVisiblePages([1])
        setCurrentPage(1)
        setPageInput('1')
      })
      .catch((err) => {
        if (!cancelled) setLoadError(String(err))
      })
    return () => {
      cancelled = true
      renderTasksRef.current.forEach((rt) => {
        try {
          rt.cancel()
        } catch {
          // ignore
        }
      })
      renderTasksRef.current.clear()
      task.destroy().catch(() => {})
    }
  }, [projectRoot, pdfVersion, pdfReady])

  useEffect(() => {
    if (!fitWidth || !containerRef.current) return
    let rafId = 0
    const computeScale = () => {
      rafId = 0
      const el = containerRef.current
      if (!el) return
      const avail = el.clientWidth - 40
      if (avail > 140 && defaultPageSize.width > 0) {
        const next = Math.min(2.4, Math.max(0.55, Number((avail / defaultPageSize.width).toFixed(3))))
        setScale((prev) => (Math.abs(prev - next) >= 0.008 ? next : prev))
      }
    }
    computeScale()
    // Track panel width immediately via rAF for silky CSS scaling; PDF.js rasterization debounces on paintScale (180ms).
    const ro = new ResizeObserver(() => {
      if (!rafId) rafId = requestAnimationFrame(computeScale)
    })
    ro.observe(containerRef.current)
    return () => {
      if (rafId) cancelAnimationFrame(rafId)
      ro.disconnect()
    }
  }, [fitWidth, defaultPageSize.width])

  useEffect(() => {
    if (!numPages || !containerRef.current) return
    const visibleSet = new Set<number>()
    const io = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const p = Number((entry.target as HTMLElement).dataset.pageNumber)
          if (!p) continue
          if (entry.isIntersecting) visibleSet.add(p)
          else visibleSet.delete(p)
        }
        const sorted = Array.from(visibleSet).sort((a, b) => a - b)
        if (sorted.length > 0) {
          setVisiblePages(prev => prev.length === sorted.length && prev.every((p, i) => p === sorted[i]) ? prev : sorted)
          setCurrentPage(sorted[0])
          setPageInput(String(sorted[0]))
          if (scrollSyncLockedRef.current && Date.now() > programmaticScrollUntilRef.current) {
            reportViewportAnchor(sorted[0])
          }
        }
      },
      {
        root: containerRef.current,
        rootMargin: '250px 0px',
        threshold: 0.02,
      },
    )

    pageRefs.current.forEach((el) => io.observe(el))
    return () => io.disconnect()
  }, [numPages])

  useEffect(() => {
    if (!pdfDoc || numPages === 0) return
    let cancelled = false

    const scale = paintScale
    const sig = `${pdfVersion}@${scale.toFixed(3)}:${pixelRatio}`
    let textTask: pdfjsLib.TextLayer | undefined

    const renderPage = async (pageNum: number) => {
      if (cancelled) return
      if (renderedSignatureRef.current.get(pageNum) === sig) return
      const wrapper = pageRefs.current.get(pageNum)
      if (!wrapper) return
      const surface = wrapper.querySelector('.pw-pdf-surface')
      const textDiv = wrapper.querySelector('.textLayer') as HTMLDivElement | null
      if (!surface || !textDiv) return

      // Keep the last complete frame visible while PDF.js paints into a detached canvas.
      const buffer = document.createElement('canvas')
      const page = await pdfDoc.getPage(pageNum)
      if (cancelled) return

      const baseVp = page.getViewport({ scale: 1 })
      setPageSizes((prev) => {
        const existing = prev[pageNum]
        if (existing && Math.abs(existing.width - baseVp.width) < 0.5 && Math.abs(existing.height - baseVp.height) < 0.5) {
          return prev
        }
        return { ...prev, [pageNum]: { width: baseVp.width, height: baseVp.height } }
      })

      const viewport = page.getViewport({ scale })
      // Supersample fine strokes even at 100% Windows display scaling. Match
      // the rounded page dimensions so each CSS pixel covers an even grid.
      const width = Math.round(viewport.width)
      const height = Math.round(viewport.height)
      const dpr = Math.min(Math.max(2, pixelRatio), 3, Math.sqrt(6_000_000 / (width * height)),
        8192 / Math.max(width, height))
      buffer.width = Math.max(1, Math.floor(width * dpr))
      buffer.height = Math.max(1, Math.floor(height * dpr))
      buffer.className = 'block w-full h-full'
      const ctx = buffer.getContext('2d', { alpha: false })
      if (!ctx) return
      const renderTask = page.render({
        canvasContext: ctx, viewport,
        transform: [buffer.width / viewport.width, 0, 0, buffer.height / viewport.height, 0, 0],
      })
      renderTasksRef.current.set(pageNum, renderTask)
      try {
        await renderTask.promise
      } catch (err: any) {
        if (err?.name === 'RenderingCancelledException') return
        throw err
      } finally {
        if (renderTasksRef.current.get(pageNum) === renderTask) renderTasksRef.current.delete(pageNum)
      }
      if (cancelled || !wrapper.isConnected) return
      // Swap the finished canvas instead of allocating and copying it a second time.
      const previous = surface.querySelector('canvas')
      surface.replaceChildren(buffer)
      if (previous) previous.width = previous.height = 0
      textDiv.replaceChildren()
      textDiv.style.setProperty('--scale-factor', String(scale))
      const textContent = await page.getTextContent()
      if (cancelled) return
      textTask = new pdfjsLib.TextLayer({
        textContentSource: textContent,
        container: textDiv,
        viewport,
      })
      await textTask.render()
      textTask = undefined
      if (!cancelled) {
        renderedSignatureRef.current.set(pageNum, sig)
      }
    }

    let running = false
    kickRenderer.current = async () => {
      if (running || cancelled) return
      running = true
      try {
        while (drawQueue.current.length && !cancelled) {
          const p = drawQueue.current.shift()!
          try {
            await renderPage(p)
          } catch (err) {
            if (!cancelled) console.error('PDF rendering failed', p, err)
          }
        }
      } finally {
        running = false
      }
    }
    return () => {
      cancelled = true
      textTask?.cancel()
      renderTasksRef.current.forEach(task => task.cancel())
      kickRenderer.current = () => {}
    }
  }, [pdfDoc, numPages, paintScale, pdfVersion, pixelRatio])

  useEffect(() => {
    if (!pdfDoc || !numPages) return
    if (paintScale !== scale) {
      drawQueue.current = []
      return
    }
    const minVis = visiblePages[0] ?? 1
    const maxVis = visiblePages[visiblePages.length - 1] ?? 1
    const targets = new Set(visiblePages)
    if (maxVis < numPages) targets.add(maxVis + 1)
    if (minVis > 1) targets.add(minVis - 1)
    for (const [pNum, task] of renderTasksRef.current) {
      if (!targets.has(pNum)) task.cancel()
    }
    for (const [pNum] of renderedSignatureRef.current.entries()) {
      if (pNum < minVis - 2 || pNum > maxVis + 2) {
        const w = pageRefs.current.get(pNum)
        const c = w?.querySelector('canvas')
        const t = w?.querySelector('.textLayer')
        if (c) {
          c.width = 0
          c.height = 0
        }
        if (t) t.innerHTML = ''
        renderedSignatureRef.current.delete(pNum)
      }
    }

    drawQueue.current = [...targets]
    kickRenderer.current()
  }, [pdfDoc, numPages, visiblePages, scale, paintScale, pdfVersion, pixelRatio])

  useEffect(() => {
    if (!scrollTarget || scrollTarget.page <= 0) return
    const wrapper = pageRefs.current.get(scrollTarget.page)
    const root = containerRef.current
    if (wrapper && root) {
      programmaticScrollUntilRef.current = Date.now() + 700
      const page = wrapper.getBoundingClientRect()
      const view = root.getBoundingClientRect()
      const zoom = page.width / wrapper.offsetWidth || 1
      const top = root.scrollTop + (page.top - view.top) / zoom + scrollTarget.top * displayScale.current - 140
      root.scrollTo({ top: Math.max(0, top), behavior: 'smooth' })
    }
  }, [scrollTarget, numPages])

  useEffect(() => {
    if (!highlightBoxes.length) return
    const first = highlightBoxes[0]
    const wrapper = pageRefs.current.get(first.page)
    const root = containerRef.current
    if (wrapper && root) {
      programmaticScrollUntilRef.current = Date.now() + 700
      const page = wrapper.getBoundingClientRect()
      const view = root.getBoundingClientRect()
      const zoom = page.width / wrapper.offsetWidth || 1
      const top = root.scrollTop + (page.top - view.top) / zoom + first.top * displayScale.current - 140
      const x = (page.left - view.left) / zoom + first.left * displayScale.current
      const width = first.width * displayScale.current
      const left = x < 0 || x + width > root.clientWidth
        ? root.scrollLeft + x - Math.max(12, (root.clientWidth - width) / 2)
        : root.scrollLeft
      root.scrollTo({ top: Math.max(0, top), left: Math.max(0, left), behavior: 'smooth' })
    }
  }, [highlightBoxes, numPages])

  const jumpToPage = useCallback(
    (target: number) => {
      const clamped = Math.max(1, Math.min(numPages || 1, target))
      setCurrentPage(clamped)
      setPageInput(String(clamped))
      const el = pageRefs.current.get(clamped)
      if (el && containerRef.current) {
        containerRef.current.scrollTo({ top: Math.max(0, el.offsetTop - 16), behavior: 'smooth' })
      }
    },
    [numPages],
  )

  // Region box drag start (Box Mode ON or Alt + drag)
  const handlePageMouseDown = (pageNum: number, e: React.MouseEvent<HTMLDivElement>) => {
    if (!(boxSelectMode || e.altKey) || e.button !== 0) return
    const el = pageRefs.current.get(pageNum)
    if (!el) return
    e.preventDefault()
    window.getSelection()?.removeAllRanges()
    setFloating(null)
    const rect = el.getBoundingClientRect()
    const x = Math.max(0, e.clientX - rect.left)
    const y = Math.max(0, e.clientY - rect.top)
    setDragBox({ page: pageNum, startX: x, startY: y, curX: x, curY: y })
  }

  const handlePageMouseMove = (pageNum: number, e: React.MouseEvent<HTMLDivElement>) => {
    if (!dragBox || dragBox.page !== pageNum) return
    const el = pageRefs.current.get(pageNum)
    if (!el) return
    const rect = el.getBoundingClientRect()
    setDragBox((prev) =>
      prev
        ? {
            ...prev,
            curX: Math.max(0, Math.min(rect.width, e.clientX - rect.left)),
            curY: Math.max(0, Math.min(rect.height, e.clientY - rect.top)),
          }
        : null,
    )
  }

  const finishRegionDrag = async (e: React.MouseEvent<HTMLDivElement>) => {
    if (!dragBox) return
    const box = dragBox
    setDragBox(null)

    const leftPx = Math.min(box.startX, box.curX)
    const topPx = Math.min(box.startY, box.curY)
    const widthPx = Math.abs(box.curX - box.startX)
    const heightPx = Math.abs(box.curY - box.startY)
    if (widthPx < 10 || heightPx < 10) return

    const leftPt = leftPx / scale
    const topPt = topPx / scale
    const widthPt = widthPx / scale
    const heightPt = heightPx / scale

    // Automatically crop region from the rendered PDF.js canvas into a lightweight PNG thumbnail
    let thumbnailDataUrl: string | undefined
    try {
      const wrapper = pageRefs.current.get(box.page)
      const srcCanvas = wrapper?.querySelector('canvas') as HTMLCanvasElement | null
      if (srcCanvas && srcCanvas.width > 0 && srcCanvas.height > 0 && wrapper) {
        const cssW = wrapper.clientWidth || 1
        const cssH = wrapper.clientHeight || 1
        const rx = srcCanvas.width / cssW
        const ry = srcCanvas.height / cssH
        const sx = Math.max(0, Math.floor(leftPx * rx))
        const sy = Math.max(0, Math.floor(topPx * ry))
        const sw = Math.min(srcCanvas.width - sx, Math.max(1, Math.floor(widthPx * rx)))
        const sh = Math.min(srcCanvas.height - sy, Math.max(1, Math.floor(heightPx * ry)))
        const maxOutW = 420
        const outScale = sw > maxOutW ? maxOutW / sw : 1
        const off = document.createElement('canvas')
        off.width = Math.max(1, Math.round(sw * outScale))
        off.height = Math.max(1, Math.round(sh * outScale))
        const octx = off.getContext('2d')
        if (octx) {
          octx.fillStyle = '#ffffff'
          octx.fillRect(0, 0, off.width, off.height)
          octx.drawImage(srcCanvas, sx, sy, sw, sh, 0, 0, off.width, off.height)
          thumbnailDataUrl = off.toDataURL('image/png')
        }
      }
    } catch {
      thumbnailDataUrl = undefined
    }

    try {
      const sync = await api.syncRegion({
        page: box.page,
        left: leftPt,
        top: topPt,
        width: widthPt,
        height: heightPt,
      })
      if (!sync.found) return
      const regionBoxes: HighlightBox[] =
        sync.pdf_boxes && sync.pdf_boxes.length > 0
          ? sync.pdf_boxes
          : [{ page: box.page, left: leftPt, top: topPt, width: widthPt, height: heightPt }]

      onRequestMark({
        source: 'pdf_region',
        file: sync.file,
        start_line: sync.start_line,
        end_line: sync.end_line,
        block_id: sync.block_id,
        selected_text: `[框选区域 P${box.page}]`,
        raw_tex: sync.raw_tex,
        pdf_boxes: regionBoxes,
        thumbnail_data_url: thumbnailDataUrl,
        confidence: sync.confidence,
        confidence_reason: sync.confidence_reason,
        anchorX: e.clientX,
        anchorY: e.clientY,
      })
    } catch (err) {
      console.error('Region SyncTeX failed:', err)
    }
  }

  const handleMouseUp = async (e: React.MouseEvent<HTMLDivElement>) => {
    if (dragBox) {
      await finishRegionDrag(e)
      return
    }
    if (boxSelectMode) return

    const sel = window.getSelection()
    if (!sel || sel.isCollapsed) {
      setFloating(null)
      return
    }
    const text = sel.toString().trim()
    if (text.length < 3) {
      setFloating(null)
      return
    }

    const range = sel.getRangeAt(0)
    const rects = range.getClientRects()
    if (!rects.length) return

    const firstRect = rects[0]
    const lastRect = rects[rects.length - 1]

    const findPageForNode = (node: Node | null): number | null => {
      let cur: HTMLElement | null =
        node?.nodeType === Node.ELEMENT_NODE ? (node as HTMLElement) : node?.parentElement || null
      while (cur) {
        if (cur.dataset?.pageNumber) return Number(cur.dataset.pageNumber)
        cur = cur.parentElement
      }
      return null
    }

    const startPage = findPageForNode(range.startContainer)
    const endPage = findPageForNode(range.endContainer) || startPage
    if (!startPage) return

    const startEl = pageRefs.current.get(startPage)
    const endEl = pageRefs.current.get(endPage || startPage)
    if (!startEl || !endEl) return

    const sBox = startEl.getBoundingClientRect()
    const eBox = endEl.getBoundingClientRect()

    const xPt = Math.max(0, (firstRect.left - sBox.left) / scale)
    const yPt = Math.max(0, (firstRect.top + firstRect.height / 2 - sBox.top) / scale)
    const exPt = Math.max(0, (lastRect.right - eBox.left) / scale)
    const eyPt = Math.max(0, (lastRect.top + lastRect.height / 2 - eBox.top) / scale)

    // Compute clean selection bounding box in 72 dpi pt for Mark visual anchor
    const selBoxes: HighlightBox[] = [
      {
        page: startPage,
        left: Math.max(0, (firstRect.left - sBox.left) / scale),
        top: Math.max(0, (firstRect.top - sBox.top) / scale),
        width: Math.max(12, firstRect.width / scale),
        height: Math.max(10, firstRect.height / scale),
      },
    ]

    try {
      const sync = await api.syncReverse({
        page: startPage,
        x: xPt,
        y: yPt,
        end_page: endPage || startPage,
        end_x: exPt,
        end_y: eyPt,
        selected_text: text,
      })
      if (!sync.found) return
      const ctx: SelectionContext = {
        source: 'pdf',
        file: sync.file,
        start_line: sync.start_line,
        end_line: sync.end_line,
        block_id: sync.block_id,
        selected_text: text,
        raw_tex: sync.raw_tex,
        surrounding_tex: sync.surrounding_tex,
        confidence: sync.confidence,
        confidence_reason: sync.confidence_reason,
      }
      setFloating({
        x: Math.min(window.innerWidth - 440, Math.max(12, firstRect.left)),
        y: Math.max(54, firstRect.top - 46),
        context: ctx,
        pdfBoxes: selBoxes,
      })
    } catch (err) {
      console.error('Reverse sync failed:', err)
    }
  }

  const activeMarks = marks.filter((m) => m.status === 'open' || m.status === 'in_review')

  const pdfColorOptions = [
    {
      value: 'auto',
      label: theme === 'dark' ? 'Zotero 炭灰' : '跟随深色',
      description: '深色主题下自动转为 Zotero 7 柔和深炭灰 (#1a1b1e)',
    },
    { value: 'sepia', label: '暖棕护眼', description: '低蓝光羊皮纸护眼底色 (#f4ecd8)' },
    { value: 'original', label: '原色白纸', description: '保留 PDF 原始白底与彩图色彩' },
  ]

  return (
    <div className="h-full flex flex-col bg-[var(--pw-pdf-canvas-bg)] relative">
      {/* Slim minimalist sub-header */}
      <div className="h-11 shrink-0 bg-[var(--pw-bg-surface)] border-b border-[var(--pw-border)] px-3.5 flex items-center justify-between gap-2 text-sm text-[var(--pw-text-secondary)]">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-[var(--pw-text-primary)]">PDF</span>
          {numPages > 0 && (
            <div className="flex items-center gap-1 text-[12.5px] font-mono">
              <input
                type="text"
                value={pageInput}
                onChange={(e) => setPageInput(e.target.value.replace(/[^\d]/g, ''))}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') jumpToPage(Number(pageInput) || 1)
                }}
                onBlur={() => setPageInput(String(currentPage))}
                className="w-10 text-center rounded border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] text-[var(--pw-text-primary)] py-0.5 text-[12.5px] focus:outline-none focus:ring-1 focus:ring-[var(--pw-ring)]"
                title="输入页码回车跳转"
              />
              <span className="text-[var(--pw-text-muted)]">/ {numPages}</span>
            </div>
          )}

          {/* Region box selection mode toggle */}
          <button
            type="button"
            onClick={() => setBoxSelectMode((v) => !v)}
            className={`inline-flex items-center gap-1.5 h-8 px-2.5 rounded-full border text-[13px] font-medium transition-colors ${
              boxSelectMode
                ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
                : 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]'
            }`}
            title="框选插图/表格/复杂公式添加批注（常态下按住 Alt 拖拽也可直接框选）"
          >
            <Scan className="w-4 h-4" />
            <span>{t(lang, 'boxSelect')}</span>
          </button>

          {onChangePdfColorMode && (
            <SelectMenu
              value={pdfColorMode}
              options={pdfColorOptions}
              onChange={(v) => onChangePdfColorMode(v as PdfColorMode)}
              leading={<Palette className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />}
              maxLabelWidth="max-w-[96px]"
              title="切换 PDF 阅读底色（看彩色实验图时可一键切回原色白纸）"
            />
          )}
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <button
            onClick={() => {
              setFitWidth(false)
              setScale((s) => Math.max(0.55, Number((s - 0.15).toFixed(2))))
            }}
            className="p-1.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)]"
            title="缩小"
          >
            <ZoomOut className="w-4 h-4" />
          </button>
          <span className="w-12 text-center font-mono text-[12.5px] text-[var(--pw-text-secondary)]">
            {Math.round(scale * 100)}%
          </span>
          <button
            onClick={() => {
              setFitWidth(false)
              setScale((s) => Math.min(2.4, Number((s + 0.15).toFixed(2))))
            }}
            className="p-1.5 rounded hover:bg-[var(--pw-bg-hover)] text-[var(--pw-text-secondary)]"
            title="放大"
          >
            <ZoomIn className="w-4 h-4" />
          </button>
          <button
            onClick={() => setFitWidth((v) => !v)}
            className={`ml-1 inline-flex items-center gap-1.5 h-8 px-2.5 rounded-full border text-[13px] font-medium transition-colors ${
              fitWidth
                ? 'bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] border-transparent'
                : 'bg-[var(--pw-bg-surface)] text-[var(--pw-text-secondary)] border-[var(--pw-border)] hover:bg-[var(--pw-bg-hover)]'
            }`}
            title="随分栏宽度自动缩放 PDF"
          >
            <Maximize2 className="w-3.5 h-3.5" />
            <span>{t(lang, 'fitWidth')}</span>
          </button>
        </div>
      </div>

      {/* Live Compiling Banner */}
      {compiling && pdfReady && (
        <div className="px-3 py-1.5 bg-[var(--pw-bg-elevated)] border-b border-[var(--pw-border)] flex items-center justify-center gap-2 text-xs text-[var(--pw-text-secondary)]">
          <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--pw-text-primary)]" />
          <span>正在编译 LaTeX 与 BibTeX，完成后自动刷新 PDF...</span>
        </div>
      )}

      {/* Scrollable Lazy PDF Stack */}
      <div
        ref={containerRef}
        data-testid="pdf-scroll"
        style={{ overflowAnchor: 'none' }}
        onMouseUp={handleMouseUp}
        onScroll={() => {
          if (floating) setFloating(null)
          if (scrollSyncLockedRef.current && Date.now() > programmaticScrollUntilRef.current) {
            if (scrollAnchorTimerRef.current !== null) window.clearTimeout(scrollAnchorTimerRef.current)
            scrollAnchorTimerRef.current = window.setTimeout(() => {
              scrollAnchorTimerRef.current = null
              reportViewportAnchor()
            }, 75)
          }
        }}
        className={`flex-1 overflow-auto p-4 flex flex-col items-start gap-4 ${
          boxSelectMode ? 'cursor-crosshair select-none' : ''
        }`}
      >
        {!pdfReady && (
          <div className="my-auto text-center text-[var(--pw-text-secondary)] text-sm space-y-2">
            {compiling ? (
              <>
                <Loader2 className="w-6 h-6 animate-spin mx-auto text-[var(--pw-text-primary)]" />
                <p className="font-medium text-[var(--pw-text-primary)]">正在编译 LaTeX 与 BibTeX...</p>
                <p className="text-xs text-[var(--pw-text-muted)]">首次编译包含 BibTeX 与多遍交叉引用，通常需要 5–15 秒。</p>
              </>
            ) : (
              <>
                <p className="font-medium text-[var(--pw-text-primary)]">尚未生成 PDF</p>
                <p className="text-xs text-[var(--pw-text-muted)]">点击顶部「编译」按钮即可编译当前 LaTeX 论文。</p>
              </>
            )}
          </div>
        )}
        {loadError && (
          <div className="p-3 rounded-lg border border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-400 text-xs max-w-md">
            PDF 加载失败：{loadError}
          </div>
        )}
        {Array.from({ length: numPages }, (_, i) => i + 1).map((pageNum) => {
          const base = pageSizes[pageNum] || defaultPageSize
          const wPx = Math.round(base.width * scale)
          const hPx = Math.round(base.height * scale)
          const pageBoxes = highlightBoxes.filter((b) => b.page === pageNum)
          const pageMarks = activeMarks.filter((m) => m.pdf_boxes.some((b) => b.page === pageNum))

          return (
            <div
              key={pageNum}
              data-page-number={pageNum}
              ref={(el) => {
                if (el) pageRefs.current.set(pageNum, el)
                else pageRefs.current.delete(pageNum)
              }}
              onMouseDown={(e) => handlePageMouseDown(pageNum, e)}
              onMouseMove={(e) => handlePageMouseMove(pageNum, e)}
              style={{ width: `${wPx}px`, height: `${hPx}px` }}
              className={`pw-pdf-page shrink-0 mx-auto ${effectivePdfClass}`}
            >
              <div className="pw-pdf-surface w-full h-full" />
              <div style={{ visibility: scale === paintScale ? undefined : "hidden" }} className={`textLayer ${boxSelectMode ? 'pointer-events-none' : ''}`} />

              {/* Forward SyncTeX highlight overlay */}
              {pageBoxes.map((box, idx) => (
                <div
                  key={`hl-${idx}`}
                  data-testid="pdf-forward-highlight"
                  className="pointer-events-none absolute bg-amber-400/25 rounded-xs"
                  style={{
                    left: `${box.left * scale}px`,
                    top: `${box.top * scale}px`,
                    width: `${box.width * scale}px`,
                    height: `${box.height * scale}px`,
                  }}
                />
              ))}

              {/* Persistent restrained #N Mark anchors on PDF */}
              {pageMarks.map((mark) => {
                const boxes = mark.pdf_boxes.filter((b) => b.page === pageNum)
                const first = boxes[0]
                if (!first) return null
                const isFocused = mark.id === activeMarkId
                return (
                  <div key={`mark-${mark.id}`}>
                    {boxes.map((b, bi) => (
                      <div
                        key={bi}
                        onClick={(e) => {
                          e.stopPropagation()
                          onClickMarkBadge(mark)
                        }}
                        title={`#${mark.mark_no} ${mark.instruction}`}
                        className={`absolute rounded-xs cursor-pointer transition-colors ${
                          isFocused
                            ? 'bg-zinc-900/15 border border-zinc-900/70'
                            : mark.status === 'in_review'
                              ? 'bg-amber-400/15 border border-amber-500/50 border-dashed'
                              : 'bg-zinc-500/12 border border-zinc-500/40 hover:bg-zinc-500/20'
                        }`}
                        style={{
                          left: `${b.left * scale}px`,
                          top: `${b.top * scale}px`,
                          width: `${Math.max(14, b.width * scale)}px`,
                          height: `${Math.max(12, b.height * scale)}px`,
                        }}
                      />
                    ))}
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation()
                        onClickMarkBadge(mark)
                      }}
                      title={`#${mark.mark_no} (${mark.file}:${mark.start_line}-${mark.end_line})\n${mark.instruction}`}
                      className={`absolute z-10 -translate-y-1/2 px-2 py-0.5 rounded-full font-mono text-xs font-semibold shadow-sm border transition-transform hover:scale-105 ${
                        isFocused
                          ? 'bg-zinc-900 text-white border-zinc-900'
                          : mark.anchor_stale
                            ? 'bg-amber-100 text-amber-900 border-amber-400'
                            : 'bg-white/95 text-zinc-800 border-zinc-300'
                      }`}
                      style={{
                        left: `${Math.max(4, first.left * scale - 24)}px`,
                        top: `${Math.max(10, first.top * scale)}px`,
                      }}
                    >
                      #{mark.mark_no}
                    </button>
                  </div>
                )
              })}

              {/* Active region box drag preview */}
              {dragBox && dragBox.page === pageNum && (
                <div
                  className="pointer-events-none absolute border-2 border-dashed border-zinc-800 bg-zinc-900/10 rounded-xs z-20"
                  style={{
                    left: `${Math.min(dragBox.startX, dragBox.curX)}px`,
                    top: `${Math.min(dragBox.startY, dragBox.curY)}px`,
                    width: `${Math.abs(dragBox.curX - dragBox.startX)}px`,
                    height: `${Math.abs(dragBox.curY - dragBox.startY)}px`,
                  }}
                />
              )}
            </div>
          )
        })}
      </div>

      {/* Minimalist Floating Selection Popover */}
      {floating && (
        <div
          className="fixed z-40 flex items-center gap-1.5 bg-zinc-900 dark:bg-zinc-800 text-zinc-100 px-2.5 py-1.5 rounded-full shadow-xl border border-zinc-700/80 text-[13px]"
          style={{ left: `${floating.x}px`, top: `${floating.y}px` }}
          onMouseDown={(e) => e.preventDefault()}
        >
          <span
            className="inline-flex items-center gap-1.5 pr-2 border-r border-zinc-700 max-w-[165px]"
            title={floating.context.confidence_reason}
          >
            <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${PRECISION_META[floating.context.confidence].dot}`} />
            <span className="text-zinc-300 shrink-0">{PRECISION_META[floating.context.confidence].label}</span>
            <span className="text-zinc-400 font-mono truncate">
              {floating.context.file}:{floating.context.start_line}-{floating.context.end_line}
            </span>
          </span>
          <button
            onClick={() => {
              onRequestMark({
                source: 'pdf',
                file: floating.context.file,
                start_line: floating.context.start_line,
                end_line: floating.context.end_line,
                block_id: floating.context.block_id,
                selected_text: floating.context.selected_text,
                raw_tex: floating.context.raw_tex,
                pdf_boxes: floating.pdfBoxes,
                confidence: floating.context.confidence,
                confidence_reason: floating.context.confidence_reason,
                anchorX: floating.x,
                anchorY: floating.y + 38,
              })
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-zinc-100 text-zinc-900 hover:bg-white font-medium"
            title="暂存为批注，稍后批量发给 Agent"
          >
            <BookmarkPlus className="w-3 h-3" />
            <span>Mark</span>
          </button>
          <button
            onClick={() => {
              onSelectForAgent(floating.context, 'edit')
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-100 font-medium"
          >
            <Sparkles className="w-3 h-3" />
            <span>@Agent</span>
          </button>
          <button
            onClick={() => {
              onSelectForAgent(floating.context, 'ask')
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-200"
          >
            <MessageSquare className="w-3 h-3" />
            <span>提问</span>
          </button>
          <button
            onClick={() => {
              onLockMcpSelection(floating.context)
              setFloating(null)
            }}
            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-200"
            title="锁定为外部 T3 Code MCP 选区"
          >
            <Lock className="w-3 h-3 text-emerald-400" />
            <span>MCP</span>
          </button>
          {floating.context.block_id && (
            <button
              onClick={() => {
                onJumpToBlock(floating.context.block_id)
                setFloating(null)
              }}
              className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-full hover:bg-zinc-700 text-zinc-300"
              title="定位到中间译文对应段落"
            >
              <ArrowRight className="w-3 h-3" />
            </button>
          )}
        </div>
      )}
    </div>
  )
})
