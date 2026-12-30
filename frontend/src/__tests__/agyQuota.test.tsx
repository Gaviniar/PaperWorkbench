import { render, screen } from '@testing-library/react'
import { expect, test } from 'vitest'
import { AgyQuotaDetails, agyQuotaPill } from '../components/AgyQuota'
import type { ProviderQuota } from '../types'

test('agy shows remaining quotas across model families and selects the active model', () => {
  const quota = { windows: [
    { group: 'Gemini Models', label: '每周', used_percent: 27.4, window_mins: 0 },
    { group: 'Claude and GPT models', label: '5 小时', used_percent: 95, window_mins: 0 },
  ] } as ProviderQuota
  const view = render(<AgyQuotaDetails quota={quota} />)
  expect(screen.getByText('每周 · 剩余 72.6%')).toBeTruthy()
  expect(screen.getByText('5 小时 · 剩余 5.0%')).toBeTruthy()
  expect(agyQuotaPill(quota, 'gemini-4').level).toBe('normal')
  expect(agyQuotaPill(quota, 'Claude').level).toBe('danger')
  expect(agyQuotaPill(quota, 'GPT').text).toContain('5%')
  expect(agyQuotaPill(quota, 'other').text).toBe('查看分组配额')
  view.unmount()
})
