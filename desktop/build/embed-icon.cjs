// The unsigned Windows build skips electron-builder's combined rcedit/sign
// step. Replace the stock icon group in the staged executable before NSIS.
const fs = require('node:fs')
const path = require('node:path')
const { Data, Resource, NtExecutable, NtExecutableResource } = require('resedit')

module.exports = async ({ electronPlatformName, appOutDir, packager }) => {
  if (electronPlatformName !== 'win32') return
  const file = path.join(appOutDir, packager.appInfo.productFilename + '.exe')
  const icon = Data.IconFile.from(fs.readFileSync(path.join(__dirname, 'icon.ico')))
  const exe = NtExecutable.from(fs.readFileSync(file))
  const resources = NtExecutableResource.from(exe)
  const groups = Resource.IconGroupEntry.fromEntries(resources.entries)
  if (!groups.length || !icon.icons.length) throw new Error('Missing Windows icon resources')
  for (const { id, lang } of groups) {
    Resource.IconGroupEntry.replaceIconsForResource(
      resources.entries, id, lang, icon.icons.map(item => item.data),
    )
  }
  resources.outputResource(exe)
  fs.writeFileSync(file, new Uint8Array(exe.generate()))
}
