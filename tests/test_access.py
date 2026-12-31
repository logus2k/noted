"""A visitor from the public address reads; what changes something is refused (backend/app/access.py)."""
import asyncio

import pytest

from app import access


def _call(app, method, path, header=None, kind="http"):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": kind + ".connect"}

    headers = [(b"x-noted-access", header.encode())] if header is not None else []
    asyncio.run(app({"type": kind, "method": method, "path": path, "headers": headers}, receive, send))
    return sent


@pytest.fixture
def gate():
    seen = []

    async def inner(scope, receive, send):
        seen.append(access.is_visitor())

    app = access.AccessGate(inner)
    app.seen = seen
    return app


@pytest.mark.parametrize("header", ["proxy ", "proxy 401", "proxy 403", "proxy 500", "", "202"])
def test_anything_but_the_administrator_is_a_visitor(gate, header):
    sent = _call(gate, "DELETE", "/api/domains/eu_ai/documents", header)
    assert sent[0]["status"] == 403 and gate.seen == []


@pytest.mark.parametrize("header,visitor", [(None, False), ("proxy 202", False)])
def test_inside_calls_and_the_administrator_pass(gate, header, visitor):
    assert _call(gate, "DELETE", "/api/domains/eu_ai/documents", header) == [] and gate.seen == [visitor]


@pytest.mark.parametrize("method,path,ok", [
    ("GET", "/api/domains", True), ("POST", "/api/llm/chat", True), ("POST", "/api/git/repo/status", True),
    ("POST", "/api/graph/research/eu_ai/retrieve", True), ("POST", "/api/graph/research/eu_ai/query/stream", True),
    ("DELETE", "/api/llm/history/a/b", True),
    ("POST", "/api/graph/research/eu_ai/rebuild", False), ("POST", "/api/graph/research/eu_ai/corpus/upload", False),
    ("PUT", "/api/git/repo/credentials", False), ("POST", "/api/git/repo/commit", False),
    ("POST", "/api/llm/confirm", False), ("POST", "/api/llm/model", False), ("POST", "/api/envs", False),
    ("POST", "/api/files/upload/projects/x", False), ("GET", "/mcp/", False), ("POST", "/mcp", False),
    ("POST", "/a/route/added/later", False),
])
def test_what_a_visitor_may_call(method, path, ok):
    assert access.allowed(method, path) is ok


def test_the_debugger_is_closed_and_the_language_help_is_not(gate):
    assert _call(gate, None, "/ws/dap", "proxy 401", "websocket")[0]["type"] == "websocket.close"
    assert _call(gate, None, "/ws/lsp", "proxy 401", "websocket") == [] and gate.seen == [True]


def test_live_events():
    server = access.GatedServer(async_mode="asgi")
    ran, told = [], []

    @server.event
    async def connect(sid, environ):
        ran.append("connect")

    @server.event
    async def disconnect(sid):
        ran.append("disconnect")

    @server.on("cell:execute")
    async def execute(sid, data):
        ran.append("execute " + sid)

    async def emit(event, data, to=None):
        told.append((event, to))

    server.emit = emit
    on = server.handlers["/"]

    async def go():
        await on["connect"]("v", {"HTTP_X_NOTED_ACCESS": "proxy 401"})
        await on["connect"]("a", {"HTTP_X_NOTED_ACCESS": "proxy 202"})
        await on["connect"]("i", {})
        for sid in "vai":
            await on["cell:execute"](sid, {})
        await on["disconnect"]("v", "gone")

    asyncio.run(go())
    assert ran == ["connect"] * 3 + ["execute a", "execute i", "disconnect"]
    assert told == [("access:denied", "v")] and server.visitors == set()


def test_the_assistants_writing_tools():
    assert not access.tool_refused("create_file")
    token = access._visitor.set(True)
    try:
        assert all(access.tool_refused(n) for n in ("create_file", "deploy_model", "set_secret", "undo_last_change"))
        assert not access.tool_refused("search_docs")
    finally:
        access._visitor.reset(token)
