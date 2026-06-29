"""Acme Marketing Analytics MCP Server.

Exposes read-only tools for GSC, GA4, Google Ads, HubSpot, Bing, and the
Supabase-backed Recommendations registry.

Supports two transport modes:
- stdio (default) — for Claude Code / Claude Desktop local use
- sse — for remote deployment (e.g. Google Cloud Run) accessible via Claude.ai web

Set MCP_TRANSPORT=sse and PORT=8000 env vars for remote mode.

Tool definitions live in `mcp_server/tools/*_tools.py`; this module is the
thin FastMCP entrypoint.
"""

import hmac
import logging
import os
import uuid
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mcp_server.tools import register_all

_GCS_BUCKET = "your-mcp-images"
_IMG_MAX_BYTES = 20 * 1024 * 1024  # 20 MB hard cap
# Explicit allowlist: declared MIME → safe extension + magic-byte prefix
_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
_EXT_TO_MIME: dict[str, str] = {v: k for k, v in _MIME_TO_EXT.items()}
# Magic bytes for each allowed format (first N bytes)
_MAGIC: list[tuple[bytes, str]] = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"RIFF", "webp"),  # RIFF????WEBP — checked further below
]


def _sniff_ext(body: bytes) -> str | None:
    """Return the safe extension inferred from magic bytes, or None."""
    for magic, ext in _MAGIC:
        if body[:len(magic)] == magic:
            if ext == "webp" and body[8:12] != b"WEBP":
                continue
            return ext
    return None

logging.basicConfig(level=logging.INFO)

_host = os.environ.get("HOST", "0.0.0.0")
_port = int(os.environ.get("PORT", "8000"))
_transport = os.environ.get("MCP_TRANSPORT", "stdio")
_is_remote = _transport in ("sse", "streamable-http")

mcp = FastMCP(
    "Acme Marketing Analytics",
    host=_host,
    port=_port,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False) if _is_remote else None,
    instructions=(
        "Marketing analytics server for Acme. Provides read-only access to:\n"
        "- Google Search Console (organic search performance)\n"
        "- Google Analytics 4 (site engagement, traffic channels)\n"
        "- Google Ads (campaign performance, keywords, search terms)\n"
        "- HubSpot CRM (deals, contacts, companies — READ-ONLY)\n"
        "- Bing Webmaster Tools (Bing search performance)\n\n"
        "All date parameters accept YYYY-MM-DD format. Omit for last 28 days.\n"
        "HubSpot tools are strictly read-only — no data is ever modified.\n\n"
        "- Google Docs (create/write formatted docs with tables, headings, colors via service account)"
    ),
)

register_all(mcp)


_IMG_UPLOAD_SECRET = os.environ.get("IMG_UPLOAD_SECRET", "")


async def _img_upload(request: Request) -> JSONResponse:
    """Accept a raw image body, validate it, store in GCS, return {id, url}."""
    # Fail closed: uploads write to a PUBLIC bucket, so never accept them
    # unless a secret is configured to gate the endpoint.
    if not _IMG_UPLOAD_SECRET:
        return JSONResponse({"error": "upload disabled"}, status_code=503)
    auth = request.headers.get("authorization", "")
    token = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
    if not hmac.compare_digest(token, _IMG_UPLOAD_SECRET):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    body = await request.body()
    if not body:
        return JSONResponse({"error": "empty body"}, status_code=400)
    if len(body) > _IMG_MAX_BYTES:
        return JSONResponse({"error": f"body exceeds {_IMG_MAX_BYTES} bytes"}, status_code=413)

    # Sniff magic bytes — never trust the declared Content-Type for routing
    ext = _sniff_ext(body)
    if ext is None:
        return JSONResponse({"error": "not a recognized image format"}, status_code=415)
    mime = _EXT_TO_MIME[ext]

    from google.cloud import storage as gcs
    img_id = str(uuid.uuid4())
    blob_name = f"{img_id}.{ext}"
    client = gcs.Client()
    bucket = client.bucket(_GCS_BUCKET)
    blob = bucket.blob(blob_name)
    blob.upload_from_string(body, content_type=mime)
    # Bucket has allUsers:objectViewer via IAM (uniform access) — no per-object ACL needed
    public_url = f"https://storage.googleapis.com/{_GCS_BUCKET}/{blob_name}"
    return JSONResponse({"id": img_id, "url": public_url})


_MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")


class _BearerAuthMiddleware:
    """Gate protected paths behind a shared secret token.

    The token may arrive two ways, because the two clients differ in what they
    can send:
    - ``Authorization: Bearer <token>`` header — used by Claude Code, which
      attaches static headers via .mcp.json.
    - ``?key=<token>`` query param — used by claude.ai custom connectors, whose
      UI only supports OAuth (no static-header field), so the secret rides in
      the connector URL instead.

    Opt-in: when ``MCP_AUTH_TOKEN`` is unset the request passes straight through,
    so deploying this code never locks the service out before a token is
    provisioned. Only the MCP endpoint is gated — the image-serve route stays
    public because Google Docs fetches embedded images anonymously, and image
    upload guards itself with ``IMG_UPLOAD_SECRET``.
    """

    def __init__(self, app, token: str, protected_prefixes: tuple[str, ...]):
        self.app = app
        self.token = token
        self.protected_prefixes = protected_prefixes

    def _authorized(self, scope) -> bool:
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode("latin-1")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[len("Bearer "):], self.token):
            return True
        qs = scope.get("query_string", b"").decode("latin-1")
        key = parse_qs(qs).get("key", [""])[0]
        return hmac.compare_digest(key, self.token)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.token:
            path = scope.get("path", "")
            if path.startswith(self.protected_prefixes) and not self._authorized(scope):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


_SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


async def _img_serve(request: Request) -> Response:
    """Serve a previously uploaded image from GCS."""
    from google.cloud import storage as gcs
    img_id = request.path_params["img_id"]
    # Validate img_id is a UUID to prevent path traversal
    try:
        uuid.UUID(img_id)
    except ValueError:
        return Response(content="not found", status_code=404)

    client = gcs.Client()
    bucket = client.bucket(_GCS_BUCKET)
    for ext in _EXT_TO_MIME:
        blob = bucket.blob(f"{img_id}.{ext}")
        if blob.exists():
            content = blob.download_as_bytes()
            # Derive media_type from the known-safe extension map, not from stored blob metadata
            return Response(
                content=content,
                media_type=_EXT_TO_MIME[ext],
                headers=_SAFE_HEADERS,
            )
    return Response(content="not found", status_code=404)


def main():
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        import uvicorn
        app = mcp.streamable_http_app()
        app.routes.append(Route("/img/upload", _img_upload, methods=["POST"]))
        app.routes.append(Route("/img/{img_id}", _img_serve))
        # Gate the MCP endpoint behind a bearer token when one is configured.
        served = _BearerAuthMiddleware(app, _MCP_AUTH_TOKEN, ("/mcp",))
        if _MCP_AUTH_TOKEN:
            logging.info("MCP endpoint protected by MCP_AUTH_TOKEN bearer auth")
        else:
            logging.warning("MCP_AUTH_TOKEN not set — /mcp endpoint is OPEN to anyone with the URL")
        uvicorn.run(served, host=_host, port=_port)
    else:
        mcp.run(transport=transport)


if __name__ == "__main__":
    main()
