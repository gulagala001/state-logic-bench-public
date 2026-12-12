import asyncio
from unittest.mock import AsyncMock, Mock, patch

from redis.asyncio import Connection
from redis.maint_notifications import MaintNotificationsConfig


def test_slb_repro_smigrated_reset():
    async def read_through_migration():
        # This socket belongs to a node that stays in the cluster.
        conn = Connection(
            host="127.0.0.3", protocol=3, socket_timeout=2, driver_info=None,
            maint_notifications_config=MaintNotificationsConfig(enabled=True, relaxed_timeout=30),
            oss_cluster_maint_notifications_handler=AsyncMock(),
        )
        incoming = asyncio.StreamReader()
        incoming.feed_data(
            b"%1\r\n+proto\r\n:3\r\n+OK\r\n"  # HELLO and maintenance opt-in
            b">3\r\n+SMIGRATING\r\n:1\r\n+1-10\r\n+PONG\r\n"
            b">3\r\n+SMIGRATED\r\n:1\r\n*1\r\n*3\r\n"
            b"+127.0.0.1:6379\r\n+127.0.0.2:6379\r\n+1-10\r\n+PONG\r\n"
        )
        writer = Mock(spec=asyncio.StreamWriter)
        writer.transport.is_closing.return_value = False
        writer.transport.get_extra_info.return_value = None
        with patch("asyncio.open_connection", return_value=(incoming, writer)):
            await conn.connect()
            try:
                for expected_timeout in (30, 2):
                    await conn.send_command("PING")
                    assert await conn.read_response() == b"PONG"
                    assert conn.socket_timeout == expected_timeout
            finally:
                await conn.disconnect()

    asyncio.run(read_through_migration())
