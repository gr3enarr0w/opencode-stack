"""Bind the actual gateway ingress bytes to an owned provider reservation."""

from contextvars import ContextVar
from hashlib import sha256
from hmac import compare_digest

OPERATION_HEADER = "x-opencode-owned-operation"
REQUEST_HEADER = "x-opencode-owned-request"
CHAT_PATHS = frozenset({b"/chat/completions", b"/v1/chat/completions"})
MAX_BODY = 8 * 1024 * 1024
bound_request = ContextVar("owned_provider_bound_request", default=None)


def request_digest(method, path, body):
    return sha256(method + b"\0" + path + b"\0" + body).hexdigest()


class OwnedBodyBinding:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = [(name.lower().decode("ascii", "replace"), value)
                   for name, value in scope.get("headers", ())]
        operations = [value for name, value in headers if name == OPERATION_HEADER]
        digests = [value for name, value in headers if name == REQUEST_HEADER]
        if not operations and not digests:
            return await self.app(scope, receive, send)
        path = scope.get("raw_path") or scope["path"].encode()
        if (len(operations) != 1 or len(digests) != 1 or scope["method"] != "POST"
                or path not in CHAT_PATHS or scope.get("query_string")):
            return await self._deny(send)
        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.extend(message.get("body", b""))
            if len(chunks) > MAX_BODY:
                return await self._deny(send)
            if not message.get("more_body"):
                break
        body = bytes(chunks)
        digest = request_digest(b"POST", path, body)
        if not compare_digest(digest.encode(), digests[0]):
            return await self._deny(send)

        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        identity = (operations[0].decode("ascii", "replace"), digest)
        token = bound_request.set(identity)
        try:
            return await self.app(scope, replay, send)
        finally:
            bound_request.reset(token)

    @staticmethod
    async def _deny(send):
        await send({"type": "http.response.start", "status": 409,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"error":{"message":"Owned request binding rejected"}}'})
