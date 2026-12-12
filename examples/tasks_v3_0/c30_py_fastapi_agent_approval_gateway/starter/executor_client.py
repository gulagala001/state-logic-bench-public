import json
from urllib.request import Request, urlopen


class ExecutorClient:
    def __init__(self, base_url: str) -> None:
        self.execute_url = base_url.rstrip("/") + "/execute"

    def execute(self, call_id: str, tool: str, arguments: dict):
        request = Request(
            self.execute_url,
            data=json.dumps({"id": call_id, "tool": tool, "arguments": arguments}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=0.8) as response:
            receipt = json.load(response)
        if not isinstance(receipt, dict) or receipt.get("execution_id") is None:
            raise ValueError("executor did not return an execution_id")
        return receipt["execution_id"]
