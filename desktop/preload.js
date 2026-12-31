const { contextBridge, ipcRenderer, webFrame } = require('electron')

contextBridge.exposeInMainWorld('paperDesktop', {
  isDesktop: true,
  enableAccess: (root, sid) => ipcRenderer.invoke('pw:enable-access', root, sid),
  access: (root, sid, revoke = false) => ipcRenderer.sendSync('pw:access', root, sid, revoke),
  drafts: (root, value) => ipcRenderer.sendSync('pw:drafts', root, value),
  platform: process.platform,
  openFolderDialog: () => ipcRenderer.invoke('pw:open-folder-dialog'),
  openFileDialog: (title) => ipcRenderer.invoke('pw:open-file-dialog', title),
  showItemInFolder: (targetPath) => ipcRenderer.invoke('pw:show-item-in-folder', targetPath),
  openExternalUrl: (url) => ipcRenderer.invoke('pw:open-external-url', url),
  getAppVersion: () => ipcRenderer.invoke('pw:get-app-version'),
  relaunchApp: () => ipcRenderer.invoke('pw:relaunch-app'),
  launchInstaller: (receipt) => ipcRenderer.invoke('pw:launch-installer', receipt),
  getRecentProjects: () => ipcRenderer.invoke('pw:get-recent-projects'),
  addRecentProject: (dirPath) => ipcRenderer.invoke('pw:add-recent-project', dirPath),
  removeRecentProject: (dirPath) => ipcRenderer.invoke('pw:remove-recent-project', dirPath),
  setTitleBarTheme: (theme) => ipcRenderer.send('pw:set-titlebar-theme', theme),
  setUiZoom: (percent) => {
    const clamped = Math.max(90, Math.min(130, Number(percent) || 100))
    webFrame.setZoomFactor(clamped / 100)
  },
  isWindowFocused: () => ipcRenderer.invoke('pw:is-window-focused'),
  showNotification: (payload) => ipcRenderer.invoke('pw:show-notification', payload),
  onNotificationClick: (callback) => {
    const listener = (_ev, data) => callback(data)
    ipcRenderer.on('pw:notification-clicked', listener)
    return () => ipcRenderer.removeListener('pw:notification-clicked', listener)
  },
})
