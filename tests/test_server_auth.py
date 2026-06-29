"""Tests for the bearer-token gate in front of the MCP endpoint."""

import pytest

from mcp_server.server import _BearerAuthMiddleware


class _Downstream:
    """Records whether the wrapped app was reached."""

    def __init__(self):
        self.reached = False

    async def __call__(self, scope, receive, send):
        self.reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(path, auth=None, query=""):
    headers = []
    if auth is not None:
        headers.append((b"authorization", auth.encode("latin-1")))
    return {
        "type": "http",
        "path": path,
        "headers": headers,
        "query_string": query.encode("latin-1"),
    }


async def _run(mw, scope):
    """Drive the middleware and capture the response start message."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await mw(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"]


@pytest.mark.asyncio
async def test_protected_path_rejects_missing_token():
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/mcp"))
    assert status == 401
    assert not down.reached


@pytest.mark.asyncio
async def test_protected_path_rejects_wrong_token():
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/mcp", auth="Bearer nope"))
    assert status == 401
    assert not down.reached


@pytest.mark.asyncio
async def test_protected_path_accepts_correct_token():
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/mcp", auth="Bearer s3cret"))
    assert status == 200
    assert down.reached


@pytest.mark.asyncio
async def test_protected_path_accepts_token_via_query_param():
    # claude.ai connectors can't send headers, so the token rides in ?key=.
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/mcp", query="key=s3cret"))
    assert status == 200
    assert down.reached


@pytest.mark.asyncio
async def test_protected_path_rejects_wrong_query_param():
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/mcp", query="key=nope"))
    assert status == 401
    assert not down.reached


@pytest.mark.asyncio
async def test_public_path_is_never_gated():
    # Image serve must stay open even with a token configured.
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "s3cret", ("/mcp",))
    status = await _run(mw, _scope("/img/abc"))
    assert status == 200
    assert down.reached


@pytest.mark.asyncio
async def test_no_token_configured_passes_through():
    # Opt-in: with no token the gate is inert and /mcp stays reachable.
    down = _Downstream()
    mw = _BearerAuthMiddleware(down, "", ("/mcp",))
    status = await _run(mw, _scope("/mcp"))
    assert status == 200
    assert down.reached
