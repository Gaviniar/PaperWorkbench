// Read the final EXE back from disk. Checking package.json alone misses
// builds where Windows still sees the default Electron icon.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { Data, Resource, NtExecutable, NtExecutableResource } = require('resedit')

const expected = Data.IconFile.from(fs.readFileSync(path.join(__dirname, 'icon.ico'))).icons
const exe = NtExecutable.from(fs.readFileSync(process.argv[2]), { ignoreCert: true })
const { entries } = NtExecutableResource.from(exe)
const groups = Resource.IconGroupEntry.fromEntries(entries)
assert.ok(groups.length, 'Windows icon group missing')
for (const group of groups) {
  assert.equal(group.icons.length, expected.length)
  for (const size of expected) {
    const id = group.icons.find(i => i.width === size.width && i.height === size.height)?.iconID
    const resource = entries.find(e => e.type === 3 && e.id === id && e.lang === group.lang)
    const data = size.data.isRaw() ? size.data.bin : size.data.generate()
    assert.ok(resource && Buffer.from(resource.bin).equals(Buffer.from(data)),
      'Wrong application icon for size ' + (size.width || 256))
  }
}
console.log('Windows EXE matches build/icon.ico at ' + expected.length + ' resolutions')
