/** Lightweight local token estimation and quota reset countdown formatters. */

export function estimateTokens(text: string | undefined | null): number {
  if (!text) return 0
  let cjk = 0
  let other = 0
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if ((code >= 0x4e00 && code <= 0x9fff) || (code >= 0x3000 && code <= 0x30ff)) {
      cjk++
    } else {
      other++
    }
  }
  return Math.ceil(cjk / 1.4 + other / 4.0)
}

export function formatCompactTokens(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(tokens >= 10_000 ? 0 : 1)}k`
  return String(tokens)
}

export function formatResetCountdown(resetsAtSec?: number | null): string {
  if (!resetsAtSec) return ''
  const nowSec = Math.floor(Date.now() / 1000)
  const diff = resetsAtSec - nowSec
  if (diff <= 0) return '即将重置'
  const mins = Math.floor(diff / 60)
  const hours = Math.floor(mins / 60)
  const days = Math.floor(hours / 24)
  if (days >= 1) {
    const remH = hours % 24
    return remH > 0 ? `${days}d${remH}h` : `${days}d`
  }
  if (hours >= 1) {
    const remM = mins % 60
    return remM > 0 ? `${hours}h${remM}m` : `${hours}h`
  }
  return `${Math.max(1, mins)}m`
}
