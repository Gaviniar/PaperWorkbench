import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { Check, ChevronDown } from 'lucide-react'
import { useState, type ReactNode } from 'react'

export interface SelectOption {
  value: string
  label: string
  description?: string
  dotClass?: string
  disabled?: boolean
}

interface SelectMenuProps {
  value: string
  options: SelectOption[]
  onChange: (val: string) => void
  animated?: boolean
  searchable?: boolean
  leading?: ReactNode
  placeholder?: string
  title?: string
  align?: 'start' | 'center' | 'end'
  side?: 'top' | 'bottom'
  className?: string
  maxLabelWidth?: string
}

export function SelectMenu({
  value,
  options,
  onChange,
  leading,
  animated = false,
  searchable = false,
  placeholder = '选择...',
  title,
  align = 'start',
  side = 'bottom',
  className = '',
  maxLabelWidth = 'max-w-[140px]',
}: SelectMenuProps) {
  const [query, setQuery] = useState('')
  const search = searchable && options.length > 6
  const visible = search && query.trim()
    ? options.filter((opt) => `${opt.label} ${opt.value}`.toLowerCase().includes(query.trim().toLowerCase()))
    : options
  const active = options.find((o) => o.value === value)

  return (
    <DropdownMenu.Root onOpenChange={(open) => { if (!open) setQuery('') }}>
      <DropdownMenu.Trigger asChild>
        <button
          type="button"
          title={title}
          data-picker={animated || undefined}
          className={`pw-titlebar-no-drag inline-flex items-center gap-1.5 h-[34px] rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-3 text-sm font-medium text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--pw-ring)] ${className}`}
        >
          {leading}
          {active?.dotClass && <span className={`w-2 h-2 rounded-full shrink-0 ${active.dotClass}`} />}
          <span key={animated ? value : undefined} title={active?.label} className={`truncate ${maxLabelWidth}`}>{active?.label ?? placeholder}</span>
          <ChevronDown className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
        </button>
      </DropdownMenu.Trigger>

      <DropdownMenu.Portal>
        <DropdownMenu.Content
          align={align}
          side={side}
          sideOffset={6}
          collisionPadding={10}
          data-picker={animated || undefined}
          style={{ maxHeight: 'min(360px, 50vh, var(--radix-dropdown-menu-content-available-height))', overflowY: 'auto', overscrollBehavior: 'contain' }}
          className="z-50 min-w-[170px] max-w-[280px] rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] p-1 shadow-lg text-[var(--pw-text-primary)]"
        >
          {search && (
            <div className="sticky top-0 z-10 bg-[var(--pw-bg-elevated)] p-1">
              <input
                aria-label="搜索模型" placeholder="搜索模型" value={query}
                className="w-full rounded-md border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-2 py-1.5 text-sm"
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Escape') return
                  e.stopPropagation()
                  if (e.key === 'ArrowDown') e.currentTarget.closest('[role=menu]')?.querySelector<HTMLElement>('[role=menuitem]')?.focus()
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing && visible.length === 1 && !visible[0].disabled)
                    e.currentTarget.closest('[role=menu]')?.querySelector<HTMLElement>('[role=menuitem]')?.click()
                }}
              />
              {!visible.length && <p className="p-2 text-xs">未找到模型</p>}
            </div>
          )}
          {visible.map((opt) => {
            const selected = opt.value === value
            return (
              <DropdownMenu.Item
                key={opt.value}
                disabled={opt.disabled}
                data-selected={selected || undefined}
                onSelect={() => onChange(opt.value)}
                className="flex items-start justify-between gap-2 rounded-lg px-2.5 py-2 text-sm outline-none cursor-pointer data-[highlighted]:bg-[var(--pw-bg-hover)] data-[disabled]:opacity-40 data-[disabled]:cursor-not-allowed"
              >
                <div className="flex items-start gap-2 min-w-0">
                  {opt.dotClass && (
                    <span className={`w-2 h-2 rounded-full mt-1.5 shrink-0 ${opt.dotClass}`} />
                  )}
                  <div className="min-w-0">
                    <div className="break-words font-medium text-[var(--pw-text-primary)]">{opt.label}</div>
                    {opt.description && (
                      <div className="truncate text-[12.5px] text-[var(--pw-text-muted)] mt-0.5">
                        {opt.description}
                      </div>
                    )}
                  </div>
                </div>
                {selected && <Check className="w-4 h-4 text-[var(--pw-text-primary)] shrink-0 mt-0.5" />}
              </DropdownMenu.Item>
            )
          })}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  )
}
