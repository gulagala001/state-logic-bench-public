import { execFile } from 'node:child_process'
import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync, watch, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { promisify } from 'node:util'

const run = promisify(execFile)
const endpoint = '/__slb/active-results'
const archiveName = 'v2027.02.0_active'

export function liveActiveResults() {
  function configure(server) {
    const root = server.config.root
    const repo = resolve(root, '..')
    const vault = resolve(process.env.SLB_EVAL_VAULT ?? join(repo, '../bench-eval-vault'))
    const archive = join(vault, archiveName)
    const cache = mkdtempSync(join(tmpdir(), 'slb-active-'))
    const output = join(cache, 'activeResults.json')
    const watchers = new Map()
    const clients = new Set()
    let current = JSON.stringify(JSON.parse(readFileSync(join(root, 'src/data/activeResults.json'), 'utf8')))
    let timer
    let pending = false
    let syncing = false
    let closed = false
    writeFileSync(output, current)

    function warn(message) {
      server.config.logger.warn(`[active results] ${message}`)
    }

    function send(response) {
      response.write(`data: ${current}\n\n`)
    }

    server.middlewares.use((request, response, next) => {
      if (request.method !== 'GET' || request.url?.split('?')[0] !== endpoint) return next()
      response.setHeader('Cache-Control', 'no-cache, no-transform')
      if (request.headers.accept?.includes('text/event-stream')) {
        response.setHeader('Content-Type', 'text/event-stream')
        response.setHeader('X-Accel-Buffering', 'no')
        clients.add(response)
        response.on('close', () => clients.delete(response))
        send(response)
      } else {
        response.setHeader('Content-Type', 'application/json')
        response.end(current)
      }
    })

    async function sync() {
      if (syncing || closed) return
      syncing = true
      try {
        while (pending && !closed) {
          pending = false
          try {
            const { stderr } = await run('uv', [
              'run', '--project', repo, '--locked', 'python',
              join(repo, 'scripts/sync_active_results.py'), '--vault', vault, '--out', output,
            ], { timeout: 30_000 })
            if (closed) break
            if (stderr.trim()) warn(stderr.trim())
            const next = JSON.stringify(JSON.parse(readFileSync(output, 'utf8')))
            if (next === current) continue
            current = next
            for (const client of clients) send(client)
          } catch (error) {
            if (!closed) warn(error.message)
          }
        }
      } finally {
        syncing = false
        if (closed) rmSync(cache, { recursive: true, force: true })
      }
    }

    function schedule() {
      if (closed) return
      pending = true
      clearTimeout(timer)
      timer = setTimeout(() => { void sync() }, 100)
    }

    function reconcile() {
      // Watch only the archive's parent directories and final manifests. Model
      // working trees and per-item reports can change throughout an evaluation.
      const targets = new Map([
        [dirname(vault), basename(vault)],
        [vault, archiveName],
        [archive, null],
      ])
      try {
        for (const dir of readdirSync(archive, { withFileTypes: true }))
          if (dir.isDirectory()) targets.set(join(archive, dir.name), 'summary.json')
      } catch (error) {
        if (error.code !== 'ENOENT') warn(error.message)
      }
      const present = new Map()
      for (const path of targets.keys()) {
        try {
          const stat = statSync(path)
          if (stat.isDirectory()) present.set(path, `${stat.dev}:${stat.ino}`)
        } catch (error) {
          if (error.code !== 'ENOENT') warn(error.message)
        }
      }
      for (const [path, { watcher, identity }] of watchers) {
        if (present.get(path) !== identity) {
          watcher.close()
          watchers.delete(path)
        }
      }
      for (const [path, name] of targets) {
        const identity = present.get(path)
        if (watchers.has(path) || !identity) continue
        try {
          const watcher = watch(path, { persistent: false }, (_event, file) => {
            if (name && file && file !== name) return
            if (name !== 'summary.json') reconcile()
            schedule()
          })
          watcher.on('error', error => {
            watcher.close()
            watchers.delete(path)
            warn(error.message)
          })
          watchers.set(path, { watcher, identity })
        } catch (error) {
          if (error.code !== 'ENOENT') warn(error.message)
        }
      }
    }

    reconcile()
    schedule()
    server.httpServer?.once('close', () => {
      closed = true
      clearTimeout(timer)
      for (const { watcher } of watchers.values()) watcher.close()
      for (const client of clients) client.end()
      if (!syncing) rmSync(cache, { recursive: true, force: true })
    })
  }
  return { name: 'slb-active-results', configureServer: configure, configurePreviewServer: configure }
}
