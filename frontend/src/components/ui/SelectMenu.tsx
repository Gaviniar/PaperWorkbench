import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { Check, ChevronDown } from 'lucide-react'
import type { ReactNode } from 'react'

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
  placeholder = '选择...',
  title,
  align = 'start',
  side = 'bottom',
  className = '',
  maxLabelWidth = 'max-w-[140px]',
}: SelectMenuProps) {
  const active = options.find((o) => o.value === value)

  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <button
          type="button"
          title={title}
          className={`pw-titlebar-no-drag inline-flex items-center gap-1.5 h-[34px] rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] px-3 text-sm font-medium text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--pw-ring)] ${className}`}
        >
          {leading}
          {active?.dotClass && <span className={`w-2 h-2 rounded-full shrink-0 ${active.dotClass}`} />}
          <span className={`truncate ${maxLabelWidth}`}>{active?.label ?? placeholder}</span>
          <ChevronDown className="w-4 h-4 text-[var(--pw-text-muted)] shrink-0" />
        </button>
      </DropdownMenu.Trigger>

      <DropdownMenu.Portal>
        <DropdownMenu.Content
          align={align}
          side={side}
          sideOffset={6}
          className="z-50 min-w-[170px] max-w-[280px] rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] p-1 shadow-lg text-[var(--pw-text-primary)]"
        >
          {options.map((opt) => {
            const selected = opt.value === value
            return (
              <DropdownMenu.Item
                key={opt.value}
                disabled={opt.disabled}
                onSelect={() => onChange(opt.value)}
                className="flex items-start justify-between gap-2 rounded-lg px-2.5 py-2 text-sm outline-none cursor-pointer data-[highlighted]:bg-[var(--pw-bg-hover)] data-[disabled]:opacity-40 data-[disabled]:cursor-not-allowed"
              >
                <div className="flex items-start gap-2 min-w-0">
                  {opt.dotClass && (
                    <span className={`w-2 h-2 rounded-full mt-1.5 shrink-0 ${opt.dotClass}`} />
                  )}
                  <div className="min-w-0">
                    <div className="truncate font-medium text-[var(--pw-text-primary)]">{opt.label}</div>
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
