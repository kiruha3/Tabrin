from threading import Lock
from time import perf_counter, time
from typing import Literal
from uuid import uuid4
from weakref import WeakKeyDictionary

from fastapi import Request, Response
from pydantic import BaseModel, Field
from starlette.datastructures import Headers


BROWSER_PATHS = {"/api/observe", "/api/act", "/api/article", "/api/screenshot"}
WATCHED_PATHS = BROWSER_PATHS | {"/api/quick", "/api/desktop/screenshot", "/api/control"}
MAX_REPLY = 32 * 1024 * 1024
browser_replies = WeakKeyDictionary()


class FeedQuery(BaseModel):
    scope: Literal["browser", "desktop", "dexter"]
    after: str = Field(default="", max_length=32)


class LatestReply:
    def __init__(self):
        self.lock = Lock()
        self.body = None
        self.headers = {}
        self.available = None

    def publish(self, path, status, mime, body, started, *, available=None):
        headers = {
            "Content-Type": mime,
            "X-Reply-Id": uuid4().hex,
            "X-Reply-Path": path,
            "X-Reply-Status": str(status),
            "X-Reply-Time": str(round(time() * 1000)),
            "X-Reply-Ms": str(round((perf_counter() - started) * 1000, 1)),
        }
        with self.lock:
            self.available = available
            self.body = body
            self.headers = headers

    def read(self, after):
        with self.lock:
            if self.available is not None and not self.available():
                self.body = self.available = None
                self.headers = {}
            headers, body = self.headers, self.body
        if not headers:
            return Response(status_code=204)
        if body is None:
            return Response(status_code=413)
        if after == headers["X-Reply-Id"]:
            return Response(status_code=204, headers={"X-Reply-Id": after})
        return Response(body, headers=headers)


def browser_reply(browser):
    if browser not in browser_replies:
        browser_replies[browser] = LatestReply()
    return browser_replies[browser]


class CaptureReplies:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path")
        if scope["type"] != "http" or path not in WATCHED_PATHS:
            return await self.app(scope, receive, send)

        started = perf_counter()
        request = Request(scope)
        browser = request.app.state.sessions.get(request.query_params.get("session", "main"))
        if path in BROWSER_PATHS and browser and browser.control_owner == "agent":
            request.state.reply = browser_reply(browser)
        chunks = []
        size = 0
        status = 0
        mime = ""

        async def capture(message):
            nonlocal status, mime, size
            if message["type"] == "http.response.start":
                status = message["status"]
                mime = Headers(scope=message).get("content-type", "")
                if path == "/api/control" and status == 200 and browser and browser.control_owner == "human":
                    browser_replies.pop(browser, None)
            elif message["type"] == "http.response.body" and status in (200, 409, 503):
                reply = getattr(request.state, "reply", None)
                if reply and mime in ("application/json", "image/jpeg", "image/png"):
                    part = message.get("body", b"")
                    size += len(part)
                    if part and size <= MAX_REPLY:
                        chunks.append(part)
                    if not message.get("more_body"):
                        body = b"".join(chunks) if size <= MAX_REPLY else None
                        reply.publish(path, status, mime, body, started,
                                      available=getattr(request.state, "frame_available", None))
            await send(message)

        await self.app(scope, receive, capture)
