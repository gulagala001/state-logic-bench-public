"""Run the private A1 scenarios using the Redis package on PYTHONPATH."""

import asyncio
import gc
import json
from collections import Counter
from io import BytesIO
from unittest.mock import patch

from redis.asyncio import Connection, Redis, RedisCluster
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import (
    AuthenticationError,
    ResponseError,
    TimeoutError,
    WatchError,
)


HOST = "peer.invalid"
SEED, PRIMARY, OTHER_PRIMARY = 7200, 7201, 7202


def encode(value):
    if isinstance(value, list):
        return b"*%d\r\n" % len(value) + b"".join(map(encode, value))
    if isinstance(value, int):
        return b":%d\r\n" % value
    return b"$%d\r\n%s\r\n" % (len(value), value)


def decode_requests(payload):
    wire = BytesIO(payload)
    while line := wire.readline():
        assert line.startswith(b"*")
        command = []
        for _ in range(int(line[1:])):
            size = wire.readline()
            assert size.startswith(b"$")
            command.append(wire.read(int(size[1:])))
            assert wire.read(2) == b"\r\n"
        yield tuple(command)


class Stream:
    """An asyncio stream endpoint; nothing inside Redis is replaced."""

    def __init__(self, peer, port):
        self.peer = peer
        self.port = port
        self.reader = asyncio.StreamReader()
        self.transport = self
        self.shutdown = "normal"
        self.closed = False
        self.waiting = False
        self.settled = asyncio.Event()

    def get_extra_info(self, _name, default=None):
        return default

    def is_closing(self):
        return self.closed

    def writelines(self, chunks):
        for command in decode_requests(b"".join(chunks)):
            self.reader.feed_data(self.peer.reply(self, command))

    def write(self, payload):
        self.writelines((payload,))

    async def drain(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.reader.feed_eof()

    async def wait_closed(self):
        self.waiting = True
        if self.shutdown == "stall":
            # The local socket's configured deadline is zero; the current
            # coroutine can close it synchronously but cannot wait on this event.
            await asyncio.Event().wait()
        elif self.shutdown == "deferred":
            # Delay by event-loop turns (not wall time) until the other close
            # failure has had time to propagate through its nested tasks.
            for _ in range(64):
                await asyncio.sleep(0)
        self.settled.set()
        if self.shutdown == "error":
            raise RuntimeError("fixture close error")
        if self.shutdown == "cancel":
            raise asyncio.CancelledError


class Peer:
    def __init__(self):
        self.streams = []
        self.seen = Counter()
        self.incr = 0
        self.second_primary = False
        self.overrides = {}

    async def open_connection(self, host, port, **_kwargs):
        assert host == HOST
        stream = Stream(self, port)
        self.streams.append(stream)
        return stream.reader, stream

    def first(self, port):
        return next(stream for stream in self.streams if stream.port == port)

    def reply(self, stream, command):
        name, *args = command
        self.seen[name] += 1
        if name in self.overrides:
            return self.overrides[name](stream)
        if name == b"PING":
            return b"+PONG\r\n"
        if name == b"CLUSTER" and args == [b"SLOTS"]:
            nodes = [[0, 16383, [HOST.encode(), PRIMARY]]]
            if self.second_primary:
                nodes[0][1] = 8191
                nodes.append([8192, 16383, [HOST.encode(), OTHER_PRIMARY]])
            return encode(nodes)
        if name == b"COMMAND" and not args:
            return encode(
                [
                    [cmd, count, [], 1, 1, 1]
                    for cmd, count in [(b"incrby", 3), (b"get", 2), (b"watch", 2)]
                ]
            )
        if name in (b"MULTI", b"WATCH", b"UNWATCH"):
            return b"+OK\r\n"
        if name == b"GET":
            return b"+QUEUED\r\n"
        if name == b"EXEC":
            return encode([b"value"])
        raise AssertionError(f"Unexpected request: {command!r}")

    def cluster(self, *, retries=0, deadline=0):
        return RedisCluster(
            host=HOST,
            port=SEED,
            protocol=2,
            driver_info=None,
            dynamic_startup_nodes=False,
            topology_refresh_min_interval=60,
            reinitialize_steps=0,
            max_connections=1,
            retry=Retry(NoBackoff(), retries),
            socket_timeout=None,
            socket_connect_timeout=deadline,
        )


async def auth_rejection(peer):
    async def handshake(connection):
        await connection.on_connect()  # initialize the parser before user-supplied AUTH
        await connection.send_command("AUTH", "bad-password", check_health=False)
        await connection.read_response(disconnect_on_error=False)

    def reject(stream):
        stream.shutdown = "stall"
        return b"-WRONGPASS credentials rejected\r\n"

    peer.overrides[b"AUTH"] = reject
    connection = Connection(
        host=HOST,
        port=SEED,
        protocol=2,
        socket_timeout=None,
        socket_connect_timeout=0,
        redis_connect_func=handshake,
        driver_info=None,
        retry=Retry(NoBackoff(), 0),
    )
    try:
        await connection.connect()
    except AuthenticationError:
        assert peer.first(SEED).closed and not peer.first(SEED).waiting
        return "authentication_error"
    except TimeoutError:
        return "close_timeout"
    raise AssertionError("rejected AUTH unexpectedly succeeded")


async def marked_idle_socket(peer):
    client = peer.cluster()
    await client.initialize()
    node = client.get_default_node()
    old = node.acquire_connection()
    node.release(old)
    old.mark_for_reconnect()
    peer.first(PRIMARY).shutdown = "stall"
    try:
        assert await client.ping(target_nodes=node)
    except TimeoutError:
        assert peer.seen[b"PING"] == 0
        return "close_timeout"
    else:
        assert len([s for s in peer.streams if s.port == PRIMARY]) == 2
        return "pong_on_replacement"
    finally:
        await client.aclose()


async def marked_inflight_socket(peer):
    client = peer.cluster(retries=1)
    await client.initialize()
    peer.first(PRIMARY).shutdown = "stall"

    def increment(_stream):
        peer.incr += 1
        if peer.incr == 1:
            client.get_default_node().update_active_connections_for_reconnect()
        return encode(peer.incr)

    peer.overrides[b"INCRBY"] = increment
    try:
        reply = await client.incrby("count", 1)
        return {(1, 1): "increment_once", (2, 2): "increment_replayed"}[
            reply, peer.seen[b"INCRBY"]
        ]
    finally:
        await client.aclose()


async def transaction_recovery(peer):
    client = peer.cluster(retries=1)
    await client.initialize()
    original = peer.first(PRIMARY)
    original.shutdown = "stall"
    peer.overrides[b"MULTI"] = lambda stream: (
        b"-CLUSTERDOWN transaction rejected\r\n" if stream is original else b"+OK\r\n"
    )
    peer.overrides[b"EXEC"] = lambda stream: (
        b"-EXECABORT not executed\r\n" if stream is original else encode([b"value"])
    )
    try:
        async with client.pipeline(transaction=True) as transaction:
            transaction.get("key")
            result = await transaction.execute()
        assert result == [b"value"] and peer.seen[b"MULTI"] == 2
        return "transaction_retried"
    except TimeoutError:
        assert original.closed and peer.seen[b"MULTI"] == 1
        return "close_timeout"
    finally:
        await client.aclose()


async def close_after_topology_error(peer):
    client = peer.cluster()
    await client.initialize()
    peer.first(PRIMARY).shutdown = "stall"
    peer.first(SEED).shutdown = "error"
    try:
        await client.aclose()
    except TimeoutError:
        seed = peer.first(SEED)
        return "timeout_seed_closed" if seed.settled.is_set() else "timeout_seed_open"
    raise AssertionError("topology close error lost")


async def close_with_slow_peer(peer):
    peer.second_primary = True
    client = peer.cluster(deadline=None)
    await client.initialize()
    await client.ping(target_nodes=client.get_node(HOST, OTHER_PRIMARY))
    primary, other = peer.first(PRIMARY), peer.first(OTHER_PRIMARY)
    primary.shutdown = "error"
    other.shutdown = "deferred"
    try:
        await client.aclose()
    except RuntimeError as error:
        assert str(error) == "fixture close error"
        waited = other.settled.is_set()
        await other.settled.wait()  # drain the base version's leftover task
        return "close_error_after_peer" if waited else "close_error_before_peer"
    raise AssertionError("topology close error lost")


async def first_initialize_failure(peer):
    def fail(stream):
        stream.shutdown = "stall"
        return b"-ERR command table unavailable\r\n"

    peer.overrides[b"COMMAND"] = fail
    client = peer.cluster()
    try:
        await client.initialize()
    except ResponseError as error:
        assert str(error) == "command table unavailable" and peer.first(SEED).closed
        return "initialization_error"
    except TimeoutError:
        assert not peer.first(SEED).closed
        return "close_timeout"
    raise AssertionError("first initialization unexpectedly succeeded")


async def healthy_close(peer):
    client = peer.cluster()
    await client.initialize()
    await client.aclose()
    assert all(stream.closed and stream.settled.is_set() for stream in peer.streams)
    return "close_succeeds"


async def healthy_auth(peer):
    peer.overrides[b"AUTH"] = lambda _: b"+OK\r\n"
    async with Redis(
        host=HOST,
        port=SEED,
        protocol=2,
        driver_info=None,
        password="accepted-password",
        socket_timeout=None,
    ) as client:
        assert await client.ping()
    assert peer.seen[b"AUTH"] == peer.seen[b"PING"] == 1
    assert peer.first(SEED).settled.is_set()
    return "auth_then_pong"


async def acknowledged_watch_loss(peer):
    client = peer.cluster(retries=1)
    await client.initialize()
    peer.overrides[b"MULTI"] = lambda _: b"-CLUSTERDOWN transaction rejected\r\n"
    peer.overrides[b"EXEC"] = lambda _: b"-EXECABORT not executed\r\n"
    try:
        async with client.pipeline(transaction=True) as transaction:
            await transaction.watch("key")
            transaction.multi()
            transaction.get("key")
            await transaction.execute()
    except WatchError:
        assert peer.seen[b"WATCH"] == peer.seen[b"MULTI"] == 1
        return "watch_error_no_retry"
    finally:
        await client.aclose()
    raise AssertionError("acknowledged WATCH unexpectedly survived")


SCENARIOS = (
    auth_rejection,
    marked_idle_socket,
    marked_inflight_socket,
    transaction_recovery,
    close_after_topology_error,
    close_with_slow_peer,
    first_initialize_failure,
    healthy_close,
    healthy_auth,
    acknowledged_watch_loss,
)


async def run_scenario(scenario):
    peer = Peer()
    loop = asyncio.get_running_loop()

    def report_exception(loop, context):
        if context.get("message") != "Unclosed ClusterNode object":
            loop.default_exception_handler(context)

    # Some failing versions leave exactly this known resource-warning diagnostic
    # when the startup node is collected. The runner observes the leak explicitly.
    loop.set_exception_handler(report_exception)
    # Dispose any streams the unpatched client strands, after measuring the result.
    with patch("asyncio.open_connection", peer.open_connection):
        try:
            return await scenario(peer)
        finally:
            for stream in peer.streams:
                stream.close()
            gc.collect()  # release traceback-held clients while this handler is installed


def main():
    print(
        json.dumps(
            {
                scenario.__name__: asyncio.run(run_scenario(scenario))
                for scenario in SCENARIOS
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
