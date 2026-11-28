import asyncio
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .registry import TOOLS


class ToolFailure(RuntimeError):
    """The caller must stop this email when the tool cannot establish a safe result."""


class Retryable(ToolFailure):
    def __init__(self, reason: str, *, malformed=False, wait=0.0):
        super().__init__(reason)
        self.malformed = malformed
        self.wait = wait


def segment(value) -> str:
    value = str(value)
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("Invalid record identifier")
    return quote(value, safe="")


class SandboxClient:
    def __init__(self, port: int, timeout: float):
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                      timeout=timeout, follow_redirects=False)
        self.timeout = timeout

    async def close(self):
        await self.http.aclose()

    async def call(self, name, thread, args, recipient=None, verified=None):
        tool = TOOLS[name]
        data = args.model_dump(mode="json", exclude_none=True)
        path = tool.path
        if "{id}" in path:
            path = path.format(id=segment(data.pop("id")))
            if name == "calendar.get_event":
                data["thread_id"] = thread
        elif "{thread_id}" in path:
            path = path.format(thread_id=segment(thread))
        elif thread:
            data["thread_id"] = thread
        if name == "mail.list_unprocessed":
            data = {"unprocessed": 1}
        if name == "mail.send_reply":
            data["expected_recipient"] = recipient
            if verified is not None:
                data["expected_hold"] = verified.model_dump(mode="json", include={"id", "start", "end"})

        try:
            async with asyncio.timeout(self.timeout):
                if tool.tier == "read":
                    response = await self.http.get(path, params=data)
                else:
                    response = await self.http.post(path, json=data)
        except (TimeoutError, httpx.TransportError) as exc:
            raise Retryable(type(exc).__name__) from None
        if response.status_code == 429:
            value = response.headers.get("Retry-After", "")
            wait = float(value) if value.isascii() and value.isdecimal() else 0
            raise Retryable("HTTP 429", wait=wait)
        if response.status_code >= 500:
            raise Retryable(f"HTTP {response.status_code}")
        if not response.is_success:
            raise ToolFailure(f"HTTP {response.status_code}")
        try:
            result = tool.response.validate_json(response.content, strict=True)
        except ValidationError:
            raise Retryable("Invalid tool response", malformed=True) from None

        records = result if isinstance(result, list) else [result]
        for record in records:
            if name != "mail.list_unprocessed" and getattr(record, "thread_id", thread) != thread:
                raise Retryable("Response belongs to another thread", malformed=True)
            if hasattr(args, "id") and record.id != args.id:
                raise Retryable("Response identifier mismatch", malformed=True)
            if hasattr(args, "key") and record.key != args.key:
                raise Retryable("Response booking key mismatch", malformed=True)
        if name in ("mail.save_draft", "mail.send_reply"):
            kind = "sent" if name == "mail.send_reply" else "draft"
            if result.kind != kind or result.body != args.body:
                raise Retryable("Reply read-back mismatch", malformed=True)
            if kind == "sent" and result.recipient != recipient:
                raise Retryable("Reply recipient mismatch", malformed=True)
        return result
