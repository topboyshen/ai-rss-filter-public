import { createHash } from "node:crypto"
import { execFileSync } from "node:child_process"
import { readFileSync, readdirSync, statSync, writeFileSync } from "node:fs"
import { join, relative, resolve } from "node:path"

const root = resolve(import.meta.dirname, "..")
const dist = join(root, "dist")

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

const files = walk(dist)
  .filter((file) => !file.endsWith("build-info.json"))
  .sort()
const manifest = files.map((file) => ({
  path: relative(dist, file).split("\\").join("/"),
  bytes: statSync(file).size,
  sha256: sha256(readFileSync(file)),
}))
const artifactDigest = sha256(manifest.map((entry) => `${entry.sha256}  ${entry.path}\n`).join(""))
const info = {
  schema_version: 1,
  built_at: new Date().toISOString(),
  commit,
  branch,
  node: process.version,
  lockfile_sha256: sha256(readFileSync(join(root, "package-lock.json"))),
  artifact_digest: artifactDigest,
  files: manifest,
}
writeFileSync(join(dist, "build-info.json"), `${JSON.stringify(info, null, 2)}\n`)
console.log(`build-info: commit=${commit} files=${manifest.length} artifact_digest=${artifactDigest}`)
