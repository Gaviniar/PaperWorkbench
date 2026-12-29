/** Keyboard shortcut parsing, matching, and interactive chord recording. */

function normalizeKeyName(key: string): string {
  if (key === ' ') return 'Space'
  if (key.length === 1) return key.toUpperCase()
  const aliases: Record<string, string> = {
    Control: 'Ctrl',
    Meta: 'Ctrl',
    Escape: 'Esc',
    ArrowUp: 'Up',
    ArrowDown: 'Down',
  }
  return aliases[key] || key
}

export function formatKeyEventToShortcut(e: KeyboardEvent): string | null {
  if (['Control', 'Shift', 'Alt', 'Meta'].includes(e.key)) {
    return null
  }
  const parts: string[] = []
  if (e.ctrlKey || e.metaKey) parts.push('Ctrl')
  if (e.altKey) parts.push('Alt')
  if (e.shiftKey) parts.push('Shift')
  parts.push(normalizeKeyName(e.key))
  return parts.join('+')
}

export function matchesShortcut(e: KeyboardEvent, shortcut?: string): boolean {
  if (!shortcut) return false
  const expected = shortcut
    .split('+')
    .map((p) => p.trim())
    .filter(Boolean)
  if (!expected.length) return false

  const needCtrl = expected.some((p) => p.toLowerCase() === 'ctrl' || p.toLowerCase() === 'cmd')
  const needAlt = expected.some((p) => p.toLowerCase() === 'alt')
  const needShift = expected.some((p) => p.toLowerCase() === 'shift')
  const mainKey = expected.find(
    (p) => !['ctrl', 'cmd', 'alt', 'shift'].includes(p.toLowerCase()),
  )
  if (!mainKey) return false

  if (Boolean(e.ctrlKey || e.metaKey) !== needCtrl) return false
  if (Boolean(e.altKey) !== needAlt) return false
  if (Boolean(e.shiftKey) !== needShift) return false

  return normalizeKeyName(e.key).toLowerCase() === normalizeKeyName(mainKey).toLowerCase()
}
