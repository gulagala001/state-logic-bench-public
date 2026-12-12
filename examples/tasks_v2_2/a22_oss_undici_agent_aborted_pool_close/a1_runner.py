"""Run the A1 observations against the Undici source tree in cwd."""

from __future__ import annotations

import subprocess
import sys

NODE_PROBES = r"""
'use strict'

const assert = require('node:assert/strict')
const { once } = require('node:events')
const { createServer } = require('node:http')
const { setImmediate: nextTurn } = require('node:timers/promises')
const { Agent, Pool, fetch } = require(process.cwd())

const host = '127.0.0.1'

async function listen () {
  const routes = new Map()
  const closed = new WeakMap()
  const server = createServer({ keepAliveTimeout: 60_000 }, (req, res) => {
    const route = routes.get(req.url)
    assert(route && !route.seen, `unexpected request: ${req.url}`)
    route.seen = true
    route.reply?.(res)
    route.resolve({ res, socket: req.socket, socketClosed: closed.get(req.socket) })
  })
  server.on('connection', socket => {
    closed.set(socket, new Promise(resolve => socket.once('close', resolve)))
  })
  const listening = once(server, 'listening')
  server.listen(0, host)
  await listening
  return {
    origin: `http://${host}:${server.address().port}`,
    expect (path, reply) {
      assert(!routes.has(path))
      const { promise, resolve } = Promise.withResolvers()
      routes.set(path, { resolve, reply, seen: false })
      return promise
    },
    seen (path) {
      return routes.get(path)?.seen === true
    },
    async close () {
      const stopping = new Promise((resolve, reject) => {
        server.close(error => error ? reject(error) : resolve())
      })
      server.closeAllConnections()
      await stopping
    }
  }
}

async function fixture (run, { origins = 1, connections = 2, maxOrigins } = {}) {
  const instances = new Map()
  const agent = new Agent({
    connections,
    pipelining: 1,
    keepAliveTimeout: 60_000,
    maxOrigins,
    factory (origin, options) {
      const pool = new Pool(origin, options)
      const key = String(origin)
      if (!instances.has(key)) instances.set(key, [])
      instances.get(key).push(pool)
      return pool
    }
  })
  const peers = []
  try {
    for (let i = 0; i < origins; i++) peers.push(await listen())
    return await run({
      agent,
      peers,
      pools: peer => instances.get(peer.origin) ?? [],
      fetchAt: (peer, path, options) => fetch(peer.origin + path, { ...options, dispatcher: agent })
    })
  } finally {
    try {
      if (!agent.destroyed) await agent.destroy()
    } finally {
      await Promise.all(peers.map(peer => peer.close()))
    }
  }
}

async function partialBody (fetchAt, peer, path) {
  const received = peer.expect(path, res => res.write('prefix'))
  const response = await fetchAt(peer, path)
  assert.equal(response.status, 200)
  assert(response.body)
  return { ...await received, response }
}

async function fullBody (fetchAt, peer, path, body) {
  peer.expect(path, res => res.end(body))
  const response = await fetchAt(peer, path)
  assert.equal(response.status, 200)
  assert.equal(await response.text(), body)
}

async function disconnectAfter (pool, exchange, action) {
  const disconnect = new Promise(resolve => pool.once('disconnect', () => resolve(pool.stats)))
  await action()
  const [statsAtDisconnect] = await Promise.all([disconnect, exchange.socketClosed])
  // Cross a turn after the real disconnect, for callbacks/microtasks from
  // that event to finish. No timer-based polling or keep-alive expiry.
  await nextTurn()
  return statsAtDisconnect
}

function assertPendingAtDisconnect ({ connected, running, pending, queued }) {
  assert.deepEqual([connected, running, pending, queued], [0, 0, 1, 0])
}

function emptyPoolDisposition (agent, peer, pool) {
  const { connected, running, pending, queued, size } = pool.stats
  assert.deepEqual([connected, running, pending, queued, size], [0, 0, 0, 0, 0])
  const registered = Object.hasOwn(agent.stats, peer.origin)
  assert.equal(registered, !pool.closed, 'origin registration and pool.closed disagree')
  return registered ? 'EMPTY_POOL_RETAINED' : 'EMPTY_POOL_RECLAIMED'
}

async function cancelBody () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    const exchange = await partialBody(fetchAt, peer, '/cancel')
    const [pool] = pools(peer)
    const atDisconnect = await disconnectAfter(pool, exchange, () => exchange.response.body.cancel())
    assertPendingAtDisconnect(atDisconnect)
    return emptyPoolDisposition(agent, peer, pool)
  })
}

async function abortBeforeHeaders () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    const received = peer.expect('/no-headers')
    const controller = new AbortController()
    const result = fetchAt(peer, '/no-headers', { signal: controller.signal })
    const rejected = assert.rejects(result, { name: 'AbortError' })
    const exchange = await received
    const [pool] = pools(peer)
    const atDisconnect = await disconnectAfter(pool, exchange, () => {
      controller.abort()
      return rejected
    })
    assertPendingAtDisconnect(atDisconnect)
    return emptyPoolDisposition(agent, peer, pool)
  })
}

async function originCapacityAfterCancel () {
  return fixture(async ({ agent, peers: [a, b], pools, fetchAt }) => {
    const exchange = await partialBody(fetchAt, a, '/cancel')
    const [pool] = pools(a)
    const atDisconnect = await disconnectAfter(pool, exchange, () => exchange.response.body.cancel())
    assertPendingAtDisconnect(atDisconnect)
    const disposition = emptyPoolDisposition(agent, a, pool)
    b.expect('/next-origin', res => res.end('B'))
    let response
    try {
      response = await fetchAt(b, '/next-origin')
    } catch (error) {
      assert.equal(error.cause?.code, 'UND_ERR_MAX_ORIGINS_REACHED')
      assert.equal(disposition, 'EMPTY_POOL_RETAINED')
      assert.equal(pools(b).length, 0)
      assert(!b.seen('/next-origin'))
      return 'NEW_ORIGIN_REJECTED'
    }
    assert.equal(response.status, 200)
    assert.equal(await response.text(), 'B')
    assert.equal(disposition, 'EMPTY_POOL_RECLAIMED')
    assert.equal(pools(b).length, 1)
    assert(b.seen('/next-origin'))
    return 'NEW_ORIGIN_ADMITTED'
  }, { origins: 2, maxOrigins: 1 })
}

async function cancelWithAnotherOrigin () {
  return fixture(async ({ agent, peers: [a, b], pools, fetchAt }) => {
    const held = await partialBody(fetchAt, b, '/held')
    const exchange = await partialBody(fetchAt, a, '/cancel')
    const [poolA] = pools(a)
    const [poolB] = pools(b)
    assert.notEqual(poolA, poolB)
    const atDisconnect = await disconnectAfter(poolA, exchange, () => exchange.response.body.cancel())
    assertPendingAtDisconnect(atDisconnect)
    assert.equal(agent.stats[b.origin]?.running, 1)
    assert.equal(poolB.closed, false)
    held.res.end('B')
    assert.equal(await held.response.text(), 'prefixB')
    await fullBody(fetchAt, b, '/b-again', 'B again')
    assert.deepEqual(pools(b), [poolB])
    return emptyPoolDisposition(agent, a, poolA) === 'EMPTY_POOL_RETAINED'
      ? 'CANCELLED_A_RETAINED_B_UNAFFECTED'
      : 'CANCELLED_A_RECLAIMED_B_UNAFFECTED'
  }, { origins: 2 })
}

async function completeAndDisconnect () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    // Hold response completion until the disconnect listener is installed.
    const received = peer.expect('/final', res => {
      res.setHeader('Connection', 'close')
      res.write('prefix')
    })
    const response = await fetchAt(peer, '/final')
    const exchange = await received
    const [pool] = pools(peer)
    const atDisconnect = await disconnectAfter(pool, exchange, async () => {
      exchange.res.end('final')
      assert.equal(response.status, 200)
      assert.equal(await response.text(), 'prefixfinal')
    })
    assert.deepEqual([atDisconnect.connected, atDisconnect.running, atDisconnect.pending], [0, 0, 0])
    assert.equal(emptyPoolDisposition(agent, peer, pool), 'EMPTY_POOL_RECLAIMED')
    await fullBody(fetchAt, peer, '/next-request', 'next')
    assert.equal(pools(peer).length, 2)
    assert.equal(pools(peer)[0], pool)
    assert.equal(pools(peer)[1].closed, false)
    return 'BODY_CONSUMED_POOL_RECLAIMED_AND_REPLACED'
  })
}

async function preserveActiveSibling () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    const cancelled = await partialBody(fetchAt, peer, '/cancel')
    const held = await partialBody(fetchAt, peer, '/active')
    const [pool] = pools(peer)
    assert.notEqual(cancelled.socket, held.socket)
    assert.equal(pool.stats.connected, 2)
    assert.equal(pool.stats.running, 2)
    await disconnectAfter(pool, cancelled, () => cancelled.response.body.cancel())
    assert.equal(agent.stats[peer.origin]?.running, 1)
    assert.equal(pool.stats.connected, 1)
    assert.equal(pool.closed, false)
    held.res.end('active')
    assert.equal(await held.response.text(), 'prefixactive')
    await fullBody(fetchAt, peer, '/same-origin', 'same origin')
    assert.deepEqual(pools(peer), [pool])
    return 'ACTIVE_SIBLING_SERVED_BY_SAME_POOL'
  })
}

async function preserveQueuedSibling () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    const cancelled = await partialBody(fetchAt, peer, '/cancel')
    const arrived = peer.expect('/queued')
    const result = fetchAt(peer, '/queued')
    const [pool] = pools(peer)
    assert.equal(pool.stats.queued, 1)
    assert.equal(pool.stats.running, 1)
    assert(!peer.seen('/queued'))
    const atDisconnect = await disconnectAfter(pool, cancelled, () => cancelled.response.body.cancel())
    assert.equal(atDisconnect.connected, 0)
    assert.equal(atDisconnect.queued, 1)
    const queued = await arrived
    assert.notEqual(queued.socket, cancelled.socket)
    assert.equal(agent.stats[peer.origin]?.running, 1)
    assert.equal(pool.stats.queued, 0)
    assert.equal(pool.closed, false)
    queued.res.end('queued')
    const response = await result
    assert.equal(response.status, 200)
    assert.equal(await response.text(), 'queued')
    assert.deepEqual(pools(peer), [pool])
    return 'QUEUED_SIBLING_SERVED_BY_SAME_POOL'
  }, { connections: 1 })
}

async function explicitClose () {
  return fixture(async ({ agent, peers: [peer], pools, fetchAt }) => {
    const held = await partialBody(fetchAt, peer, '/active')
    const [pool] = pools(peer)
    assert.equal(pool.stats.running, 1)
    let done = false
    const closing = agent.close().then(() => { done = true })
    await nextTurn()
    assert.equal(done, false)
    assert.equal(agent.closed, true)
    assert.equal(pool.closed, true)
    held.res.end('close')
    assert.equal(await held.response.text(), 'prefixclose')
    await Promise.all([closing, held.socketClosed])
    assert.equal(pool.destroyed, true)
    assert.equal(agent.destroyed, true)
    assert.deepEqual(Object.keys(agent.stats), [])
    await assert.rejects(fetchAt(peer, '/after-close'), error =>
      error.cause?.code === 'UND_ERR_DESTROYED')
    assert.deepEqual(pools(peer), [pool])
    return 'AGENT_CLOSE_DRAINS_AND_REJECTS_LATER_FETCH'
  })
}

const probes = {
  cancel_response_body: cancelBody,
  abort_before_headers: abortBeforeHeaders,
  admit_next_origin_after_cancel: originCapacityAfterCancel,
  cancel_while_other_origin_active: cancelWithAnotherOrigin,
  consume_body_and_disconnect: completeAndDisconnect,
  cancel_with_active_sibling: preserveActiveSibling,
  cancel_with_queued_sibling: preserveQueuedSibling,
  close_agent_with_active_request: explicitClose
}

async function main () {
  const results = {}
  for (const [id, probe] of Object.entries(probes)) {
    const watchdog = setTimeout(() => {
      console.error(`${id}: timed out waiting for a transport or dispatcher event`)
      process.exit(1)
    }, 8_000)
    try {
      results[id] = await probe()
    } catch (error) {
      throw new Error(id, { cause: error })
    } finally {
      clearTimeout(watchdog)
    }
  }
  console.log(JSON.stringify(results))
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
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if result.returncode:
        raise SystemExit(result.stderr.rstrip() or f"Node exited {result.returncode}")
    sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
