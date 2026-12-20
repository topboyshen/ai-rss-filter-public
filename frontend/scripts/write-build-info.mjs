import { createHash } from "node:crypto"
import { execFileSync } from "node:child_process"
import { existsSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs"
import { join, relative, resolve } from "node:path"

const root = resolve(import.meta.dirname, "..")
const args = process.argv.slice(2)
function option(name, fallback) {
  const index = args.indexOf(name)
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback
}
const mode = option("--mode", process.env.AI_FILTER_BUILD_MODE || "mock").toLowerCase()
if (mode !== "api" && mode !== "mock") {
  console.error(`unsupported build mode: ${mode}; use api or mock`)
  process.exit(1)
}
const outDir = mode === "api" ? "dist-api" : "dist-mock"
const dist = join(root, outDir)
if (!existsSync(join(dist, "index.html"))) {
  console.error(`${outDir}/index.html not found; run the matching build first`)
  process.exit(1)
}
if (!existsSync(join(dist, "config.js"))) {
  console.error(`${outDir}/config.js not found; runtime configuration template is required`)
  process.exit(1)
}

function walk(dir) {
  const out = []
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) out.push(...walk(full))
    else out.push(full)
  }
  return out
}

function sha256(buffer) {
  return createHash("sha256").update(buffer).digest("hex")
}

let commit = "unknown"
let branch = "unknown"
try {
  commit = execFileSync("git", ["rev-parse", "HEAD"], { cwd: root, encoding: "utf8" }).trim()
  branch = execFileSync("git", ["rev-parse", "--abbrev-ref", "HEAD"], { cwd: root, encoding: "utf8" }).trim()
} catch {
  // Building outside a git checkout leaves both fields as "unknown".
}
const envCommit = (process.env.AI_FILTER_BUILD_COMMIT || "").trim()
const envBranch = (process.env.AI_FILTER_BUILD_BRANCH || "").trim()
if (envCommit) {
  if (!/^(?:[0-9a-f]{7,64}|unknown)$/i.test(envCommit)) {
    console.error(`invalid AI_FILTER_BUILD_COMMIT: ${envCommit}`)
    process.exit(1)
  }
  commit = envCommit
}
if (envBranch) branch = envBranch

// Runtime config.js is deployment-owned; keep it out of the immutable manifest.
const files = walk(dist)
  .filter((file) => {
    const rel = relative(dist, file).split("\\").join("/")
    return rel !== "build-info.json" && rel !== "config.js"
  })
  .sort()
const manifest = files.map((file) => ({
  path: relative(dist, file).split("\\").join("/"),
  bytes: statSync(file).size,
  sha256: sha256(readFileSync(file)),
}))
const artifactDigest = sha256(manifest.map((entry) => `${entry.sha256}  ${entry.path}\n`).join(""))
const info = {
  schema_version: 1,
  mode,
  data_source: mode,
  runtime_config: "config.js",
  built_at: new Date().toISOString(),
  commit,
  branch,
  node: process.version,
  lockfile_sha256: sha256(readFileSync(join(root, "package-lock.json"))),
  artifact_digest: artifactDigest,
  files: manifest,
}
writeFileSync(join(dist, "build-info.json"), `${JSON.stringify(info, null, 2)}\n`)
console.log(`build-info: mode=${mode} data_source=${mode} commit=${commit} files=${manifest.length} artifact_digest=${artifactDigest}`)
