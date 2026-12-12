"""Run the staged async client against an in-process RESP3 cluster peer."""
import asyncio
import errno
import json
from contextlib import asynccontextmanager

from redis.asyncio import RedisCluster
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.event import (
    AsyncAfterSlotsCacheRefreshEvent,
    EventDispatcher,
    MaintenanceStartedEvent,
)
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.maint_notifications import MaintNotificationsConfig


HOST = "127.0.0.1"
SOURCE, BYSTANDER, DEST = 7101, 7102, 7103
BASELINE, RELAXED = 2, 30
CRLF = b"\r\n"


def resp(value):
    """Encode the peer's RESP3 data (no client/parser code reused)."""
    if isinstance(value, str):
        data = value.encode()
        return b"$%d\r\n" % len(data) + data + CRLF
    if isinstance(value, int):
        return b":%d\r\n" % value
    if isinstance(value, dict):
        pairs = (resp(k) + resp(v) for k, v in value.items())
        return b"%%%d\r\n" % len(value) + b"".join(pairs)
    return b"*%d\r\n" % len(value) + b"".join(map(resp, value))


def request(buf):
    """Read one array of bulk strings, or wait for the rest of the write."""
    end = buf.find(CRLF)
    if end == -1:
        return None
    assert buf.startswith(b"*"), buf
    count = int(buf[1:end])
    args, pos = [], end + 2
    for _ in range(count):
        end = buf.find(CRLF, pos)
        if end == -1:
            return None
        assert buf[pos:pos + 1] == b"$", buf
        n = int(buf[pos + 1:end])
        pos = end + 2 + n + 2
        if len(buf) < pos:
            return None
        assert buf[pos - 2:pos] == CRLF
        args.append(buf[end + 2:pos - 2].decode())
    return args, pos


class Link(asyncio.Transport):
    """Standard asyncio byte transport; StreamReader/Writer and Redis are real."""

    def __init__(self, peers, port, protocol):
        super().__init__(extra={"peername": (HOST, port)})
        self.peers, self.port, self.protocol = peers, port, protocol
        self.pending = b""
        self.closed = False

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True
            self.protocol.connection_lost(None)

    def write(self, data):
        assert not self.closed
        self.pending += data
        while (item := request(self.pending)) is not None:
            args, n = item
            self.pending = self.pending[n:]
            self.protocol.data_received(self.peers.reply(self.port, args))


class MemoryLoop(asyncio.SelectorEventLoop):
    async def create_connection(self, protocol_factory, host, port, **kwargs):
        assert host == HOST and port in {SOURCE, BYSTANDER, DEST}, (host, port)
        if port in self.peers.offline:
            self.peers.refused.append(port)
            raise ConnectionRefusedError(errno.ECONNREFUSED, "retired node")
        protocol = protocol_factory()
        link = Link(self.peers, port, protocol)
        self.peers.links.append(link)
        protocol.connection_made(link)
        return link, protocol


class Peers:
    def __init__(self):
        self.layout = [(0, 8191, SOURCE), (8192, 12287, BYSTANDER), (12288, 16383, DEST)]
        self.links, self.refused = [], []
        self.offline, self.notice = set(), {}

    def new_map(self, full):
        changed = [(0, 8191, DEST)] if full else [(0, 4095, SOURCE), (4096, 8191, DEST)]
        self.layout = changed + self.layout[1:]

    def retire(self):
        self.offline.add(SOURCE)
        for link in self.links:
            if link.port == SOURCE:
                link.close()

    def reply(self, port, args):
        cmd = args[0].upper()
        if cmd == "HELLO":
            return resp({"proto": 3, "mode": "cluster"})
        if cmd == "CLIENT" and args[1].upper() in {"MAINT_NOTIFICATIONS", "SETINFO"}:
            return b"+OK\r\n"
        if cmd == "CLUSTER" and args[1].upper() == "SLOTS":
            return resp([[lo, hi, [HOST, owner, f"{owner:040x}"]] for lo, hi, owner in self.layout])
        if cmd == "COMMAND" and len(args) == 1:
            return resp([
                ["get", 2, ["readonly"], 1, 1, 1, ["@read"]],
                ["xread", -4, ["readonly", "movablekeys"], 0, 0, 0, ["@read"]],
            ])
        if cmd == "COMMAND" and args[1].upper() == "GETKEYS":
            assert args[2:] == ["XREAD", "STREAMS", "alerts", "0-0"], args
            return resp(["alerts"])
        if cmd == "PING":
            notice = self.notice.pop(port, None)
            push = b">" + resp(notice)[1:] if notice else b""
            return push + b"+PONG\r\n"
        if cmd in {"GET", "XREAD"}:
            # The two fixture keys, report (4432) and alerts (4569), move
            # together. Reject a request at a node that cannot serve its key.
            slot = 4432 if cmd == "GET" else 4569
            owner = next(owner for lo, hi, owner in self.layout if lo <= slot <= hi)
            if port != owner:
                return f"-MOVED {slot} {HOST}:{owner}\r\n".encode()
            if cmd == "GET" and args[1:] == ["report"]:
                return resp("available")
            if cmd == "XREAD" and args[1:] == ["STREAMS", "alerts", "0-0"]:
                return resp({"alerts": [["1-0", ["status", "available"]]]})
        raise AssertionError(f"unexpected wire command: {args!r}")


class Starts:
    def __init__(self):
        self.events = []

    def listen(self, event):
        self.events.append(event)


class Refresh:
    def __init__(self):
        self.seen = asyncio.Event()

    async def listen(self, event):
        self.seen.set()


class Case:
    def __init__(self):
        self.peers, self.starts, self.refresh = Peers(), Starts(), Refresh()
        asyncio.get_running_loop().peers = self.peers
        self.client = RedisCluster(
            host=HOST, port=BYSTANDER, protocol=3, driver_info=None,
            dynamic_startup_nodes=False,
            decode_responses=True, legacy_responses=False, retry=Retry(NoBackoff(), 0),
            socket_timeout=BASELINE,
            maint_notifications_config=MaintNotificationsConfig(
                enabled=True, relaxed_timeout=RELAXED,
                event_dispatcher=EventDispatcher({MaintenanceStartedEvent: [self.starts]}),
            ),
            event_dispatcher=EventDispatcher({AsyncAfterSlotsCacheRefreshEvent: [self.refresh]}),
        )

    async def deliver(self, reader, notice):
        self.peers.notice[reader] = notice
        node = self.client.get_node(host=HOST, port=reader)
        assert await self.client.execute_command("PING", target_nodes=node)
        assert reader not in self.peers.notice

    async def start(self, reader):
        await self.deliver(reader, ["SMIGRATING", 41, "4096-8191"])
        event, = self.starts.events
        conn = event.connection
        assert conn.port == reader and conn.socket_timeout == RELAXED
        return conn

    @staticmethod
    def completion(full=False):
        slots = "0-8191" if full else "4096-8191"
        return ["SMIGRATED", 42, [[f"{HOST}:{SOURCE}", f"{HOST}:{DEST}", slots]]]

    async def migrate(self, reader, full=False):
        self.peers.new_map(full)
        await self.deliver(reader, self.completion(full))
        # Wait for the public refresh event, not private background tasks or a
        # guess at how many loop turns a topology update will consume.
        await asyncio.wait_for(self.refresh.seen.wait(), 2)
        assert self.client.get_node_from_key("alerts").port == DEST


@asynccontextmanager
async def session():
    case = Case()
    async with case.client:
        assert case.client.get_node_from_key("alerts").port == SOURCE
        case.refresh.seen.clear()  # the initial discovery is not the migration
        yield case


def deadline(conn):
    return {BASELINE: "CONFIGURED_TIMEOUT", RELAXED: "MAINTENANCE_TIMEOUT"}[conn.socket_timeout]


async def timeout_case(reader, action):
    async with session() as case:
        conn = await case.start(reader)
        if action == "same_reader":
            await case.migrate(reader)
        elif action in {"other_reader", "delayed_copy"}:
            await case.migrate(DEST)
            if action == "delayed_copy":
                await case.deliver(reader, case.completion())
        elif action == "disconnect":
            await conn.disconnect()
            await conn.connect()
            await conn.send_command("PING")
            assert await conn.read_response() == "PONG"
        else:
            assert action == "start_only"
        return deadline(conn)


async def read_case(full, stream):
    async with session() as case:
        await case.migrate(BYSTANDER, full=full)
        if full:
            assert case.client.get_node(host=HOST, port=SOURCE) is None
            case.peers.retire()
        try:
            if stream:
                rows = await case.client.xread({"alerts": "0-0"})
                assert rows == {"alerts": [("1-0", {"status": "available"})]}, rows
            else:
                assert await case.client.get("report") == "available"
        except RedisConnectionError:
            if SOURCE not in case.peers.refused:
                raise
            return "READ_FAILED_RETIRED_ENDPOINT"
        return "READ_OK"


async def run():
    return {
        "source_keeps_slots": await timeout_case(SOURCE, "same_reader"),
        "bystander_reads_finish": await timeout_case(BYSTANDER, "same_reader"),
        "late_copy_on_bystander": await timeout_case(BYSTANDER, "delayed_copy"),
        "start_without_finish": await timeout_case(BYSTANDER, "start_only"),
        "finish_seen_elsewhere": await timeout_case(BYSTANDER, "other_reader"),
        "close_during_migration": await timeout_case(BYSTANDER, "disconnect"),
        "xread_after_retirement": await read_case(full=True, stream=True),
        "xread_after_partial_move": await read_case(full=False, stream=True),
        "get_after_retirement": await read_case(full=True, stream=False),
    }


if __name__ == "__main__":
    with asyncio.Runner(loop_factory=MemoryLoop) as runner:
        print(json.dumps(runner.run(run())))
