import { readFileSync, existsSync } from "node:fs"
import { gzipSync } from "node:zlib"
import { join, resolve } from "node:path"

const root = resolve(import.meta.dirname, "..")
const args = process.argv.slice(2)
const dirIndex = args.indexOf("--dir")
const outDir = dirIndex >= 0 && args[dirIndex + 1] ? args[dirIndex + 1] : "dist-api"
const dist = resolve(root, outDir)
const indexHtml = join(dist, "index.html")
if (!existsSync(indexHtml)) {
  console.error(`${outDir}/index.html not found; run the matching build first`)
  process.exit(1)
}
const html = readFileSync(indexHtml, "utf8")
const assetPaths = new Set()
for (const match of html.matchAll(/<(?:script|link)\b[^>]*?(?:src|href)="(?:\.\/|\/reading\/|\/)([^"?#]+\.js)(?:\?[^"]*)?"/g)) {
  assetPaths.add(match[1])
}
let total = 0
const rows = []
for (const assetPath of [...assetPaths].sort()) {
  const buffer = readFileSync(join(dist, assetPath))
  const gz = gzipSync(buffer, { level: 9 }).length
  total += gz
  rows.push({ asset: assetPath, bytes: buffer.length, gzip: gz })
}
const limit = 180 * 1024
for (const row of rows) {
  console.log(`${row.asset}  raw=${row.bytes}  gzip=${row.gzip}`)
}
console.log(`first-screen JS gzip total: ${total} bytes (limit ${limit} bytes)`)
if (total === 0) {
  console.error(`no JS assets found in ${outDir}/index.html`)
  process.exit(1)
}
if (total > limit) {
  console.error("first-screen JS gzip exceeds budget")
  process.exit(1)
}
