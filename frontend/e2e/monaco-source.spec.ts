import { expect, test } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const REPO_ROOT = process.env.PW_TEST_ROOT || path.resolve(__dirname, '../..')
const FRONTEND_DIR = path.join(REPO_ROOT, 'frontend')
const BACKEND_DIR = path.join(REPO_ROOT, 'backend')
const PYTHON_BIN =
  process.platform === 'win32'
    ? path.join(BACKEND_DIR, '.venv', 'Scripts', 'python.exe')
    : path.join(BACKEND_DIR, '.venv', 'bin', 'python')

const MAIN_TEX = [
  '\\documentclass{article}',
  '\\title{Main Paper Title For E2E}',
  '\\begin{document}',
  '\\maketitle',
  '\\input{sections/intro}',
  '\\input{sections/method}',
  '\\end{document}',
  '',
].join('\n')

const INTRO_TEX = [
  '\\section{Introduction}',
  'Intro section baseline content ALPHA.',
  'Second line of intro for verification.',
  '',
].join('\n')

const METHOD_TEX = [
  '\\section{Method}',
  'Method section baseline content BETA.',
  'Second line of method for verification.',
  '',
].join('\n')

function getFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address()
      if (!addr || typeof addr === 'string') {
        srv.close()
        reject(new Error('Failed to allocate ephemeral port'))
        return
      }
      const port = addr.port
      srv.close(() => resolve(port))
    })
  })
}

async function waitForServer(baseUrl: string, timeoutMs = 30_000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  let lastErr: unknown = null
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${baseUrl}/api/project`)
      if (res.ok) return
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, 250))
  }
  throw new Error(`Backend server did not become ready at ${baseUrl}: ${String(lastErr)}`)
}

test.describe.serial('Real Chromium + Real Local Monaco Editor E2E Regressions', () => {
  let tmpRoot = ''
  let paperDir = ''
  let baseUrl = ''
  let serverProc: ChildProcess | null = null
  let serverLogs = ''

  test.beforeAll(async () => {
    const distIndex = path.join(FRONTEND_DIR, 'dist', 'index.html')
    if (!fs.existsSync(distIndex)) {
      throw new Error(`Built frontend not found at ${distIndex}. Run "npm run build" first.`)
    }

    tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-monaco-e2e-'))
    const tmpHome = path.join(tmpRoot, 'home')
    paperDir = path.join(tmpRoot, 'paper')
    fs.mkdirSync(tmpHome, { recursive: true })
    fs.mkdirSync(path.join(paperDir, 'sections'), { recursive: true })
    fs.writeFileSync(path.join(paperDir, 'main.tex'), MAIN_TEX, 'utf-8')
    fs.writeFileSync(path.join(paperDir, 'sections', 'intro.tex'), INTRO_TEX, 'utf-8')
    fs.writeFileSync(path.join(paperDir, 'sections', 'method.tex'), METHOD_TEX, 'utf-8')

    const port = await getFreePort()
    baseUrl = `http://127.0.0.1:${port}`

    serverProc = spawn(
      process.env.PW_TEST_PYTHON || PYTHON_BIN,
      ['-m', 'uvicorn', 'app.main:app', '--app-dir', BACKEND_DIR, '--host', '127.0.0.1', '--port', String(port)],
      {
        cwd: tmpHome,
        env: {
          ...process.env,
          PW_PORT: String(port),
          USERPROFILE: tmpHome,
          HOME: tmpHome,
          PAPER_WORKBENCH_HOME: path.join(tmpHome, '.paper-workbench'),
          PW_TEST_PROFILE: '1',
          PYTHONUNBUFFERED: '1',
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    )
    serverProc.stdout?.on('data', (chunk) => {
      serverLogs += chunk.toString()
    })
    serverProc.stderr?.on('data', (chunk) => {
      serverLogs += chunk.toString()
    })

    await waitForServer(baseUrl)

    // Open isolated temp paper project in backend
    const openRes = await fetch(`${baseUrl}/api/project/open`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ root_dir: paperDir }),
    })
    if (!openRes.ok) {
      throw new Error(`Failed to open temp project: ${openRes.status} ${await openRes.text()}\n${serverLogs}`)
    }
  })

  test.afterAll(async () => {
    if (serverProc && !serverProc.killed) {
      serverProc.kill('SIGTERM')
      await new Promise((r) => setTimeout(r, 600))
      if (!serverProc.killed) {
        serverProc.kill('SIGKILL')
      }
    }
    if (tmpRoot && fs.existsSync(tmpRoot)) {
      try {
        fs.rmSync(tmpRoot, { recursive: true, force: true })
      } catch {
        // ignore transient Windows file lock during teardown
      }
    }
  })

  test('P0-1: switching between loaded and unloaded files in real Monaco never wipes content or marks clean files dirty', async ({
    page,
  }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (err) => pageErrors.push(err.message))

    await page.goto(baseUrl, { waitUntil: 'domcontentloaded' })

    // Switch middle pane to Source ("源码")
    await page.getByRole('button', { name: '源码', exact: true }).click()

    // Wait for real Monaco editor to mount and display main.tex
    const monacoLines = page.locator('.monaco-editor .view-lines')
    await expect(monacoLines).toBeVisible({ timeout: 20_000 })
    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Main Paper Title For E2E', { timeout: 15_000 })

    // Verify clean state: no unsaved badge, Save button disabled
    await expect(page.getByText('草稿未保存')).toBeHidden()
    const saveBtn = page.getByRole('button', { name: '保存并编译' })
    await expect(saveBtn).toBeDisabled()

    // Switch from loaded main.tex -> unloaded sections/intro.tex
    const sourceDropdown = (name: string) =>
      page.locator('main button[aria-haspopup="menu"]', { hasText: name })

    await sourceDropdown('main.tex').click()
    await page.getByRole('menuitem', { name: 'sections/intro.tex' }).click()
    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Intro section baseline content ALPHA.', { timeout: 15_000 })
    await expect(page.getByText('草稿未保存')).toBeHidden()

    // Switch again to another unloaded file sections/method.tex
    await sourceDropdown('sections/intro.tex').click()
    await page.getByRole('menuitem', { name: 'sections/method.tex' }).click()
    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Method section baseline content BETA.', { timeout: 15_000 })
    await expect(page.getByText('草稿未保存')).toBeHidden()

    // Switch BACK to main.tex -> MUST NOT be wiped empty and MUST NOT be marked dirty!
    await sourceDropdown('sections/method.tex').click()
    const mainMenuItem = page.getByRole('menuitem', { name: 'main.tex', exact: true })
    await expect(mainMenuItem).toBeVisible()
    await mainMenuItem.click()

    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Main Paper Title For E2E', { timeout: 15_000 })
    await expect(monacoLines).toContainText('\\input{sections/intro}')
    await expect(page.getByText('草稿未保存')).toBeHidden()
    await expect(saveBtn).toBeDisabled()

    // Now type real user text in Monaco -> verify dirty state & draft preservation across file switches
    await monacoLines.click()
    await page.keyboard.press('Control+End')
    await page.keyboard.press('Enter')
    await page.keyboard.type('% Real Chromium E2E Edit Marker')

    await expect(monacoLines).toContainText('% Real Chromium E2E Edit Marker')
    await expect(page.getByText('草稿未保存')).toBeVisible()
    await expect(saveBtn).toBeEnabled()

    // Switch away to sections/intro.tex -> intro must remain clean
    await sourceDropdown('main.tex').click()
    await page.getByRole('menuitem', { name: 'sections/intro.tex' }).click()
    await expect(monacoLines).toContainText('Intro section baseline content ALPHA.', { timeout: 15_000 })
    await expect(page.getByText('草稿未保存')).toBeHidden()
    await expect(saveBtn).toBeDisabled()

    // Switch back to main.tex -> user's dirty draft MUST still be intact!
    await sourceDropdown('sections/intro.tex').click()
    await page.getByRole('menuitem', { name: /main\.tex/ }).click()
    await expect(monacoLines).toContainText('Main Paper Title For E2E', { timeout: 15_000 })
    await expect(monacoLines).toContainText('% Real Chromium E2E Edit Marker')
    await expect(page.getByText('草稿未保存')).toBeVisible()
    await expect(saveBtn).toBeEnabled()

    expect(pageErrors).toEqual([])
  })

  test('P2-1: jumping to a file from LeftSidebar never locks the SourcePane file dropdown', async ({
    page,
  }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (err) => pageErrors.push(err.message))

    await page.goto(baseUrl, { waitUntil: 'domcontentloaded' })
    const sourceDropdown = (name: string) =>
      page.locator('main button[aria-haspopup="menu"]', { hasText: name })

    // Open LeftSidebar -> Files tab (3rd button in top icon rail)
    const filesRailBtn = page.locator('aside button').nth(2)
    await filesRailBtn.click()

    // Click sections/intro.tex in the sidebar file list (triggers sourceJumpTarget)
    await page.locator('aside').getByRole('button', { name: 'sections/intro.tex' }).click()

    const monacoLines = page.locator('.monaco-editor .view-lines')
    await expect(monacoLines).toBeVisible({ timeout: 20_000 })
    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Intro section baseline content ALPHA.', { timeout: 15_000 })
    await expect(sourceDropdown('sections/intro.tex')).toBeVisible()

    // Now use SourcePane dropdown to switch back to main.tex -> MUST stay on main.tex (no snap-back!)
    await sourceDropdown('sections/intro.tex').click()
    await page.getByRole('menuitem', { name: 'main.tex', exact: true }).click()

    await expect(page.getByTestId('source-loading-overlay')).toBeHidden({ timeout: 15_000 })
    await expect(monacoLines).toContainText('Main Paper Title For E2E', { timeout: 15_000 })

    // Wait 500ms to confirm no delayed effect snaps selection back to sections/intro.tex
    await page.waitForTimeout(500)
    await expect(sourceDropdown('main.tex')).toBeVisible()
    await expect(monacoLines).toContainText('Main Paper Title For E2E')

    // Also switch freely to sections/method.tex
    await sourceDropdown('main.tex').click()
    await page.getByRole('menuitem', { name: 'sections/method.tex', exact: true }).click()
    await expect(monacoLines).toContainText('Method section baseline content BETA.', { timeout: 15_000 })
    await expect(sourceDropdown('sections/method.tex')).toBeVisible()

    expect(pageErrors).toEqual([])
  })

  test('dirty source survives reload with a prompt and unchanged disk baseline', async ({ page }) => {
    await page.goto(baseUrl)
    const source = page.getByRole('button', { name: '源码', exact: true })
    await source.click()
    const lines = page.locator('.monaco-editor .view-lines')
    await expect(lines).toContainText('Main Paper Title')
    await lines.click()
    await page.keyboard.press('Control+End')
    await page.keyboard.type('%RECOVER_ME')
    await expect(page.getByText('草稿未保存')).toBeVisible()
    let guarded = false
    page.once('dialog', async dialog => {
      guarded = dialog.type() === 'beforeunload'
      await dialog.accept()
    })
    await page.reload()
    expect(guarded).toBeTruthy()
    await source.click()
    await expect(lines).toContainText('RECOVER_ME')
    await expect(page.getByText('草稿未保存')).toBeVisible()
    expect(fs.readFileSync(path.join(paperDir, 'main.tex'), 'utf8')).toBe(MAIN_TEX)
  })

  test('PDF zoom retains the point under the mouse, regular wheel still scrolls', async ({ page }) => {
    await page.setContent('<p>Paper Workbench</p>'.repeat(180))
    const body = await page.pdf()
    await page.route('**/api/pdf?*', route => route.fulfill({ body, contentType: 'application/pdf' }))
    await page.route('**/api/project', async route => {
      const info = await (await route.fetch()).json()
      await route.fulfill({ json: { ...info, pdf_ready: true, pdf_version: 2 } })
    })
    await page.route('**/api/workspace/snapshot', async route => {
      const snap = await (await route.fetch()).json()
      await route.fulfill({ json: { ...snap, project: { ...snap.project, pdf_ready: true, pdf_version: 2 } } })
    })
    await page.goto(baseUrl)
    const pdf = page.getByTestId('pdf-scroll')
    const first = pdf.locator('[data-page-number="1"]')
    await expect(first.locator('canvas')).toHaveAttribute('width', /\d+/)
    const crisp = () => first.locator('canvas').evaluate(c =>
      c.width >= c.clientWidth * 2 && c.height >= c.clientHeight * 2 && c.width * c.height <= 6_000_000)
    await expect.poll(crisp).toBeTruthy()
    const box = (await first.boundingBox())!
    const x = box.x + box.width * 0.5, y = box.y + box.height * 0.45
    await page.mouse.move(x, y)
    await page.keyboard.down('Control')
    await page.mouse.wheel(0, -190)
    await page.keyboard.up('Control')
    await expect.poll(async () => (await first.boundingBox())!.width).toBeGreaterThan(box.width)
    await expect.poll(crisp).toBeTruthy()
    const after = (await first.boundingBox())!
    expect(Math.abs(after.y + after.height * 0.45 - y)).toBeLessThan(4)
    expect(Math.abs(after.x + after.width * 0.5 - x)).toBeLessThan(4)
    const top = await pdf.evaluate(el => el.scrollTop)
    await page.mouse.wheel(0, 170)
    await expect.poll(() => pdf.evaluate(el => el.scrollTop)).toBeGreaterThan(top)
    const target = await pdf.evaluate(el => {
      el.scrollTop = el.scrollHeight * 0.62
      return el.scrollTop
    })
    await page.reload()
    await expect(first).toBeAttached()
    await expect.poll(async () => (await first.boundingBox())!.width).toBe(after.width)
    await expect.poll(() => pdf.evaluate(el => el.scrollTop)).toBeCloseTo(target, -1)
  })

  test('empty verified proposal can be dismissed after reload and a new proposal can start', async ({ page, request }) => {
    const propose = () => request.post(baseUrl + '/api/mcp/propose-edit', {
      data: { summary: 'Edit intro', edits: [{ file: 'sections/intro.tex', search: 'ALPHA', replace: 'UPDATED' }] },
    })
    const first = await (await propose()).json()
    expect(first.ok).toBe(true)
    const verify = await request.post(baseUrl + '/api/turns/' + first.turn_id + '/verify-compile', {
      data: { file_overrides: { 'sections/intro.tex': INTRO_TEX } },
    })
    expect((await verify.json()).ok).toBe(true)
    await page.goto(baseUrl)
    const rejected = page.waitForResponse('**/api/turns/*/reject')
    await page.getByRole('button', { name: '放弃剩余提案' }).click()
    expect((await rejected).ok()).toBe(true)
    const second = await (await propose()).json()
    expect(second.ok).toBe(true)
    expect((await request.post(baseUrl + '/api/turns/' + second.turn_id + '/reject')).ok()).toBe(true)
  })

  test('a second client compiling B cannot rebind an unsaved draft from A', async ({ page, request }) => {
    const other = path.join(tmpRoot, 'other-paper')
    fs.cpSync(paperDir, other, { recursive: true, filter: (src) => !src.includes('.paper-workbench') })
    await page.goto(baseUrl)
    await page.getByRole('button', { name: '源码', exact: true }).click()
    const lines = page.locator('.monaco-editor .view-lines')
    await expect(lines).toContainText('Main Paper Title', { timeout: 15000 })
    await lines.click()
    await page.keyboard.press('Control+End')
    await page.keyboard.type('%ONLY_A')
    await expect(page.getByText('草稿未保存')).toBeVisible()
    const open = await request.post(baseUrl + '/api/project/open', { data: { root_dir: other } })
    expect(open.ok()).toBe(true)
    const compiled = await request.post(baseUrl + '/api/compile', { data: {} })
    expect((await compiled.json()).ok).toBe(true)
    const saving = page.waitForResponse('**/api/files/save')
    await page.keyboard.press('Control+s')
    const response = await saving
    expect(response.request().postDataJSON().project_root).toBe(paperDir)
    expect(response.status()).toBe(409)
    await expect(page.getByText(/已阻止跨工程保存/)).toBeVisible()
    await expect(lines).toContainText('ONLY_A')
    expect(fs.readFileSync(path.join(paperDir, 'main.tex'), 'utf8')).toBe(MAIN_TEX)
    expect(fs.readFileSync(path.join(other, 'main.tex'), 'utf8')).toBe(MAIN_TEX)
  })
  test('150 formula paragraphs update incrementally without refetching the whole paper', async ({ page, request }) => {
    const rows = new Map<string, any>()
    const calls: string[] = []
    let emit = (_: unknown) => {}
    await page.routeWebSocket('**/ws/events', socket => {
      emit = payload => socket.send(JSON.stringify({ type: 'translation_block_done', payload }))
    })
    let blockLoads = 0
    // Freeze metadata before navigation so reloading cannot cancel the mock's upstream request.
    const info = await (await request.get(baseUrl + '/api/project')).json()
    const data = await (await request.get(baseUrl + '/api/settings')).json()
    data.translation.auto_viewport_lazy_translate = true
    data.updates.auto_check_on_startup = false
    const snapBase = await (await request.get(baseUrl + '/api/workspace/snapshot')).json()
    const patchedProject = { ...info, trusted_workspace: true, translation_configured: true, pdf_ready: true, pdf_version: 0 }
    await page.route('**/api/project', route => route.fulfill({
      json: patchedProject,
    }))
    await page.route('**/api/settings', route => route.fulfill({ json: data }))
    const ensureSyntheticRows = (baseBlocks: any[]) => {
      if (!rows.size) {
        const base = baseBlocks.find((b: any) => b.translatable)
        for (let i = 0; i < 150; i++) {
          const id = 'para' + i
          const text = 'Sample ' + i + ' uses a microprocessor with a local buffer to evaluate expressions. '
          const math = { kind: 'math', value: 'x_{i}^2' }
          rows.set(id, { ...base, block_id: id, cache_key: id, kind: 'paragraph', skeleton_text: text,
            translation_status: 'pending', source_segments: [{ kind: 'text', value: text }, math, math] })
        }
      }
      return [...rows.values()]
    }
    await page.route('**/api/workspace/snapshot', async route => {
      blockLoads++
      await route.fulfill({
        json: { ...snapBase, project: patchedProject, blocks: ensureSyntheticRows(snapBase.blocks) },
      })
    })
    await page.route('**/api/blocks', async route => {
      blockLoads++
      const baseBlocks = rows.size ? [] : await (await route.fetch()).json()
      await route.fulfill({ json: ensureSyntheticRows(baseBlocks) })
    })
    await page.route('**/api/translate/viewport', async route => {
      const ids = route.request().postDataJSON().block_ids
      const blocks = []
      for (const id of ids) {
        calls.push(id)
        const row = rows.get(id)
        await new Promise(resolve => setTimeout(resolve, 90))
        row.translation_status = 'cached'
        row.translated_text = '译文 ' + id + ' 使用微处理器。'.repeat(8)
        row.translated_segments = [{ kind: 'text', value: row.translated_text }, ...row.source_segments.slice(1)]
        emit(row)
        blocks.push(row)
      }
      await route.fulfill({ json: { blocks, translated_count: blocks.length } })
    })
    await page.goto(baseUrl)
    const first = page.locator('[data-block-id="para0"]')
    await expect(first).toContainText('译文 para0')
    await expect(first).toHaveCSS('content-visibility', 'auto')
    const initial = blockLoads
    const scroll = page.locator('article.pw-paper-prose').locator('..')
    await scroll.evaluate(el => { el.scrollTop = el.scrollHeight * 0.78 })
    await expect.poll(() => calls.some(id => Number(id.slice(4)) > 90)).toBeTruthy()
    const frames = await scroll.evaluate(async el => {
      const intervals: number[] = []
      const start = performance.now()
      let prev = start
      while (performance.now() - start < 2100) {
        await new Promise<void>(resolve => requestAnimationFrame(() => resolve()))
        const now = performance.now()
        intervals.push(now - prev)
        prev = now
        el.scrollTop += 2
      }
      return { samples: intervals.length, over50: intervals.filter(t => t > 50).length, max: Math.round(Math.max(...intervals)) }
    })
    console.log('reading frames', frames)
    await scroll.evaluate(el => { el.scrollTop = 0 })
    await expect(first).toContainText('译文 para0')
    await page.waitForTimeout(650)
    expect(blockLoads).toBe(initial)
    await page.reload()
    await expect(first).toContainText('译文 para0')
    await page.waitForTimeout(650)
    expect(calls.filter(id => id === 'para0')).toHaveLength(1)
    const anchor = page.locator('[data-block-id="para105"]')
    await anchor.evaluate(el => el.scrollIntoView({ block: 'start' }))
    await expect(anchor).toBeInViewport()
    await page.reload()
    await expect(anchor).toBeInViewport()
  })

  test('restore chat once even when recent projects fail, respect an explicit new session', async ({ page, request }) => {
    const snap = await (await request.get(baseUrl + '/api/workspace/snapshot')).json()
    const session = { session_id: 'saved', title: 'Prior', provider: 'codex', model: '', message_count: 1 }
    await page.route('**/api/projects', route => route.fulfill({ status: 503 }))
    await page.route('**/api/workspace/snapshot', route => route.fulfill({ json: { ...snap, sessions: [session] } }))
    let loads = 0
    await page.route('**/api/sessions/saved*', route => {
      loads++
      return route.fulfill({ json: { ...session, messages: [
        { id: 'm', role: 'user', text: 'Previously saved message', status: 'done', createdAt: Date.now() },
      ] } })
    })
    await page.goto(baseUrl)
    const msg = page.getByText('Previously saved message', { exact: true })
    await expect(msg).toBeVisible()
    const input = page.getByTestId('agent-composer')
    const draft = '保留原有摘要\n  这里还没有写完  '
    await input.fill(draft)
    const fresh = page.getByTitle(/新任务短会话|New Short Session/)
    await fresh.click()
    await expect(msg).toHaveCount(0)
    await expect(input).toHaveValue('')
    await input.fill('新会话的草稿')
    await page.reload()
    await expect(input).toHaveValue('新会话的草稿')
    await expect(page.locator('article.pw-paper-prose [data-block-id]').first()).toBeAttached()
    await expect(msg).toHaveCount(0)
    expect(loads).toBe(1)
    await page.getByTitle(/项目与历史短会话|Workspaces, Short Sessions/).click()
    await page.getByText('Prior', { exact: true }).click()
    await expect(msg).toBeVisible()
    await expect(input).toHaveValue(draft)
    await page.reload()
    await expect(msg).toBeVisible()
    await expect(input).toHaveValue(draft)
    await input.fill('')
    await page.reload()
    await expect(msg).toBeVisible()
    await expect(input).toHaveValue('')
    await fresh.click()
    await expect(input).toHaveValue('新会话的草稿')
  })

  test('Chinese paragraph clicks highlight the correct PDF lines even when responses arrive late', async ({ page, request }) => {
    test.skip(spawnSync('pdflatex', ['--version']).status !== 0, 'requires local pdfLaTeX')
    const root = path.join(tmpRoot, 'two-column')
    fs.mkdirSync(root)
    fs.writeFileSync(path.join(root, 'main.tex'), [
      '\\documentclass[twocolumn]{article}', '\\begin{document}', '\\section{Introduction}',
      'First target sentence. '.repeat(7), 'Second part sentence. '.repeat(6), 'Third part sentence. '.repeat(4),
      '', 'Another paragraph here. '.repeat(8), '\\end{document}',
    ].join('\n'))
    expect((await request.post(baseUrl + '/api/project/open', { data: { root_dir: root } })).ok()).toBeTruthy()
    const compiled = await (await request.post(baseUrl + '/api/compile', { data: { compiler: 'pdflatex' } })).json()
    expect(compiled.ok, compiled.summary_text).toBeTruthy()
    const blocks = await (await request.get(baseUrl + '/api/blocks')).json()
    for (const b of blocks) {
      if (b.kind !== 'paragraph') continue
      b.translation_status = 'cached'
      b.translated_text = b.start_line === 4 ? '第一段中文译文' : '第二段中文译文'
      b.translated_segments = [{ kind: 'text', value: b.translated_text }]
    }
    await page.route('**/api/blocks', route => route.fulfill({ json: blocks }))
    await page.route('**/api/workspace/snapshot', async route => {
      const snap = await (await route.fetch()).json()
      await route.fulfill({ json: { ...snap, blocks } })
    })
    let delay = false, miss = false, pending = false
    let resume = () => {}
    const hold = new Promise<void>(resolve => { resume = resolve })
    await page.route('**/api/sync/forward', async route => {
      const payload = route.request().postDataJSON()
      if (miss) return route.fulfill({ json: { found: false, boxes: [] } })
      const response = await route.fetch()
      if (delay && payload.line === 4) {
        pending = true
        await hold
      }
      await route.fulfill({ response })
    })
    await page.goto(baseUrl)
    const first = page.getByText('第一段中文译文', { exact: true })
    const second = page.getByText('第二段中文译文', { exact: true })
    const pdf = page.getByTestId('pdf-scroll')
    const paper = pdf.locator('[data-page-number="1"]')
    const rows = pdf.getByTestId('pdf-forward-highlight')
    await expect(paper.locator('.textLayer span').first()).toBeAttached()
    await first.click()
    await expect(rows).toHaveCount(8)
    await second.click()
    await expect(rows).toHaveCount(4)
    const checkTarget = async () => {
      const line = paper.locator('.textLayer span').filter({ hasText: 'Another' }).first()
      await expect(line).toBeVisible()
      const text = (await line.boundingBox())!
      const row = (await rows.first().boundingBox())!
      expect(row.y).toBeLessThan(text.y + text.height / 2)
      expect(row.y + row.height).toBeGreaterThan(text.y + text.height / 2)
      expect(row.x).toBeLessThanOrEqual(text.x + 1)
      expect(row.x + row.width).toBeGreaterThan(text.x + text.width / 2)
      expect(row.height).toBeLessThan(text.height * 1.5)
    }
    await checkTarget()
    delay = true
    await first.click()
    await expect.poll(() => pending).toBeTruthy()
    await expect(rows).toHaveCount(4)
    await Promise.all([
      page.waitForResponse(r => r.url().endsWith('/api/sync/forward') && r.request().postDataJSON().line === 8),
      second.click(),
    ])
    await expect(rows).toHaveCount(4)
    resume()
    const before = (await paper.boundingBox())!
    await page.mouse.move(before.x + 100, before.y + 170)
    await page.keyboard.down('Control')
    await page.mouse.wheel(0, -180)
    await page.keyboard.up('Control')
    await expect.poll(async () => (await paper.boundingBox())!.width).toBeGreaterThan(before.width)
    await expect(rows).toHaveCount(4)
    await checkTarget()
    miss = true
    await first.click()
    await expect(rows).toHaveCount(0)
  })

})
