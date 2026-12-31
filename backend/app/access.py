"""Who may change things in noted: visitors from the public address read, the administrator changes.

The public proxy (proxy_server/conf/route-noted.conf) asks the sign-in service about every request and tells noted the
answer in one header, always, whatever the client sent:

    X-Noted-Access: proxy 202    the administrator is signed in
    X-Noted-Access: proxy ...    anything else: a visitor (no session, another account, sign-in service down)

A request without the header did not come through the public proxy (this machine, the other containers) and is not
limited here. A visitor may read everything and ask the assistant; what is refused is refused in this file only:
the calls that change something, the live events that edit or run code, the debugger, the MCP server, and the
assistant's tools that write.
"""

import json
from contextvars import ContextVar

import socketio

HEADER = b"x-noted-access"
ADMIN = "proxy 202"
MESSAGE = "Only the administrator can change things here. Sign in to continue."

_visitor: ContextVar[bool] = ContextVar("noted_visitor", default=False)

# POST calls that only read, or that only work on what the caller sent. Every other POST, PUT, PATCH and DELETE is a
# change: a new route is refused to visitors until it is listed here.
READING_POSTS = frozenset({
    "/api/dvc/status", "/api/dvc/cloud-status", "/api/dvc/file-history",
    "/api/git/repo/status", "/api/git/repo/log", "/api/git/repo/diff", "/api/git/repo/branches",
    "/api/git/repo/show", "/api/git/repo/credentials", "/api/git/repo/remotes", "/api/git/repo/remote-branches",
    "/api/git/repo/tags",
    "/api/minio/objects", "/api/minio/object-metadata", "/api/minio/bucket-stats",
    "/api/export/word", "/api/export/markdown", "/api/export/html",
    "/api/hydra/compose", "/api/hydra/compose-mlflow", "/api/hydra/load-bundle",
    "/api/registry/models/compare", "/api/serving/predict", "/api/health/services/refresh",
    "/api/lsp/hover", "/api/lsp/notebook/hover", "/api/lsp/notebook/complete", "/api/lsp/fixes",
    "/api/lsp/fix-one", "/api/lsp/organize-imports", "/api/lsp/format",
    "/api/llm/chat", "/api/llm/kg_answer/stream", "/api/llm/access-key/verify",
})
# The graph's questions: /api/graph/research/<domain>/<one of these>
GRAPH_QUESTIONS = ("query", "retrieve", "query/stream", "synthesize/stream")

# Live events a visitor may send. The others edit a notebook, run code or drive a terminal.
READING_EVENTS = frozenset({
    "connect", "disconnect", "heartbeat", "notebook:open", "notebook:close", "notebook:relint",
})

# The assistant's tools that are not marked as writing in app/mcp/tools.py but start or decide lasting work.
ALSO_WRITING_TOOLS = frozenset({
    "undo_last_change", "request_new_tool", "request_new_research", "submit_research_decision",
})


def is_visitor() -> bool:
    """Whether the request being answered came from a visitor."""
    return _visitor.get()


def visitor_header(value: str | None) -> bool:
    return value is not None and value.strip() != ADMIN


def tool_refused(name: str) -> bool:
    """Whether the assistant must not run this tool for the person asking."""
    if not is_visitor():
        return False
    from app.mcp.tools import is_write_tier
    return name in ALSO_WRITING_TOOLS or is_write_tier(name)


def allowed(method: str, path: str) -> bool:
    """Whether a visitor may make this call."""
    if path == "/mcp" or path.startswith("/mcp/"):
        return False
    if method in ("GET", "HEAD", "OPTIONS"):
        return True
    if method == "POST":
        if path in READING_POSTS:
            return True
        parts = path.split("/", 5)      # '', api, graph, research, <domain>, <question>
        return parts[1:4] == ["api", "graph", "research"] and len(parts) == 6 and parts[5] in GRAPH_QUESTIONS
    # A visitor starting a new conversation clears their own.
    return method == "DELETE" and path.startswith("/api/llm/history/")


class AccessGate:
    """In front of the whole application, so a route cannot be added outside it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        values = [v.decode("latin-1") for k, v in scope["headers"] if k == HEADER]
        visitor = visitor_header(values[-1] if values else None)
        token = _visitor.set(visitor)
        try:
            path = scope["path"]
            if visitor and not path.startswith("/socket.io/"):      # its events are checked one by one, below
                if scope["type"] == "websocket":
                    if path != "/ws/lsp":                           # the debuggers run code
                        await receive()
                        return await send({"type": "websocket.close", "code": 1008, "reason": "Sign in required"})
                elif not allowed(scope["method"], path):
                    body = json.dumps({"detail": MESSAGE, "code": "SIGN_IN_REQUIRED"}).encode()
                    await send({"type": "http.response.start", "status": 403, "headers": [
                        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                        (b"x-noted-sign-in", b"required")]})
                    return await send({"type": "http.response.body", "body": body})
            await self.app(scope, receive, send)
        finally:
            _visitor.reset(token)


class GatedServer(socketio.AsyncServer):
    """The live connection: a visitor's events that change something are answered with 'access:denied'."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visitors: set[str] = set()

    def on(self, event, handler=None, namespace=None):
        def register(fn):
            super(GatedServer, self).on(event, self._gated(event, fn), namespace)
            return fn
        return register if handler is None else register(handler)

    def _gated(self, event, fn):
        if event == "connect":
            async def connect(sid, environ, *_auth):
                if visitor_header(environ.get("HTTP_X_NOTED_ACCESS")):
                    self.visitors.add(sid)
                return await fn(sid, environ)
            return connect
        if event == "disconnect":
            async def disconnect(sid, *_reason):
                self.visitors.discard(sid)
                return await fn(sid)
            return disconnect
        if event in READING_EVENTS:
            return fn

        async def gated(sid, *data):
            if sid in self.visitors:
                return await self.emit("access:denied", {"event": event, "message": MESSAGE}, to=sid)
            return await fn(sid, *data)
        return gated
