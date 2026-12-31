/** Native Electron / Web Notification dispatcher + Web Audio API synthesized soft chimes. */
import type { NotificationsSettings } from '../types'

let sharedAudioCtx: AudioContext | null = null

function getAudioContext(): AudioContext | null {
  if (typeof window === 'undefined') return null
  const Ctx = window.AudioContext || (window as any).webkitAudioContext
  if (!Ctx) return null
  if (!sharedAudioCtx) {
    sharedAudioCtx = new Ctx()
  }
  if (sharedAudioCtx.state === 'suspended') {
    sharedAudioCtx.resume().catch(() => {})
  }
  return sharedAudioCtx
}

/** Synthesize a gentle, restrained completion or error cue with zero external audio assets. */
export function playNotificationSound(
  kind: 'success' | 'error',
  tone: 'chime' | 'soft' | 'bell' = 'chime',
  volume = 0.45,
): void {
  const ctx = getAudioContext()
  if (!ctx) return
  const gainLevel = Math.max(0.02, Math.min(0.65, volume * 0.35))
  const now = ctx.currentTime

  const playNote = (
    freq: number,
    startOffset: number,
    duration: number,
    oscType: OscillatorType,
    volScale = 1.0,
  ) => {
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.type = oscType
    osc.frequency.setValueAtTime(freq, now + startOffset)
    gain.gain.setValueAtTime(0.0001, now + startOffset)
    gain.gain.exponentialRampToValueAtTime(gainLevel * volScale, now + startOffset + 0.018)
    gain.gain.exponentialRampToValueAtTime(0.0001, now + startOffset + duration)
    osc.connect(gain)
    gain.connect(ctx.destination)
    osc.start(now + startOffset)
    osc.stop(now + startOffset + duration + 0.02)
  }

  if (kind === 'error') {
    // Subtle descending minor interval for error awareness without harshness
    playNote(370, 0, 0.18, 'triangle', 0.9)
    playNote(277.18, 0.13, 0.28, 'sine', 0.85)
    return
  }

  if (tone === 'soft') {
    playNote(523.25, 0, 0.24, 'sine', 0.8)
    playNote(659.25, 0.09, 0.32, 'sine', 0.65)
  } else if (tone === 'bell') {
    playNote(880, 0, 0.36, 'sine', 0.75)
    playNote(1318.5, 0.06, 0.42, 'sine', 0.45)
  } else {
    // Default 'chime': restrained Codex-like ascending harmonic pair
    playNote(587.33, 0, 0.22, 'sine', 0.85)
    playNote(880.0, 0.1, 0.34, 'sine', 0.72)
  }
}

export async function dispatchTaskNotification(opts: {
  settings?: NotificationsSettings | null
  event: 'permission' | 'agent_done' | 'mcp_diff' | 'error' | 'test'
  title: string
  body: string
  action?: 'diff' | 'agent'
  turnId?: string
  onBrowserClick?: () => void
}): Promise<{ toasted: boolean; sounded: boolean; reason?: string }> {
  const cfg: NotificationsSettings = opts.settings || {
    trigger_mode: 'unfocused',
    notify_agent_done: true,
    notify_mcp_diff: true,
    notify_errors: true,
    sound_enabled: true,
    sound_volume: 0.45,
    sound_tone: 'chime',
  }

  const approval = opts.event === 'permission'
  if (approval && cfg.notify_permission === false) {
    return { toasted: false, sounded: false, reason: 'event_disabled' }
  }
  const isTest = opts.event === 'test'
  if (!isTest) {
    if (opts.event === 'agent_done' && !cfg.notify_agent_done) {
      return { toasted: false, sounded: false, reason: 'event_disabled' }
    }
    if (opts.event === 'mcp_diff' && !cfg.notify_mcp_diff) {
      return { toasted: false, sounded: false, reason: 'event_disabled' }
    }
    if (opts.event === 'error' && !cfg.notify_errors) {
      return { toasted: false, sounded: false, reason: 'event_disabled' }
    }
  }

  let focused = true
  if (window.paperDesktop?.isWindowFocused) {
    try {
      focused = await window.paperDesktop.isWindowFocused()
    } catch {
      focused = document.hasFocus()
    }
  } else {
    focused = document.visibilityState === 'visible' && document.hasFocus()
  }

  const shouldToast =
    isTest ||
    (approval && cfg.trigger_mode !== 'off') ||
    cfg.trigger_mode === 'always' ||
    (cfg.trigger_mode === 'unfocused' && !focused)

  const shouldSound =
    cfg.sound_enabled &&
    (isTest || approval || cfg.trigger_mode !== 'unfocused' || !focused)

  let sounded = false
  if (shouldSound) {
    try {
      playNotificationSound(
        opts.event === 'error' ? 'error' : 'success',
        cfg.sound_tone,
        cfg.sound_volume,
      )
      sounded = true
    } catch {
      // ignore autoplay block
    }
  }

  let toasted = false
  let reason = ''
  if (shouldToast) {
    if (window.paperDesktop?.showNotification) {
      const res = await window.paperDesktop.showNotification({
        title: opts.title,
        body: opts.body,
        silent: true, // Web Audio handles chime cleanly without OS double-beep
        flashFrame: !focused,
        action: opts.action || 'agent',
        turnId: opts.turnId || '',
      })
      toasted = Boolean(res?.ok)
      reason = res?.reason || ''
    } else if (typeof Notification !== 'undefined') {
      try {
        let perm = Notification.permission
        if (perm === 'default') {
          perm = await Notification.requestPermission()
        }
        if (perm === 'granted') {
          const n = new Notification(opts.title, { body: opts.body, silent: true })
          n.onclick = () => {
            window.focus()
            opts.onBrowserClick?.()
          }
          toasted = true
        } else {
          reason = 'permission_denied'
        }
      } catch (err) {
        reason = String(err)
      }
    }
  }

  return { toasted, sounded, reason }
}
