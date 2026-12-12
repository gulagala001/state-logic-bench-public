"""Observe in-process ASGI calls against the source tree on PYTHONPATH."""

import json

import anyio
from fastapi import Depends, FastAPI


async def observe(stage, *, lifetimes=("request",), transport="http", release="async"):
    app = FastAPI()
    server = anyio.CancelScope()
    acquired, released = [], []

    def resource(name):
        async def dependency():
            if stage == "entry":
                server.cancel()
                await anyio.sleep(0)
            acquired.append(name)
            try:
                yield
            finally:
                if stage == f"{name}_exit":
                    server.cancel()
                if release == "shielded":
                    with anyio.CancelScope(shield=True):
                        await anyio.sleep(0)
                elif release == "async":
                    await anyio.sleep(0)
                released.append(name)

        return Depends(dependency, scope=name)

    async def prerequisite():
        if stage == "prerequisite":
            server.cancel()
            await anyio.sleep(0)

    async def endpoint():
        if stage == "handler":
            server.cancel()
            await anyio.sleep(0)
        if stage == "local":
            with anyio.CancelScope() as local:
                local.cancel()
                await anyio.sleep(0)
            assert local.cancelled_caught
        if stage == "error":
            raise ValueError("application error")
        return {"ok": True}

    route = app.websocket if transport == "websocket" else app.get
    route("/", dependencies=[*(resource(name) for name in lifetimes), Depends(prerequisite)])(endpoint)

    async def receive():
        raise AssertionError("no input expected")

    async def send(message):
        if stage == "body" and message["type"] == "http.response.body":
            server.cancel()
            await anyio.sleep(0)

    scope = {"type": transport, "http_version": "1.1", "method": "GET", "path": "/",
             "query_string": b"", "headers": [], "scheme": "http", "root_path": ""}
    try:
        with server:
            await app(scope, receive, send)
    except ValueError as exc:
        assert stage == "error" and str(exc) == "application error"
    else:
        assert stage != "error"
    assert server.cancelled_caught == (stage not in {"normal", "error", "local"})
    assert acquired == ([] if stage == "entry" else list(lifetimes))
    if not acquired:
        return "NOT_ACQUIRED"
    if len(acquired) == 1:
        return {(): "UNRELEASED", lifetimes: "RELEASED"}[tuple(released)]
    return {
        (): "NEITHER_RELEASED",
        ("function",): "FUNCTION_ONLY",
        ("request",): "REQUEST_ONLY",
        ("function", "request"): "BOTH_RELEASED",
    }[tuple(released)]


async def main():
    pair = ("request", "function")
    return {
        "browser_aborts": await observe("handler"),
        "entry_interrupted": await observe("entry"),
        "short_lifetime": await observe("handler", lifetimes=("function",)),
        "serial_release": await observe("handler", release="inline"),
        "channel_preflight": await observe("prerequisite", transport="websocket"),
        "owner_shields": await observe("handler", release="shielded"),
        "partial_send": await observe("body", lifetimes=pair),
        "handler_recovers": await observe("local", lifetimes=pair),
        "late_withdrawal": await observe("request_exit", lifetimes=pair),
        "early_withdrawal": await observe("function_exit", lifetimes=pair),
        "handler_raises": await observe("error", lifetimes=pair),
        "reverse_registration": await observe("normal", lifetimes=pair[::-1]),
    }


if __name__ == "__main__":
    print(json.dumps(anyio.run(main)))
