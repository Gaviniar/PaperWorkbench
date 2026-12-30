import type { ProviderQuota, QuotaWindow } from '../types'
import { formatResetCountdown } from '../utils/tokens'

function windowsOf(quota: ProviderQuota) {
  return quota.windows?.length ? quota.windows
    : [quota.primary, quota.secondary].filter((w): w is QuotaWindow => !!w)
}

export function agyQuotaPill(quota: ProviderQuota, model: string) {
  const windows = windowsOf(quota)
  if (!windows.length) return { text: '未获取配额', level: 'normal' as const }
  const family = model.match(/gemini|claude|gpt/i)?.[0].toLowerCase()
  const active = windows.filter(w => !w.group || (family && w.group.toLowerCase().includes(family)))
  if (!active.length) return { text: '查看分组配额', level: 'normal' as const }
  const used = Math.max(...active.map(w => w.used_percent))
  const level = used >= 95 ? 'danger' as const : used >= 80 ? 'warn' as const : 'normal' as const
  return { text: '剩余 ' + active.map(w => w.label + ' ' + (100 - w.used_percent).toFixed(0) + '%').join(' · '), level }
}

export function AgyQuotaDetails({ quota }: { quota: ProviderQuota }) {
  const groups = new Map<string, QuotaWindow[]>()
  for (const w of windowsOf(quota)) {
    const name = w.group || 'Antigravity'
    if (!groups.has(name)) groups.set(name, [])
    groups.get(name)!.push(w)
  }
  if (!groups.size) return <span>{quota.error || '暂无配额数据，请刷新。'}</span>
  return (
    <div className="space-y-3 text-[12.5px]">
      {[...groups].map(([name, windows]) => (
        <div key={name} className="space-y-1.5">
          <div className="font-medium text-[var(--pw-text-primary)]">{name}</div>
          {windows.map((w, i) => {
            const remaining = Math.max(0, Math.min(100, 100 - w.used_percent))
            const color = remaining <= 5 ? 'bg-rose-500' : remaining <= 20 ? 'bg-amber-500' : 'bg-emerald-500'
            const countdown = formatResetCountdown(w.resets_at)
            return (
              <div key={i} className="space-y-1">
                <div className="flex flex-wrap justify-between gap-x-2 text-[var(--pw-text-secondary)]">
                  <span>{w.label} · 剩余 {remaining.toFixed(1)}%</span>
                  {countdown && <span title={new Date(w.resets_at! * 1000).toLocaleString()}>
                    {countdown === '即将重置' ? countdown : countdown + ' 后重置'}
                  </span>}
                </div>
                <div className="h-1.5 rounded-full bg-[var(--pw-bg-subtle)] overflow-hidden">
                  <div className={`h-full rounded-full ${color}`} style={{ width: remaining + '%' }} />
                </div>
              </div>
            )
          })}
        </div>
      ))}
    </div>
  )
}
