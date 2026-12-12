# An idle origin stays in the Agent after canceling a fetch response

I reuse one Undici `Agent` for requests to multiple origins. When I cancel a response with `response.body.cancel()`, its connection disconnects, but the origin stays visible in `agent.stats` even though it has no remaining work. When I observe the pool through the public `Agent` factory, `pool.closed` is still `false`. Canceling responses from many different origins leaves one of these idle entries for each origin.

Here is a local reproduction. The server sends the start of a response but leaves its body unfinished so there is something to cancel.

```js
const { once } = require('node:events')
const { createServer } = require('node:http')
const { Agent, Pool, fetch } = require('undici')

async function main () {
  const server = createServer((_req, res) => {
    res.writeHead(200, { 'content-type': 'text/plain' })
    res.write('first chunk')
  })
  await once(server.listen(0, '127.0.0.1'), 'listening')
  const origin = `http://127.0.0.1:${server.address().port}`

  let pool
  const agent = new Agent({
    factory (origin, options) {
      pool = new Pool(origin, options)
      return pool
    }
  })

  try {
    const response = await fetch(origin, { dispatcher: agent })
    const disconnected = once(pool, 'disconnect')
    await response.body.cancel()
    await disconnected
    await new Promise(resolve => setTimeout(resolve, 100))

    console.log(Object.keys(agent.stats)) // Still contains the origin
    console.log(pool.closed) // false
  } finally {
    try {
      await agent.destroy()
    } finally {
      const closed = new Promise(resolve => server.close(resolve))
      server.closeAllConnections()
      await closed
    }
  }
}

main().catch(console.error)
```

I expect the origin to disappear from `agent.stats` and its pool to close once the canceled request is gone and that origin has no connections or outstanding requests. Fully consuming a response should still allow the `Agent` to reuse its connection. Canceling one response should not disrupt other active or queued requests, and the same `Agent` should still be able to make new requests.
