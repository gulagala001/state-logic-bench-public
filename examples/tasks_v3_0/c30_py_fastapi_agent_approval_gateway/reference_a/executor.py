"""Synchronous HTTP to the executor, with an explicit missing-receipt result."""

import json
from urllib.parse import quote

import httpx


class ExecutorUnavailable(Exception):
    pass


class ExecutorClient:
    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._http = httpx.Client(timeout=0.35, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def lookup(self, call_id: str) -> object | None:
        return self._request(
            "GET", f"/executions/{quote(call_id, safe='')}", missing_ok=True
        )

    def execute(self, call_id: str, tool: str, arguments_json: str) -> object:
        payload = {"id": call_id, "tool": tool, "arguments": json.loads(arguments_json)}
        return self._request("POST", "/execute", payload=payload)

    def _request(
        self, method: str, path: str, *, payload: dict | None = None, missing_ok: bool = False
    ) -> object | None:
        try:
            kwargs = {} if payload is None else {
                "content": json.dumps(payload).encode("ascii"),
                "headers": {"Content-Type": "application/json"},
            }
            response = self._http.request(method, self._base_url + path, **kwargs)
            if missing_ok and response.status_code == 404:
                return None
            response.raise_for_status()
            receipt = response.json()
            if not isinstance(receipt, dict) or receipt.get("execution_id") is None:
                raise ValueError("missing execution_id in executor receipt")
            return receipt["execution_id"]
        except (httpx.HTTPError, ValueError) as exc:
            raise ExecutorUnavailable(str(exc)) from exc
