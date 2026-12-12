import anyio
import httpx
from fastapi import Depends, FastAPI


def test_dependency_lifetime():
    async def exercise():
        app = FastAPI()
        loan = []
        server = anyio.CancelScope()

        async def borrow():
            loan.append("checked out")
            try:
                yield
            finally:
                await anyio.sleep(0)
                loan.pop()

        @app.get("/", dependencies=[Depends(borrow)])
        async def handle():
            server.cancel()
            await anyio.sleep(0)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            with server:
                await client.get("http://example.test/")
        assert server.cancelled_caught
        assert not loan, "cancelled request left its loan outstanding"

    anyio.run(exercise)
