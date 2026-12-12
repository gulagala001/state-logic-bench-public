"""Minimal public API examples; no server, event-loop plugin or internet needed."""

import asyncio

import pytest

from vdirsyncer.storage.filesystem import FilesystemStorage
from vdirsyncer.sync import sync
from vdirsyncer.sync.exceptions import SyncConflict
from vdirsyncer.sync.status import SqliteStatus
from vdirsyncer.vobject import Item


def card(name):
    return Item(f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:desk\r\nFN:{name}\r\nN:Lee;;;;\r\nEND:VCARD\r\n")


def test_rollout(tmp_path):
    async def scenario():
        books = []
        for label in ("home", "office"):
            d = tmp_path / label
            d.mkdir()
            books.append(FilesystemStorage(path=str(d), fileext=".vcf"))
        a, b = books
        await a.upload(card("Sam"))

        async def run(mode=None):
            state = SqliteStatus(str(tmp_path / "contacts.db"))
            try:
                await sync(a, b, state, conflict_resolution=mode)
            finally:
                state.close()

        await run()
        for storage, name in ((a, "Sam A"), (b, "Sam B")):
            item, tag = await storage.get("desk.vcf")
            assert item.raw == card("Sam").raw
            await storage.update("desk.vcf", card(name), tag)
        with pytest.raises(SyncConflict):
            await run()
        await run("b wins")
        assert (await a.get("desk.vcf"))[0].raw == card("Sam B").raw

    asyncio.run(scenario())
