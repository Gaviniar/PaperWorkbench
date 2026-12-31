import { _electron as electron, expect, test } from '@playwright/test'
import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')
const work = process.env.PW_TEST_ROOT || repo
const desktop = path.join(repo, 'desktop')
const exe = path.join(desktop, 'node_modules/electron/dist/electron.exe')
const python = process.env.PW_TEST_PYTHON || path.join(repo, 'backend/.venv/Scripts/python.exe')

test('desktop upgrade keeps drafts and routes ACP approvals through the running turn', async ({ request }) => {
  test.skip(process.platform !== 'win32', 'Windows desktop')
  test.setTimeout(145000)
  const socket = net.createServer()
  await new Promise<void>((resolve) => socket.listen(0, '127.0.0.1', resolve))
  const addr = socket.address()
  if (!addr || typeof addr === 'string') throw Error('port')
  await new Promise<void>((resolve) => socket.close(() => resolve()))
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-approval-'))
  const base = 'http://127.0.0.1:' + addr.port
  const profile = path.join(home, 'profile')
  const paper = path.join(home, 'paper')
  const marker = path.join(home, 'legacy')
  fs.mkdirSync(paper)
  fs.mkdirSync(profile)
  fs.writeFileSync(path.join(profile, 'settings.json'), JSON.stringify({ updates: { auto_check_on_startup: false } }))
  const original = '\\documentclass{article}\n\\begin{document}Test\\end{document}\n'
  fs.writeFileSync(path.join(paper, 'main.tex'), original)
  const env: NodeJS.ProcessEnv = {
    ...process.env, HOME: home, USERPROFILE: home, APPDATA: home, LOCALAPPDATA: home,
    PW_TEST_PROFILE: '1', PW_PORT: String(addr.port), PAPER_WORKBENCH_HOME: profile, PW_DEV: '0',
  }
  delete env.ELECTRON_RUN_AS_NODE
  const server = spawn(python, [path.join(work, 'backend/tests/approval_server.py')], { cwd: home, env })
  let log = ''
  server.stdout.on('data', chunk => log += chunk)
  server.stderr.on('data', chunk => log += chunk)
  const launch = () => electron.launch({ executablePath: exe, env, args: [
    '--user-data-dir=' + path.join(home, 'chromium'), desktop,
  ] })
  try {
    await expect.poll(async () => (await request.get(base + '/api/health').catch(() => null))?.status(),
      { timeout: 20000 }).toBe(200)
    const response = await request.post(base + '/api/project/open', { data: { root_dir: paper } })
    expect(response.ok()).toBe(true)
    const app = await launch()
    try {
      const page = await app.firstWindow()
      const input = page.getByTestId('agent-composer')
      await expect(input).toBeEnabled({ timeout: 18000 })
      await input.fill('草稿保留')
      await page.waitForTimeout(800)
      fs.writeFileSync(marker, '')
      await page.goto(base + '/')
      await expect(page.getByText('Legacy cached desktop')).toBeVisible()
      await page.evaluate(() => localStorage.setItem('upgrade', 'keep'))
    } finally {
      await app.close()
    }
    fs.unlinkSync(marker)
    const next = await launch()
    try {
      const page = await next.firstWindow()
      await next.evaluate(({ Notification }) => {
        ;(globalThis as any).notices = []
        Notification.isSupported = () => true
        Notification.prototype.show = function () { (globalThis as any).notices.push([this.title, this.body]) }
      })
      const input = page.getByTestId('agent-composer')
      await expect(input).toHaveValue('草稿保留', { timeout: 15000 })
      expect(await page.evaluate(() => localStorage.getItem('upgrade'))).toBe('keep')
      expect(new URL(page.url()).searchParams.has('pw_launch')).toBe(true)
      expect((await request.get(base)).headers()['cache-control']).toContain('no-store')
      const picker = page.getByTitle('切换实时模型')
      await expect(page.getByTitle('切换 Agent Provider')).toContainText('Codex')
      await page.getByTitle('切换 Agent Provider').click()
      await page.getByRole('menuitem', { name: /Antigravity/ }).click()
      await expect(picker).toContainText('Gemini Neon')
      await picker.click()
      const menu = page.getByRole('menu')
      expect((await menu.boundingBox())!.height).toBeLessThanOrEqual(362)
      await page.getByLabel('搜索模型').fill('Carbon')
      await page.getByRole('menuitem', { name: 'Gemini Carbon (High)' }).click()
      await expect(picker).toContainText('Gemini Carbon (High)')
      await expect(page.getByTitle('模型推理强度（随当前模型动态适配）')).toHaveCount(0)
      await expect(page.getByTitle(/切换权限审批策略/)).toBeVisible()
      const card = page.getByTestId('permission-approval-card')
      const submit = async (text: string) => {
        await input.fill(text)
        await input.press('Enter')
        await expect(card).toContainText('等待授权', { timeout: 10000 })
        await expect(card).toContainText('Get-ChildItem')
        await expect(card.getByText('允许一次')).toBeInViewport({ ratio: 1 })
      }
      await submit('List project files')
      await expect.poll(() => next.evaluate(() => (globalThis as any).notices
        .filter(([title]: string[]) => title.includes('等待授权')).length)).toBe(1)
      expect(JSON.stringify(await next.evaluate(() => (globalThis as any).notices))).not.toContain('Get-ChildItem')
      await card.getByText('允许一次').click()
      await expect(page.getByText('Granted gemini-4-carbon-high', { exact: true }).first()).toBeVisible()
      await submit('Deny access')
      await card.getByText('拒绝', { exact: true }).click()
      await expect(page.getByText(/用户拒绝了该操作/).first()).toBeVisible()
      await submit('Let approval expire')
      await expect(card).toBeHidden({ timeout: 12000 })
      await expect(page.getByText(/权限审批超时/).first()).toBeVisible()
      await expect(page.getByText('已完成。', { exact: true })).toHaveCount(0)
      await submit('Reconnect while waiting')
      const alerts = () => next.evaluate(() => (globalThis as any).notices
        .filter(([title]: string[]) => title.includes('等待授权')).length)
      await expect.poll(alerts).toBe(4)
      await page.reload()
      await expect(card).toBeVisible()
      await expect(picker).toContainText('Gemini Carbon (High)')
      await card.getByText('允许一次').click()
      await expect.poll(async () => (await (await request.get(base + '/api/turns/active')).json()).has_running, { timeout: 20000 }).toBe(false)
      await expect(card).toBeHidden()
      await expect(page.getByText('Reconnect while waiting', { exact: true })).toBeVisible()
      await expect(page.getByText('Granted gemini-4-carbon-high', { exact: true })).toHaveCount(2)
      const executed = () => fs.readFileSync(path.join(home, 'executed.txt'), 'utf8').trim().split(/\r?\n/)
      expect(await alerts()).toBe(4)
      expect(executed()).toEqual(['gemini-4-carbon-high', 'gemini-4-carbon-high'])
      await submit('Cancel the request')
      const before = await (await request.get(base + '/api/turns/active')).json()
      const pending = before.pending_permissions[0]
      await page.getByTitle('停止执行（若已有修改将保留为局部 Diff）').click()
      await expect(card).toBeHidden()
      const late = await request.post(base + '/api/turns/permission', {
        data: { request_id: pending.request_id, turn_id: pending.turn_id, decision: 'allow_once' },
      })
      expect((await late.json()).ok).toBe(false)
      expect(executed()).toHaveLength(2)
      await expect.poll(async () => (await (await request.get(base + '/api/turns/active')).json()).has_running, { timeout: 20000 }).toBe(false)
      const policy = page.getByTitle(/切换权限审批策略/)
      await next.evaluate(({ dialog }) => {
        let count = 0
        dialog.showMessageBox = (async (_window: unknown, opts: any) => {
          if (opts.defaultId !== 0 || !opts.detail.includes('重启后仍生效')) throw Error('unsafe dialog')
          return { response: count++ === 0 ? 0 : 1 }
        }) as any
      })
      for (const expected of ['智能审批', 'Full access']) {
        await policy.click()
        await page.getByRole('menuitem', { name: /Full access/ }).click()
        await expect(policy).toContainText(expected)
      }
      await page.waitForTimeout(450)
      expect(fs.readFileSync(path.join(paper, 'main.tex'), 'utf8')).toBe(original)
    } finally {
      await next.close()
    }
    const resumed = await launch()
    try {
      const page = await resumed.firstWindow()
      const policy = page.getByTitle(/切换权限审批策略/)
      const input = page.getByTestId('agent-composer')
      await expect(policy).toContainText('Full access', { timeout: 15000 })
      await expect(page.getByTitle('切换 Agent Provider')).toContainText('Antigravity')
      await expect(page.getByTitle('切换实时模型')).toContainText('Gemini Carbon (High)')
      fs.writeFileSync(path.join(home, 'stream'), '')
      await input.fill('Test streaming response')
      await input.press('Enter')
      const list = page.getByTestId('agent-timeline')
      const bottom = () => list.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
      await expect(list).toContainText('Streaming line 22', { timeout: 18000 })
      await expect.poll(bottom).toBeLessThan(5)
      await list.hover()
      await page.mouse.wheel(0, -380)
      const resume = page.getByRole('button', { name: '回到最新' })
      await expect(resume).toBeVisible()
      await page.waitForTimeout(240)
      const position = await list.evaluate(el => el.scrollTop)
      await expect(list).toContainText('Streaming line 52')
      expect(Math.abs(await list.evaluate(el => el.scrollTop) - position)).toBeLessThan(4)
      await resume.click()
      await expect(list).toContainText('Streaming line 64')
      await expect.poll(bottom).toBeLessThan(5)
      await expect(page.getByTitle(/停止执行/)).toHaveCount(0)
      await expect(page.getByTestId('permission-approval-card')).toBeHidden()
      const listing = path.join(home, 'listing')
      // Under true Full access: parallel web search + downloading reference PDF into .paper-workbench/reference_papers succeeds!
      fs.writeFileSync(listing, 'download_ref')
      await input.fill('Search and download reference paper')
      await input.press('Enter')
      await expect(list).toContainText('Downloaded Ref2025.pdf', { timeout: 15000 })
      await expect(page.getByTitle(/停止执行/)).toHaveCount(0)
      expect(fs.readFileSync(path.join(paper, '.paper-workbench', 'reference_papers', 'Ref2025.pdf'), 'utf8')).toContain('PDF-REF-OK')
      fs.writeFileSync(listing, 'list')
      await input.fill('Check project directories')
      await input.press('Enter')
      await expect(list).toContainText('Listed three directories', { timeout: 15000 })
      await expect(page.getByTitle(/停止执行/)).toHaveCount(0)
      // Switch back to Smart Approval (workspace-auto): manuscript protection blocks Set-Content on original main.tex,
      // recovers automatically even after pre-tool preamble + cascade-cancelled web search, and preserves main.tex!
      await policy.click()
      await page.getByRole('menuitem', { name: /智能审批/ }).click()
      await expect(policy).toContainText('智能审批')
      expect(fs.readdirSync(path.join(profile, 'agent-access'))).toHaveLength(0)
      fs.writeFileSync(listing, 'deny')
      await input.fill('Test protected original recovery')
      await input.press('Enter')
      await expect(list).toContainText('Recovered in staging', { timeout: 15000 })
      await expect(page.getByTitle(/停止执行/)).toHaveCount(0)
      await expect(list).not.toContainText('hard_redline_orig_root')
      expect(fs.readFileSync(path.join(paper, 'main.tex'), 'utf8')).toBe(original)
      fs.writeFileSync(listing, 'list')
      await input.fill('Check with approval')
      await input.press('Enter')
      const approval = page.getByTestId('permission-approval-card')
      await expect(approval).toContainText('仅读取论文目录')
      await approval.getByText('允许一次').click()
      await expect(page.getByText('Listed three directories', { exact: true })).toHaveCount(2, { timeout: 15000 })
      await expect(page.getByTitle(/停止执行/)).toHaveCount(0)
      expect(fs.readFileSync(path.join(paper, 'main.tex'), 'utf8')).toBe(original)
      await page.reload()
      await expect(page.getByTitle('切换实时模型')).toContainText('Gemini Carbon (High)')
      await expect(policy).toContainText('智能审批')
      await page.getByTitle('新任务短会话').first().click()
      await expect(policy).toContainText('智能审批')
    } finally {
      await resumed.close()
    }
  } catch (error) {
    console.error(log.slice(-1600))
    throw error
  } finally {
    if (server.pid && server.exitCode === null) spawnSync('taskkill.exe', ['/PID', String(server.pid), '/T', '/F'])
    fs.rmSync(home, { recursive: true, force: true, maxRetries: 12, retryDelay: 150 })
  }
})
