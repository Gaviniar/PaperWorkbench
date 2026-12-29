import { expect, test } from '@playwright/test'
import { spawn, type ChildProcess } from 'node:child_process'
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
      ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)],
      {
        cwd: BACKEND_DIR,
        env: {
          ...process.env,
          PW_PORT: String(port),
          USERPROFILE: tmpHome,
          HOME: tmpHome,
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
})
