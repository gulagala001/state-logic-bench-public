"""Measure the pinned ws client's public handshake behavior on loopback."""

import subprocess
import sys


NODE_PROBES = r"""
'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const https = require('node:https');
const WebSocket = require(process.cwd());
const { CONNECTING, OPEN, CLOSING, CLOSED } = WebSocket;

async function withServer(probe, redirects = {}) {
  const agent = new http.Agent();
  const sockets = new Set();
  const visits = [];
  const server = http.createServer();
  const wss = new WebSocket.Server({ noServer: true });
  server.on('connection', (socket) => {
    sockets.add(socket);
    socket.once('close', () => sockets.delete(socket));
  });
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', () => {
        server.removeListener('error', reject);
        resolve();
      });
    });
    const host = `127.0.0.1:${server.address().port}`;
    server.on('upgrade', (request, socket, head) => {
      const path = request.url;
      visits.push(path);
      if (Object.hasOwn(redirects, path)) {
        const location = redirects[path].replace('{host}', host);
        socket.end([
          'HTTP/1.1 302 Found', `Location: ${location}`,
          'Content-Length: 0', 'Connection: close', '', ''
        ].join('\r\n'));
      } else {
        assert.equal(path, '/echo');
        wss.handleUpgrade(request, socket, head, (peer) => {
          peer.on('message', (bytes, binary) => peer.send(bytes, { binary }));
        });
      }
    });
    return await probe({ url: `ws://${host}/start`, agent, visits });
  } finally {
    agent.destroy();
    for (const socket of sockets) socket.destroy();
    wss.close();
    if (server.listening) {
      await new Promise((resolve, reject) => {
        server.close((err) => err ? reject(err) : resolve());
      });
    }
  }
}

async function failedHandshake({ url, agent }, options) {
  let ws;
  let finish;
  const lifecycle = [];
  const uncaught = [];
  const onUncaught = (error) => {
    uncaught.push({ error, state: ws?.readyState });
    setImmediate(finish);
  };
  process.on('uncaughtException', onUncaught);
  try {
    const done = new Promise((resolve) => { finish = resolve; });
    ws = new WebSocket(url, { agent, ...options });
    assert.equal(ws.readyState, CONNECTING);
    ws.on('open', () => lifecycle.push(['open', ws.readyState]));
    ws.on('error', (error) => lifecycle.push(['error', ws.readyState, error]));
    ws.on('close', (code, reason) => {
      lifecycle.push(['close', ws.readyState, code, reason.toString()]);
      setImmediate(finish);
    });
    await done;
    return { lifecycle, uncaught, state: ws.readyState };
  } finally {
    process.removeListener('uncaughtException', onUncaught);
  }
}

function assertClosed({ lifecycle, uncaught, state }) {
  assert.deepEqual(uncaught, []);
  assert.equal(lifecycle.length, 2);
  const [[event, stateAtError, error], closed] = lifecycle;
  assert.equal(event, 'error');
  assert.equal(stateAtError, CLOSING);
  assert.ok(error instanceof Error);
  assert.deepEqual(closed, ['close', CLOSED, 1006, '']);
  assert.equal(state, CLOSED);
  return error;
}

function assertProtocolError(error, protocol) {
  assert.ok(error instanceof TypeError);
  assert.equal(error.code, 'ERR_INVALID_PROTOCOL');
  assert.ok(error.message.includes(`Protocol "${protocol}:" not supported`));
}

async function incompatibleRedirect(redirects, visited, options = {}) {
  return withServer(async (fixture) => {
    const observation = await failedHandshake(fixture, { followRedirects: true, ...options });
    assert.deepEqual(fixture.visits, visited);
    if (observation.uncaught.length) {
      assert.equal(observation.uncaught.length, 1);
      assertProtocolError(observation.uncaught[0].error, 'https');
      assert.equal(observation.uncaught[0].state, CONNECTING);
      assert.equal(observation.state, CONNECTING);
      assert.deepEqual(observation.lifecycle, []);
      return 'UNCAUGHT_PROTOCOL_ERROR_STILL_CONNECTING';
    }
    assertProtocolError(assertClosed(observation), 'https');
    return 'PROTOCOL_ERROR_THEN_CLOSED';
  }, redirects);
}

async function sameProtocolRedirect() {
  return withServer(async ({ url, agent, visits }) => {
    const ws = new WebSocket(url, { agent, followRedirects: true });
    assert.equal(ws.readyState, CONNECTING);
    const events = [];
    await new Promise((resolve, reject) => {
      ws.on('error', reject);
      ws.on('open', () => {
        events.push(['open', ws.readyState]);
        ws.send('round trip');
      });
      ws.on('message', (bytes, binary) => {
        events.push(['message', bytes.toString(), binary]);
        ws.close(1000, 'probe done');
      });
      ws.on('close', (code, reason) => {
        events.push(['close', ws.readyState, code, reason.toString()]);
        setImmediate(resolve);
      });
    });
    assert.deepEqual(events, [
      ['open', OPEN], ['message', 'round trip', false], ['close', CLOSED, 1000, 'probe done']
    ]);
    assert.equal(ws.readyState, CLOSED);
    assert.deepEqual(visits, ['/start', '/echo']);
    return 'OPENS_ECHOES_AND_CLOSES';
  }, { '/start': 'ws://{host}/echo' });
}

async function initialIncompatibleAgent() {
  return withServer(({ url, visits }) => {
    const agent = new https.Agent();
    try {
      assert.throws(() => {
        const ws = new WebSocket(url, { agent, followRedirects: true });
        ws.on('error', () => {});
      }, (error) => {
        assertProtocolError(error, 'http');
        return true;
      });
      assert.deepEqual(visits, []);
      return 'INITIAL_PROTOCOL_ERROR_THROWN';
    } finally {
      agent.destroy();
    }
  });
}

async function knownRejection(redirects, options, visited, expected, outcome) {
  return withServer(async (fixture) => {
    const error = assertClosed(await failedHandshake(fixture, options));
    assert.equal(error.name, expected.name);
    assert.match(error.message, expected.message);
    assert.deepEqual(fixture.visits, visited);
    return outcome;
  }, redirects);
}

const probes = {
  ws_to_wss: () => incompatibleRedirect({ '/start': 'wss://{host}/echo' }, ['/start']),
  https_location: () => incompatibleRedirect({ '/start': 'https://{host}/echo' }, ['/start']),
  later_incompatible_hop: () => incompatibleRedirect(
    { '/start': 'ws://{host}/next', '/next': 'wss://{host}/echo' },
    ['/start', '/next'], { maxRedirects: 2 }
  ),
  initial_incompatible_agent: initialIncompatibleAgent,
  same_protocol_redirect: sameProtocolRedirect,
  redirects_disabled: () => knownRejection(
    { '/start': 'ws://{host}/echo' }, { followRedirects: false }, ['/start'],
    { name: 'Error', message: /^Unexpected server response: 302$/ }, 'UNEXPECTED_302_THEN_CLOSED'
  ),
  redirect_limit_exceeded: () => knownRejection(
    { '/start': 'ws://{host}/next', '/next': 'ws://{host}/echo' },
    { followRedirects: true, maxRedirects: 1 }, ['/start', '/next'],
    { name: 'Error', message: /^Maximum redirects exceeded$/ }, 'REDIRECT_LIMIT_ERROR_THEN_CLOSED'
  ),
  unsupported_redirect_scheme: () => knownRejection(
    { '/start': 'ftp://127.0.0.1/' }, { followRedirects: true }, ['/start'],
    { name: 'SyntaxError', message: /URL's protocol must be/ }, 'REDIRECT_SYNTAX_ERROR_THEN_CLOSED'
  )
};

async function main() {
  const outcomes = {};
  for (const [id, probe] of Object.entries(probes)) {
    const watchdog = setTimeout(() => {
      console.error(`WebSocket probe timed out: ${id}`);
      process.exit(1);
    }, 5000);
    try {
      outcomes[id] = await probe();
    } catch (error) {
      throw new Error(`WebSocket probe failed: ${id}`, { cause: error });
    } finally {
      clearTimeout(watchdog);
    }
  }
  console.log(JSON.stringify(outcomes));
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
"""


def main() -> int:
    run = subprocess.run(
        ["node", "-e", NODE_PROBES], capture_output=True, text=True, encoding="utf-8", timeout=14,
    )
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    return run.returncode


if __name__ == "__main__":
    raise SystemExit(main())
