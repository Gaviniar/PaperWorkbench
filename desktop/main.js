const { app, safeStorage, BrowserWindow, Notification, dialog, ipcMain, nativeTheme, shell } = require('electron')
const { spawn, execFileSync } = require('child_process')
const fs = require('fs')
const crypto = require('node:crypto')
const http = require('http')
const net = require('net')
const os = require('os')
const path = require('path')

const PREFERRED_PORT = Number(process.env.PW_PORT || 8765)
const IS_DEV = !app.isPackaged && process.env.PW_DEV === '1'
const IS_SMOKE_TEST = process.env.PW_SMOKE_TEST === '1'
const SMOKE_OUT_FILE = process.env.PW_SMOKE_OUT || ''

function writeSmokeReport(obj) {
  const payload = JSON.stringify(obj, null, 2)
  console.log(payload)
  if (SMOKE_OUT_FILE) {
    try {
      fs.writeFileSync(SMOKE_OUT_FILE, payload, 'utf-8')
    } catch {
      // ignore
    }
  }
}
const ROOT_DIR = path.resolve(__dirname, '..')
const BACKEND_DIR = path.join(ROOT_DIR, 'backend')
let activePort = PREFERRED_PORT
let backendUrl = `http://127.0.0.1:${activePort}`
let frontendUrl = IS_DEV ? 'http://127.0.0.1:5173' : backendUrl

// Explorer can pick the installed shortcut's icon for every window sharing
// its AppUserModelID, even if the running EXE has a different icon.
const installedId = 'com.paperworkbench.desktop'
const APP_ID = !app.isPackaged ? installedId + '.dev'
  : require('./package.json').paperWorkbenchChannel === 'preview' ? installedId + '.preview'
  : installedId
if (process.platform === 'win32') app.setAppUserModelId(APP_ID)

let mainWindow = null
let backendProc = null
let ownsBackend = false
let backendStopped = false
const backendLogs = []

function recentProjectsFile() {
  return path.join(app.getPath('userData'), 'recent-projects.json')
}

function readRecentProjects() {
  try {
    const file = recentProjectsFile()
    if (!fs.existsSync(file)) return []
    const parsed = JSON.parse(fs.readFileSync(file, 'utf-8'))
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

function writeRecentProjects(items) {
  try {
    const file = recentProjectsFile()
    fs.mkdirSync(path.dirname(file), { recursive: true })
    fs.writeFileSync(file, JSON.stringify(items.slice(0, 12), null, 2), 'utf-8')
  } catch {
    // ignore persistence errors
  }
}

function addRecentProject(dirPath) {
  const normalized = path.resolve(String(dirPath || '').trim())
  if (!normalized) return readRecentProjects()
  const name = path.basename(normalized) || normalized
  const existing = readRecentProjects().filter(
    (item) => String(item.path || '').toLowerCase() !== normalized.toLowerCase(),
  )
  const next = [{ path: normalized, name, lastOpened: new Date().toISOString() }, ...existing].slice(0, 12)
  writeRecentProjects(next)
  return next
}

function removeRecentProject(dirPath) {
  const target = String(dirPath || '').toLowerCase()
  const next = readRecentProjects().filter((item) => String(item.path || '').toLowerCase() !== target)
  writeRecentProjects(next)
  return next
}

function isPortFree(port) {
  return new Promise((resolve) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', () => resolve(false))
    srv.listen(port, '127.0.0.1', () => {
      srv.close(() => resolve(true))
    })
  })
}

function findFreePort(preferredPort) {
  return new Promise(async (resolve) => {
    if (preferredPort > 0 && (await isPortFree(preferredPort))) {
      resolve(preferredPort)
      return
    }
    const srv = net.createServer()
    srv.unref()
    srv.on('error', () => resolve(preferredPort || 8765))
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address()
      const chosen = addr && typeof addr === 'object' ? addr.port : preferredPort || 8765
      srv.close(() => resolve(chosen))
    })
  })
}

function checkHealth(port = activePort) {
  return new Promise((resolve) => {
    const req = http.get(
      {
        hostname: '127.0.0.1',
        port,
        path: '/api/health',
        timeout: 1200,
      },
      (res) => {
        res.resume()
        resolve(res.statusCode === 200)
      },
    )
    req.on('error', () => resolve(false))
    req.on('timeout', () => {
      req.destroy()
      resolve(false)
    })
  })
}

async function waitForHealth(timeoutMs = 30000, port = activePort) {
  const start = Date.now()
  const deadline = start + timeoutMs
  while (Date.now() < deadline) {
    if (backendProc && backendProc.exitCode !== null) {
      return false
    }
    if (await checkHealth(port)) {
      return true
    }
    const interval = Date.now() - start < 3000 ? 40 : 150
    await new Promise((r) => setTimeout(r, interval))
  }
  return false
}

function resolveBackendLaunch(port) {
  if (app.isPackaged) {
    const exeName = process.platform === 'win32' ? 'paper-workbench-backend.exe' : 'paper-workbench-backend'
    const frozenDir = path.join(process.resourcesPath, 'backend')
    const frozenExe = path.join(frozenDir, exeName)
    return {
      command: frozenExe,
      args: [],
      cwd: frozenDir,
    }
  }

  const venvPython =
    process.platform === 'win32'
      ? path.join(BACKEND_DIR, '.venv', 'Scripts', 'python.exe')
      : path.join(BACKEND_DIR, '.venv', 'bin', 'python')

  if (fs.existsSync(venvPython)) {
    return {
      command: venvPython,
      args: ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)],
      cwd: BACKEND_DIR,
    }
  }
  return {
    command: 'uv',
    args: ['run', '--directory', BACKEND_DIR, 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)],
    cwd: BACKEND_DIR,
  }
}

function writeRuntimeInfo(url, pid, backendExe = '') {
  try {
    const homeDir = (process.env.PAPER_WORKBENCH_HOME || '').trim() || path.join(os.homedir(), '.paper-workbench')
    fs.mkdirSync(homeDir, { recursive: true })
    const target = path.join(homeDir, 'runtime.json')
    const tmp = `${target}.${process.pid}.tmp`
    const payload = {
      backend_url: String(url || '').replace(/\/+$/, ''),
      pid: Number(pid || process.pid),
      packaged: Boolean(app.isPackaged),
      backend_exe: String(backendExe || ''),
      updated_at: new Date().toISOString(),
    }
    fs.writeFileSync(tmp, JSON.stringify(payload, null, 2), 'utf-8')
    fs.renameSync(tmp, target)
  } catch {
    // ignore non-fatal runtime discovery write errors
  }
}

async function ensureBackendRunning() {
  // In packaged mode (or smoke test), always launch our own isolated backend on a clean free port
  if (!app.isPackaged && !IS_SMOKE_TEST && (await checkHealth(PREFERRED_PORT))) {
    activePort = PREFERRED_PORT
    backendUrl = `http://127.0.0.1:${activePort}`
    frontendUrl = IS_DEV ? 'http://127.0.0.1:5173' : backendUrl
    ownsBackend = false
    writeRuntimeInfo(backendUrl, process.pid, '')
    return { ok: true, reused: true, pid: null }
  }

  activePort = await findFreePort(PREFERRED_PORT)
  if (IS_DEV && activePort !== PREFERRED_PORT) {
    backendLogs.push('开发端口被占用，请使用 -Port 指定空闲端口，以便 Vite 和后端使用相同配置。')
    return { ok: false, reused: false, pid: null }
  }
  backendUrl = `http://127.0.0.1:${activePort}`
  frontendUrl = IS_DEV ? 'http://127.0.0.1:5173' : backendUrl

  const { command, args, cwd } = resolveBackendLaunch(activePort)
  if (app.isPackaged && !fs.existsSync(command)) {
    backendLogs.push(`Bundled backend executable not found: ${command}`)
    return { ok: false, reused: false, pid: null }
  }

  const env = {
    ...process.env,
    PW_HOST: '127.0.0.1',
    PW_PORT: String(activePort),
    PW_PACKAGED: app.isPackaged ? '1' : process.env.PW_PACKAGED || '0',
    PW_BACKEND_EXE: app.isPackaged ? command : '',
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
  }

  backendStopped = false
  ownsBackend = true
  backendProc = spawn(command, args, {
    cwd,
    env,
    windowsHide: true,
    detached: process.platform !== 'win32',
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  const captureLog = (chunk) => {
    const line = chunk.toString('utf-8').trim()
    if (!line) return
    backendLogs.push(line)
    if (backendLogs.length > 60) backendLogs.shift()
  }
  backendProc.stdout?.on('data', captureLog)
  backendProc.stderr?.on('data', captureLog)

  const ready = await waitForHealth(30000, activePort)
  if (ready) {
    writeRuntimeInfo(backendUrl, backendProc.pid, app.isPackaged ? command : '')
  }
  return { ok: ready, reused: false, pid: backendProc.pid }
}

function stopBackendSync() {
  if (backendStopped || !ownsBackend || !backendProc || !backendProc.pid) {
    return
  }
  backendStopped = true
  const pid = backendProc.pid
  try {
    if (process.platform === 'win32') {
      // Kill entire Windows process tree (/T) forcefully (/F) so no orphan uvicorn/python remains
      execFileSync('taskkill', ['/pid', String(pid), '/T', '/F'], {
        stdio: 'ignore',
        windowsHide: true,
      })
    } else {
      try {
        process.kill(-pid, 'SIGTERM')
      } catch {
        process.kill(pid, 'SIGTERM')
      }
    }
  } catch {
    try {
      backendProc.kill('SIGKILL')
    } catch {
      // already exited
    }
  } finally {
    backendProc = null
  }
}

function titleBarOverlayForTheme(theme) {
  const isDark = theme === 'dark'
  return {
    color: isDark ? '#0f0f12' : '#ffffff',
    symbolColor: isDark ? '#fafafa' : '#09090b',
    height: 47,
  }
}

function isAllowedLocalUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== 'string') return false
  try {
    const parsed = new URL(rawUrl)
    return parsed.origin === new URL(frontendUrl).origin && parsed.pathname === '/' &&
      !parsed.username && !parsed.password
  } catch {
    return false
  }
}

function createWindow() {
  const initialTheme = nativeTheme.shouldUseDarkColors ? 'dark' : 'light'
  const appIconPath = path.join(__dirname, 'build', 'icon.ico')

  const winOptions = {
    width: 1460,
    height: 920,
    minWidth: 1024,
    minHeight: 660,
    show: !IS_SMOKE_TEST && process.platform !== 'win32',
    backgroundColor: initialTheme === 'dark' ? '#09090b' : '#fafafa',
    titleBarStyle: 'hidden',
    ...(fs.existsSync(appIconPath) ? { icon: appIconPath } : {}),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  }

  if (process.platform === 'darwin') {
    winOptions.trafficLightPosition = { x: 14, y: 14 }
  } else {
    winOptions.titleBarOverlay = titleBarOverlayForTheme(initialTheme)
  }

  mainWindow = new BrowserWindow(winOptions)
  if (process.platform === 'win32') {
    // Set the identity before Explorer creates the taskbar button. Explorer
    // cannot read the ICO inside app.asar, so use the packaged EXE resource.
    mainWindow.setAppDetails({
      appId: APP_ID,
      appIconPath: app.isPackaged ? process.execPath : appIconPath,
      appIconIndex: 0,
      relaunchDisplayName: 'Paper Workbench',
      relaunchCommand: app.isPackaged
        ? `"${process.execPath}"`
        : `"${process.execPath}" "${app.getAppPath()}"`,
    })
    if (!IS_SMOKE_TEST) mainWindow.show()
  }
  mainWindow.webContents.session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false))
  mainWindow.setMenuBarVisibility(false)

  // Security: block all non-localhost navigations and popups inside Electron, delegating external http(s) to OS browser
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (!isAllowedLocalUrl(url) && /^https?:\/\//i.test(url)) {
      shell.openExternal(url).catch(() => {})
    }
    return { action: 'deny' }
  })

  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (!isAllowedLocalUrl(url)) {
      event.preventDefault()
      if (/^https?:\/\//i.test(url)) {
        shell.openExternal(url).catch(() => {})
      }
    }
  })

  mainWindow.webContents.on('will-redirect', (event, url) => {
    if (!isAllowedLocalUrl(url)) event.preventDefault()
  })
  mainWindow.webContents.on('will-prevent-unload', event => {
    const choice = dialog.showMessageBoxSync(mainWindow, {
      type: 'warning', buttons: ['继续编辑', '离开'], defaultId: 0, cancelId: 0,
      message: '仍有未保存的源码草稿，确定离开吗？',
    })
    if (choice === 1) event.preventDefault()
  })

  mainWindow.loadFile(path.join(__dirname, 'splash.html'))

  mainWindow.on('focus', () => {
    try {
      mainWindow?.flashFrame(false)
    } catch {
      // ignore
    }
  })

  mainWindow.on('closed', () => {
    mainWindow = null
  })
}

// IPC Handlers
function trusted(event) {
  return !!mainWindow && !mainWindow.isDestroyed() && event.sender === mainWindow.webContents &&
    event.senderFrame === event.sender.mainFrame && isAllowedLocalUrl(event.senderFrame.url)
}

function handleTrusted(channel, handler) {
  ipcMain.handle(channel, (event, ...args) => {
    if (!trusted(event)) throw new Error('无效的桌面请求来源')
    return handler(event, ...args)
  })
}

// Only the trusted desktop window can mint a grant after a native confirmation.
// The user profile holds the encrypted token, never the paper or chat database.
function accessFile(root, sid) {
  if (typeof root !== 'string' || !root || typeof sid !== 'string' || !sid) throw Error('无效会话')
  const id = crypto.createHash('sha256').update(JSON.stringify([root, sid])).digest('hex')
  const base = process.env.PAPER_WORKBENCH_HOME || path.join(os.homedir(), '.paper-workbench')
  return path.join(base, 'agent-access', id + '.json')
}

handleTrusted('pw:enable-access', async (event, root, sid) => {
  const file = accessFile(root, sid)
  const { response } = await dialog.showMessageBox(mainWindow, {
    type: 'warning', title: '开启 Full access？', message: '允许此对话解除命令、联网与目录审批限制？',
    detail: `工程：${root}\n\n从下一轮开始，Agent 将启用与 Codex / T3 Code 对齐的 Full access（Codex 启用 danger-full-access 与自动批准），可自由执行命令、联网检索、下载参考文献到 .paper-workbench/reference_papers 以及读写工程内外目录，无需逐次确认。\n\n改稿默认仍在当前轮次副本（Staging）中运行以保留 Diff 审阅；但 Full access 下若 Agent 直接修改原稿目录文件，将绕过 Diff 审阅，审阅或放弃 Diff 也无法撤销外部命令副作用。仅在信任此对话时开启。\n\n授权仅限此对话，重启后仍生效。提问和 /check 仍禁止改写原稿（允许联网与外部只读）。可在 Agent 底部随时切回智能审批。`,
    buttons: ['取消', '开启 Full access'], defaultId: 0, cancelId: 0, noLink: true,
  })
  if (response !== 1 || !trusted(event)) return false
  if (!safeStorage.isEncryptionAvailable() ||
      (process.platform === 'linux' && safeStorage.getSelectedStorageBackend() === 'basic_text')) {
    throw Error('本机安全存储不可用')
  }
  const token = crypto.randomBytes(32).toString('hex')
  const data = { digest: crypto.createHash('sha256').update(token).digest('hex'),
    protected: safeStorage.encryptString(token).toString('base64') }
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
  const temp = file + '.' + crypto.randomUUID()
  fs.writeFileSync(temp, JSON.stringify(data), { mode: 0o600, flag: 'wx' })
  fs.renameSync(temp, file)
  return true
})

ipcMain.on('pw:access', (event, root, sid, revoke) => {
  const read = () => {
    if (!trusted(event)) return null
    const file = accessFile(root, sid)
    if (!fs.existsSync(file)) return ''
    if (revoke) {
      fs.unlinkSync(file)
      return ''
    }
    const data = JSON.parse(fs.readFileSync(file, 'utf8'))
    return safeStorage.decryptString(Buffer.from(data.protected, 'base64'))
  }
  try { event.returnValue = read() } catch { event.returnValue = null }
})

// Synchronous flush is also available during beforeunload. Never use a renderer-supplied file path.
ipcMain.on('pw:drafts', (event, root, value) => {
  const reply = () => {
    if (!trusted(event) || typeof root !== 'string' || !root) return null
    try {
      const dir = path.join(app.getPath('userData'), 'drafts')
      const file = path.join(dir, crypto.createHash('sha256').update(root).digest('hex') + '.bin')
      if (value === undefined && !fs.existsSync(file)) return ''
      if (!safeStorage.isEncryptionAvailable() ||
          (process.platform === 'linux' && safeStorage.getSelectedStorageBackend() === 'basic_text')) return
      if (value === undefined) return safeStorage.decryptString(fs.readFileSync(file))
      if (typeof value !== 'string') return
      if (value) {
        fs.mkdirSync(dir, { recursive: true })
        fs.writeFileSync(file + '.tmp', safeStorage.encryptString(value))
        fs.renameSync(file + '.tmp', file)
      } else if (fs.existsSync(file)) fs.unlinkSync(file)
      return true
    } catch {
      return null
    }
  }
  event.returnValue = reply() ?? null
})

handleTrusted('pw:open-folder-dialog', async () => {
  if (!mainWindow) return null
  const result = await dialog.showOpenDialog(mainWindow, {
    title: '选择本地 LaTeX 论文目录',
    properties: ['openDirectory'],
  })
  if (result.canceled || !result.filePaths.length) return null
  return result.filePaths[0]
})

handleTrusted('pw:open-file-dialog', async (_ev, title) => {
  if (!mainWindow) return null
  const result = await dialog.showOpenDialog(mainWindow, {
    title: title || '选择可执行文件',
    properties: ['openFile'],
  })
  if (result.canceled || !result.filePaths.length) return null
  return result.filePaths[0]
})

handleTrusted('pw:get-recent-projects', () => readRecentProjects())
handleTrusted('pw:add-recent-project', (_ev, dirPath) => addRecentProject(dirPath))
handleTrusted('pw:remove-recent-project', (_ev, dirPath) => removeRecentProject(dirPath))

handleTrusted('pw:show-item-in-folder', (_ev, targetPath) => {
  if (!targetPath) return false
  try {
    shell.showItemInFolder(path.resolve(String(targetPath)))
    return true
  } catch {
    return false
  }
})

handleTrusted('pw:open-external-url', async (_ev, rawUrl) => {
  const urlStr = String(rawUrl || '').trim()
  if (!/^https?:\/\//i.test(urlStr)) return false
  try {
    await shell.openExternal(urlStr)
    return true
  } catch {
    return false
  }
})

handleTrusted('pw:get-app-version', () => app.getVersion())

handleTrusted('pw:relaunch-app', () => {
  stopBackendSync()
  app.relaunch()
  app.exit(0)
  return true
})

handleTrusted('pw:launch-installer', async (_ev, receipt) => {
  try {
    const name = receipt.file_name
    if (!/^PaperWorkbench-Setup-\d+\.\d+\.\d+\.exe$/.test(name) ||
        name !== 'PaperWorkbench-Setup-' + receipt.latest_version + '.exe') throw Error('版本不匹配')
    const file = path.join(os.homedir(), '.paper-workbench', 'updates', name)
    if (path.resolve(receipt.installer_path) !== file || fs.realpathSync(file) !== file) throw Error('路径不匹配')
    const response = await fetch(backendUrl + '/api/updates/verify-launch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(receipt),
      redirect: 'error', signal: AbortSignal.timeout(5000),
    })
    if (!response.ok || !(await response.json()).ok) throw Error('请重新检查更新并下载')
    const hash = crypto.createHash('sha256')
    for await (const chunk of fs.createReadStream(file)) hash.update(chunk)
    if (hash.digest('hex') !== receipt.sha256) throw Error('安装包已变更，已取消启动')
    const child = spawn(file, [], { detached: true, stdio: 'ignore', windowsHide: false })
    await new Promise((resolve, reject) => {
      child.once('spawn', resolve)
      child.once('error', reject)
    })
    child.unref()
    stopBackendSync()
    setTimeout(() => app.exit(0), 250)
    return { ok: true }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
})

handleTrusted('pw:is-window-focused', () => {
  if (!mainWindow || mainWindow.isDestroyed()) return false
  return Boolean(mainWindow.isFocused() && mainWindow.isVisible() && !mainWindow.isMinimized())
})

handleTrusted('pw:show-notification', (_ev, payload = {}) => {
  if (!mainWindow || mainWindow.isDestroyed()) return { ok: false, reason: 'no_window' }
  const isFocused = Boolean(
    mainWindow.isFocused() && mainWindow.isVisible() && !mainWindow.isMinimized(),
  )
  if (!isFocused && payload.flashFrame !== false) {
    try {
      mainWindow.flashFrame(true)
    } catch {
      // ignore
    }
  }
  if (!Notification.isSupported()) {
    return { ok: false, reason: 'unsupported' }
  }
  try {
    const notif = new Notification({
      title: String(payload.title || 'Paper Workbench'),
      body: String(payload.body || ''),
      silent: payload.silent !== false,
    })
    notif.on('click', () => {
      if (!mainWindow || mainWindow.isDestroyed()) return
      if (mainWindow.isMinimized()) mainWindow.restore()
      mainWindow.show()
      mainWindow.focus()
      try {
        mainWindow.flashFrame(false)
      } catch {
        // ignore
      }
      mainWindow.webContents.send('pw:notification-clicked', {
        action: payload.action || 'agent',
        turnId: payload.turnId || '',
      })
    })
    notif.show()
    return { ok: true, focused: isFocused }
  } catch (err) {
    return { ok: false, reason: String(err) }
  }
})

ipcMain.on('pw:set-titlebar-theme', (_ev, theme) => {
  if (!trusted(_ev)) return
  if (!mainWindow || process.platform === 'darwin') return
  try {
    mainWindow.setTitleBarOverlay(titleBarOverlayForTheme(theme))
    mainWindow.setBackgroundColor(theme === 'dark' ? '#09090b' : '#fafafa')
  } catch {
    // ignore on platforms without overlay support
  }
})

app.whenReady().then(async () => {
  createWindow()

  const backendInfo = await ensureBackendRunning()
  if (!backendInfo.ok) {
    const tail = backendLogs.slice(-12).join('\n') || '未捕获到后端日志。'
    if (IS_SMOKE_TEST) {
      writeSmokeReport({ ok: false, stage: 'backend_boot', logs: tail })
      stopBackendSync()
      app.exit(1)
      return
    }
    await dialog.showErrorBox(
      'Paper Workbench 后端启动失败',
      `无法在 ${backendUrl} 启动本地 FastAPI 服务。\n\n最近日志：\n${tail}`,
    )
    stopBackendSync()
    app.quit()
    return
  }

  if (mainWindow) {
    // Old builds cached '/' on this same origin. Bypass even a fresh cached
    // document while preserving localStorage, drafts and hashed assets.
    const launchUrl = new URL(frontendUrl)
    launchUrl.searchParams.set('pw_launch', crypto.randomUUID())
    await mainWindow.loadURL(launchUrl.href)
    if (IS_SMOKE_TEST) {
      try {
        const ipcCheck = await mainWindow.webContents.executeJavaScript(
          '(async () => { const h = await fetch("/api/health").then(r => r.json()); const d=window.paperDesktop; const root=' + JSON.stringify('smoke-'+process.pid) + '; const draftOk=d.drafts(root, "sample") && d.drafts(root)==="sample" && d.drafts(root,""); return JSON.stringify({ draftOk, appVersion: await d.getAppVersion(), hasDesktop: Boolean(window.paperDesktop && window.paperDesktop.isDesktop), platform: window.paperDesktop && window.paperDesktop.platform, title: document.title, health: h }); })()',
        )
        writeSmokeReport({
          ok: true,
          packaged: app.isPackaged,
          appId: APP_ID,
          port: activePort,
          backendPid: backendInfo.pid,
          reusedBackend: backendInfo.reused,
          url: frontendUrl,
          renderer: JSON.parse(ipcCheck),
        })
      } catch (err) {
        writeSmokeReport({ ok: false, stage: 'renderer_check', error: String(err) })
        stopBackendSync()
        app.exit(1)
        return
      }
      stopBackendSync()
      app.quit()
    }
  }
})

app.on('window-all-closed', () => {
  stopBackendSync()
  if (process.platform !== 'darwin') {
    app.quit()
  }
})

app.on('will-quit', () => {
  stopBackendSync()
})

process.on('SIGINT', () => {
  stopBackendSync()
  app.quit()
})

process.on('SIGTERM', () => {
  stopBackendSync()
  app.quit()
})
