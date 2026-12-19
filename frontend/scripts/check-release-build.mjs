import { readFileSync, readdirSync, statSync } from "node:fs"
import { join, relative, resolve } from "node:path"

const root = resolve(import.meta.dirname, "..")
const dist = join(root, "dist")
const indexHtml = readFileSync(join(dist, "index.html"), "utf8")
const forbidden = [
  "交互样稿",
  "合成数据",
  "合成原文",
  "阅读样例",
  "example.invalid",
  "scenario-select",
  "demo-bar",
  "SyntheticHomeSource",
  "SyntheticRadarSource",
]
function walk(dir) {
  const files = []
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) files.push(...walk(full))
    else files.push(full)
  }
  return files
}
const files = walk(dist).filter((file) => !file.endsWith("build-info.json"))
const errors = []
for (const file of files) {
  const text = readFileSync(file, "utf8")
  for (const marker of forbidden) {
    if (text.includes(marker)) errors.push(`${relative(dist, file)} contains forbidden mock marker: ${marker}`)
  }
}
if (!indexHtml.includes('src="/config.js"')) errors.push("index.html must load the same-origin /config.js")
if (!indexHtml.includes('src="/theme-init.js"')) errors.push("index.html must load the same-origin /theme-init.js")
for (const match of indexHtml.matchAll(/<script\b([^>]*)>/g)) {
  if (!/\bsrc="\/[^"]+"/.test(match[1]) || /\bsrc="(?:https?:)?\/\//.test(match[1])) {
    errors.push("index.html script tags must be local same-origin files")
  }
}
if (/<style\b|style="/.test(indexHtml)) errors.push("index.html must not contain inline styles")
if (errors.length) {
  for (const error of errors) console.error(error)
  process.exit(1)
}
console.log(`release build verified: ${files.length} files, no synthetic/demo markers`)
