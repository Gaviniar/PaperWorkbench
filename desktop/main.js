const { app, BrowserWindow, Notification, dialog, ipcMain, nativeTheme, shell } = require('electron')
const { spawn, execFileSync } = require('child_process')
const fs = require('fs')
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

if (process.platform === 'win32') {
  app.setAppUserModelId('com.paperworkbench.desktop')
}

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
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (backendProc && backendProc.exitCode !== null) {
      return false
    }
    if (await checkHealth(port)) {
      return true
    }
    await new Promise((r) => setTimeout(r, 200))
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

async function ensureBackendRunning() {
  // In packaged mode (or smoke test), always launch our own isolated backend on a clean free port
  if (!app.isPackaged && !IS_SMOKE_TEST && (await checkHealth(PREFERRED_PORT))) {
    activePort = PREFERRED_PORT
    backendUrl = `http://127.0.0.1:${activePort}`
    frontendUrl = IS_DEV ? 'http://127.0.0.1:5173' : backendUrl
    ownsBackend = false
    return { ok: true, reused: true, pid: null }
  }

  activePort = await findFreePort(PREFERRED_PORT)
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
  if (rawUrl.startsWith('file://')) return true
  try {
    const parsed = new URL(rawUrl)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
    return parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost'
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
    show: !IS_SMOKE_TEST,
    backgroundColor: initialTheme === 'dark' ? '#09090b' : '#fafafa',
    titleBarStyle: 'hidden',
    ...(fs.existsSync(appIconPath) ? { icon: appIconPath } : {}),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  }

  if (process.platform === 'darwin') {
    winOptions.trafficLightPosition = { x: 14, y: 14 }
  } else {
    winOptions.titleBarOverlay = titleBarOverlayForTheme(initialTheme)
  }

  mainWindow = new BrowserWindow(winOptions)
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
ipcMain.handle('pw:open-folder-dialog', async () => {
  if (!mainWindow) return null
  const result = await dialog.showOpenDialog(mainWindow, {
    title: '选择本地 LaTeX 论文目录',
    properties: ['openDirectory'],
  })
  if (result.canceled || !result.filePaths.length) return null
  return result.filePaths[0]
})

ipcMain.handle('pw:open-file-dialog', async (_ev, title) => {
  if (!mainWindow) return null
  const result = await dialog.showOpenDialog(mainWindow, {
    title: title || '选择可执行文件',
    properties: ['openFile'],
  })
  if (result.canceled || !result.filePaths.length) return null
  return result.filePaths[0]
})

ipcMain.handle('pw:get-recent-projects', () => readRecentProjects())
ipcMain.handle('pw:add-recent-project', (_ev, dirPath) => addRecentProject(dirPath))
ipcMain.handle('pw:remove-recent-project', (_ev, dirPath) => removeRecentProject(dirPath))

ipcMain.handle('pw:show-item-in-folder', (_ev, targetPath) => {
  if (!targetPath) return false
  try {
    shell.showItemInFolder(path.resolve(String(targetPath)))
    return true
  } catch {
    return false
  }
})

ipcMain.handle('pw:open-external-url', async (_ev, rawUrl) => {
  const urlStr = String(rawUrl || '').trim()
  if (!/^https?:\/\//i.test(urlStr)) return false
  try {
    await shell.openExternal(urlStr)
    return true
  } catch {
    return false
  }
})

ipcMain.handle('pw:get-app-version', () => app.getVersion())

ipcMain.handle('pw:relaunch-app', () => {
  stopBackendSync()
  app.relaunch()
  app.exit(0)
  return true
})

ipcMain.handle('pw:launch-installer', (_ev, rawPath) => {
  try {
    const resolved = path.resolve(String(rawPath || '').trim())
    const updatesRoot = path.resolve(path.join(os.homedir(), '.paper-workbench', 'updates'))
    const normResolved = process.platform === 'win32' ? resolved.toLowerCase() : resolved
    const normRoot = process.platform === 'win32' ? updatesRoot.toLowerCase() : updatesRoot
    const insideUpdatesDir =
      normResolved.startsWith(normRoot + path.sep) && fs.existsSync(resolved) && fs.statSync(resolved).isFile()
    if (!insideUpdatesDir || !/\.(exe|msi)$/i.test(resolved)) {
      return { ok: false, error: '非法或不存在的安装包路径' }
    }
    stopBackendSync()
    const child = spawn(resolved, [], {
      detached: true,
      stdio: 'ignore',
      windowsHide: false,
    })
    child.unref()
    setTimeout(() => app.exit(0), 250)
    return { ok: true }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
})

ipcMain.handle('pw:is-window-focused', () => {
  if (!mainWindow || mainWindow.isDestroyed()) return false
  return Boolean(mainWindow.isFocused() && mainWindow.isVisible() && !mainWindow.isMinimized())
})

ipcMain.handle('pw:show-notification', (_ev, payload = {}) => {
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
    await mainWindow.loadURL(frontendUrl)
    if (IS_SMOKE_TEST) {
      try {
        const ipcCheck = await mainWindow.webContents.executeJavaScript(
          '(async () => { const h = await fetch("/api/health").then(r => r.json()); return JSON.stringify({ hasDesktop: Boolean(window.paperDesktop && window.paperDesktop.isDesktop), platform: window.paperDesktop && window.paperDesktop.platform, title: document.title, health: h }); })()',
        )
        writeSmokeReport({
          ok: true,
          packaged: app.isPackaged,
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

app.on('before-quit', () => {
  stopBackendSync()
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
