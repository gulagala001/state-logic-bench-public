"""Probe the pinned Undici package using only its public Cache APIs."""

import subprocess
import sys


NODE_PROBES = r"""
'use strict'

const assert = require('node:assert/strict')
const { createServer } = require('node:http')
const { caches, Response } = require(process.cwd())

const body = async responsePromise => (await responsePromise)?.text()
const marker = async responsePromise => {
  const response = await responsePromise
  return response && [response.status, response.headers.get('x-cache-fixture')]
}
const keys = async handle => (await handle.keys()).map(request => request.url)
const save = (handle, url, value) => handle.put(url, new Response(value))
const rejectDuplicate = (handle, urls) =>
  assert.rejects(handle.addAll(urls), { name: 'InvalidStateError' })

const probes = {
  async restore_existing_views (open, url) {
    const writer = await open('pages')
    const reader = await open('pages')
    const saved = url('/saved')
    const second = url('/second')
    const transient = url('/transient')
    await save(writer, saved, 'last good')
    await save(writer, second, 'untouched')
    assert.deepEqual(await keys(reader), [saved, second])
    await rejectDuplicate(writer, [saved, transient, saved])

    const view = async handle => [
      await keys(handle), await body(handle.match(saved)),
      await body(handle.match(second)), await body(handle.match(transient))
    ]
    const intact = [[saved, second], 'last good', 'untouched', undefined]
    assert.deepEqual(await view(writer), intact)
    const peer = await view(reader)
    if (peer[0].length === 0) {
      assert.deepEqual(peer, [[], undefined, undefined, undefined])
      return 'CALLER_RESTORED_PEER_EMPTY'
    }
    assert.deepEqual(peer, intact)
    return 'BOTH_HANDLES_RESTORED'
  },

  async write_after_empty_failure (open, url) {
    const writer = await open('empty')
    const peer = await open('empty')
    const duplicate = url('/duplicate')
    await rejectDuplicate(writer, [duplicate, duplicate])
    assert.deepEqual(await keys(writer), [])
    assert.deepEqual(await keys(peer), [])

    const left = url('/left')
    const right = url('/right')
    await save(writer, left, 'left body')
    await save(peer, right, 'right body')
    assert.equal(await body(writer.match(left)), 'left body')
    assert.equal(await body(peer.match(right)), 'right body')
    const cross = [await body(peer.match(left)), await body(writer.match(right))]
    if (cross[0] === undefined) {
      assert.deepEqual(cross, [undefined, undefined])
      return 'LATER_WRITES_STAY_LOCAL'
    }
    assert.deepEqual(cross, ['left body', 'right body'])
    return 'LATER_WRITES_SHARED'
  },

  async reopen_and_match_after_failure (open, url, name) {
    const original = await open('pages')
    const saved = url('/saved')
    const after = url('/after')
    await save(original, saved, 'stored')
    await rejectDuplicate(original, [`${saved}#first`, `${saved}#second`])
    const reopened = await open('pages')
    assert.equal(await body(original.match(saved)), 'stored')
    const views = [
      await body(reopened.match(saved)),
      await body(caches.match(saved, { cacheName: name('pages') })),
      await body(caches.match(saved))
    ]
    await save(reopened, after, 'reopened write')
    assert.equal(await body(reopened.match(after)), 'reopened write')
    const fromOriginal = await body(original.match(after))
    if (views[0] === undefined) {
      assert.deepEqual([...views, fromOriginal], Array(4).fill(undefined))
      return 'REOPEN_AND_STORAGE_MISS'
    }
    assert.deepEqual([...views, fromOriginal], ['stored', 'stored', 'stored', 'reopened write'])
    return 'REOPEN_AND_STORAGE_AGREE'
  },

  async single_handle_put_delete (open, url) {
    const handle = await open('single')
    const item = url('/item')
    await save(handle, item, 'old')
    await save(handle, item, 'new')
    assert.deepEqual(await keys(handle), [item])
    assert.equal(await body(handle.match(item)), 'new')
    assert.equal(await handle.delete(item), true)
    assert.equal(await handle.match(item), undefined)
    assert.equal(await handle.delete(item), false)
    return 'SINGLE_HANDLE_WRITE_DELETE_OK'
  },

  async successful_refresh (open, url, name) {
    const writer = await open('pages')
    const peer = await open('pages')
    const replace = url('/replace')
    const fresh = url('/fresh')
    await save(writer, replace, 'old')
    assert.equal(await writer.addAll([replace, fresh]), undefined)
    for (const handle of [writer, peer]) {
      assert.deepEqual(await keys(handle), [replace, fresh])
      assert.deepEqual(await marker(handle.match(replace)), [204, '/replace'])
      assert.deepEqual(await marker(handle.match(fresh)), [204, '/fresh'])
    }
    assert.deepEqual(await marker(caches.match(replace, { cacheName: name('pages') })), [204, '/replace'])
    return 'SUCCESSFUL_BATCH_SHARED'
  },

  async different_names (open, url, name) {
    const first = await open('first')
    const second = await open('second')
    const item = url('/item')
    await save(first, item, 'first body')
    await save(second, item, 'second body')
    assert.equal(await body(first.match(item)), 'first body')
    assert.equal(await first.delete(item), true)
    assert.equal(await first.match(item), undefined)
    assert.equal(await caches.match(item, { cacheName: name('first') }), undefined)
    assert.equal(await body(second.match(item)), 'second body')
    assert.equal(await body(caches.match(item, { cacheName: name('second') })), 'second body')
    return 'NAMES_ISOLATED'
  },

  async failed_batch_caller_atomicity (open, url) {
    const handle = await open('single')
    const saved = url('/saved')
    const transient = url('/transient')
    await save(handle, saved, 'original')
    await rejectDuplicate(handle, [saved, transient, transient])
    assert.deepEqual(await keys(handle), [saved])
    assert.equal(await body(handle.match(saved)), 'original')
    assert.equal(await handle.match(transient), undefined)
    return 'CALLER_HAS_NO_PARTIAL_RESULT'
  },

  async bad_http_status_before_apply (open, url) {
    const writer = await open('pages')
    const peer = await open('pages')
    const saved = url('/saved')
    const fresh = url('/new')
    const unavailable = url('/unavailable')
    const after = url('/after')
    await save(writer, saved, 'original')
    await assert.rejects(writer.addAll([fresh, unavailable]), TypeError)
    for (const handle of [writer, peer]) {
      assert.deepEqual(await keys(handle), [saved])
      assert.equal(await body(handle.match(saved)), 'original')
      assert.equal(await handle.match(fresh), undefined)
      assert.equal(await handle.match(unavailable), undefined)
    }
    await save(peer, after, 'continued')
    assert.equal(await body(writer.match(after)), 'continued')
    return 'HTTP_REJECTION_LEAVES_VIEWS_UNCHANGED'
  }
}

async function main () {
  const server = createServer((request, response) => {
    const path = request.url.split('?')[0]
    // Isolate batch commit from the pinned checkout's fetched-body cloning bug.
    if (path === '/replace' || path === '/fresh') {
      response.writeHead(204, { 'x-cache-fixture': path })
      response.end()
      return
    }
    response.writeHead(path === '/unavailable' ? 503 : 200, { 'content-type': 'text/plain' })
    response.end(`server:${path}`)
  })
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  try {
    const results = {}
    for (const [id, probe] of Object.entries(probes)) {
      const names = new Set()
      const name = suffix => `${id}-${suffix}`
      const open = suffix => {
        const cacheName = name(suffix)
        names.add(cacheName)
        return caches.open(cacheName)
      }
      const url = path => `http://127.0.0.1:${server.address().port}${path}?probe=${id}`
      try {
        results[id] = await probe(open, url, name)
      } catch (error) {
        throw new Error(`Cache probe failed: ${id}`, { cause: error })
      } finally {
        for (const cacheName of names) await caches.delete(cacheName)
      }
    }
    console.log(JSON.stringify(results))
  } finally {
    const closed = new Promise((resolve, reject) => {
      server.close(error => error ? reject(error) : resolve())
    })
    server.closeAllConnections()
    await closed
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
"""


def main() -> None:
    result = subprocess.run(
        ["node", "-e", NODE_PROBES],
        capture_output=True,
        encoding="utf-8",
        timeout=12,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(f"Node cache probes exited {result.returncode}")
    sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
