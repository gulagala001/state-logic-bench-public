"""Probe actual pooled TCP traffic in the workspace, with no Redis daemon."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import redis.asyncio.sentinel as sentinel


class Endpoint:
    """Tiny RESP2 peer: a probe identifies both the node and the TCP session."""

    def __init__(self, label: str):
        self.label = label
        self.sessions = 0
        self.handlers = set()

    def accept(self, reader, writer):
        self.sessions += 1
        marker = f"{self.label}:{self.sessions}".encode()
        task = asyncio.create_task(self.serve(reader, writer, marker))
        self.handlers.add(task)

    async def serve(self, reader, writer, marker):
        try:
            while header := await reader.readline():
                assert header.startswith(b"*")
                args = []
                for _ in range(int(header[1:])):
                    length = await reader.readline()
                    assert length.startswith(b"$")
                    arg = await reader.readexactly(int(length[1:]) + 2)
                    assert arg.endswith(b"\r\n")
                    args.append(arg[:-2])
                if args == [b"GET", b"endpoint-session"]:
                    writer.write(b"$%d\r\n%s\r\n" % (len(marker), marker))
                else:
                    raise AssertionError(f"unexpected command: {args!r}")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    @asynccontextmanager
    async def listen(self):
        server = await asyncio.start_server(self.accept, "127.0.0.1", 0)
        try:
            yield server.sockets[0].getsockname()
        finally:
            server.close()
            await server.wait_closed()
            await asyncio.gather(*self.handlers)


@dataclass
class Discovery:
    address: tuple[str, int]

    async def discover_master(self, service_name):
        assert service_name == "example"
        return self.address


def master_pool(discovery):
    return sentinel.SentinelConnectionPool(
        "example", discovery, protocol=2, driver_info=None, socket_timeout=2,
    )


@asynccontextmanager
async def borrowed(pool):
    connection = await pool.get_connection()
    try:
        yield connection
    finally:
        await pool.release(connection)


async def probe(connection):
    await connection.send_command("GET", "endpoint-session")
    return (await connection.read_response()).decode()


def node(marker):
    label, session = marker.split(":")
    assert label in ("A", "B", "C") and int(session) > 0, marker
    return label


async def pooled_probe(pool):
    async with borrowed(pool) as connection:
        return await probe(connection)


async def late_return_next_checkout(pool, discovery, b, c):
    async with borrowed(pool) as old:
        assert node(await probe(old)) == "A"
        discovery.address = b
        assert node(await pooled_probe(pool)) == "B"
    return {"A": "NEXT_AT_A", "B": "NEXT_AT_B"}[node(await pooled_probe(pool))]


async def old_returned_first(pool, discovery, b, c):
    # Return A while the B session is still borrowed, then return B too.
    old = await pool.get_connection()
    try:
        assert node(await probe(old)) == "A"
        discovery.address = b
        new = await pool.get_connection()
    finally:
        await pool.release(old)
    try:
        assert node(await probe(new)) == "B"
    finally:
        await pool.release(new)
    async with borrowed(pool) as first, borrowed(pool) as second:
        targets = node(await probe(first)) + node(await probe(second))
    return {"BA": "PAIR_AT_B_A", "BB": "PAIR_AT_B_B"}[targets]


async def two_old_checkouts_return(pool, discovery, b, c):
    async with borrowed(pool) as first, borrowed(pool) as second:
        a1, a2 = await probe(first), await probe(second)
        assert node(a1) == node(a2) == "A" and a1 != a2
        discovery.address = b
        assert node(await pooled_probe(pool)) == "B"
    async with borrowed(pool) as first, borrowed(pool) as second:
        targets = node(await probe(first)) + node(await probe(second))
    return {"AA": "PAIR_AT_A_A", "BB": "PAIR_AT_B_B"}[targets]


async def return_after_two_switches(pool, discovery, b, c):
    async with borrowed(pool) as old:
        assert node(await probe(old)) == "A"
        discovery.address = b
        async with borrowed(pool) as middle:
            assert node(await probe(middle)) == "B"
            discovery.address = c
            assert node(await pooled_probe(pool)) == "C"
    return {"A": "NEXT_AT_A", "C": "NEXT_AT_C"}[node(await pooled_probe(pool))]


async def unchanged_master(pool, discovery, b, c):
    first = await pooled_probe(pool)
    assert node(first) == "A"
    assert await pool.get_master_address() == discovery.address
    assert await pooled_probe(pool) == first
    return "SAME_A_SESSION"


async def unobserved_switch(pool, discovery, b, c):
    first = await pooled_probe(pool)
    assert node(first) == "A"
    discovery.address = b
    assert await pooled_probe(pool) == first
    return "SAME_A_SESSION"


async def fresh_pool_after_switch(pool, discovery, b, c):
    async with borrowed(pool) as old:
        assert node(await probe(old)) == "A"
        discovery.address = b
        async with master_pool(discovery) as fresh:
            assert node(await pooled_probe(fresh)) == "B"
    return "FRESH_AT_B"


async def observed_switch_idle_socket(pool, discovery, b, c):
    assert node(await pooled_probe(pool)) == "A"
    discovery.address = b
    assert await pool.get_master_address() == b
    assert node(await pooled_probe(pool)) == "B"
    return "NEXT_AT_B"


async def observed_switch_held_socket(pool, discovery, b, c):
    async with borrowed(pool) as old:
        first = await probe(old)
        assert node(first) == "A"
        discovery.address = b
        assert node(await pooled_probe(pool)) == "B"
        assert await probe(old) == first
    return "SAME_A_SESSION"


async def reelect_original_before_return(pool, discovery, b, c):
    a = discovery.address
    async with borrowed(pool) as old:
        first = await probe(old)
        assert node(first) == "A"
        discovery.address = b
        assert node(await pooled_probe(pool)) == "B"
        discovery.address = a
        assert await pool.get_master_address() == a
    assert await pooled_probe(pool) == first
    return "SAME_A_SESSION"


async def observe():
    source = Path(sentinel.__file__).resolve()
    assert source == Path.cwd() / "redis/asyncio/sentinel.py", source
    scenarios = (
        late_return_next_checkout, old_returned_first, two_old_checkouts_return,
        return_after_two_switches, unchanged_master, unobserved_switch,
        fresh_pool_after_switch, observed_switch_idle_socket, observed_switch_held_socket,
        reelect_original_before_return,
    )
    outputs = {}
    async with (
        Endpoint("A").listen() as a,
        Endpoint("B").listen() as b,
        Endpoint("C").listen() as c,
    ):
        for run in scenarios:
            discovery = Discovery(a)
            async with master_pool(discovery) as pool:
                outputs[run.__name__] = await run(pool, discovery, b, c)
    return outputs


async def main():
    async with asyncio.timeout(8):
        print(json.dumps(await observe()))


if __name__ == "__main__":
    asyncio.run(main())
