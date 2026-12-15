# Marketing Analytics MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io) server that gives an
LLM **live, read-only access to a marketing analytics stack**, so you can ask
questions in natural language instead of jumping between dashboards. Exposes tools
across Google Search Console, GA4, Google Ads, HubSpot CRM, and Bing Webmaster
Tools, plus composite cross-platform rollups.

Runs locally over stdio (Claude Desktop / Claude Code) or as a remote
streamable-HTTP service (e.g. Cloud Run) with bearer-token auth.

## Tools

| Area | Examples |
|---|---|
| **Search Console** | queries, pages, CTR/position, period comparison, movers & losers |
| **GA4** | sessions, channels, landing pages by source, funnels, conversions |
| **Google Ads** | campaign performance, keyword quality, search terms |
| **HubSpot** | deal / company / contact search, pipeline summary, activity timelines |
| **Bing** | top queries/pages, branded vs unbranded, crawl stats |
| **Composite** | cross-platform marketing snapshot |

## Design

The [clients](mcp_server/clients/) handle authentication and requests. The [tools](mcp_server/tools/) shape their responses for the assistant. A TTL cache reduces duplicate calls, and a circuit breaker pauses repeated calls to a failing provider.

For a sample question, try "Which pages lost the most organic clicks last week, and how did their average position change?" The Search Console tools compare periods and return the page-level data. Live answers require access to your own property.

## Check the installation without connecting an account

From the repository root, use Python 3.12 in a clean virtual environment. The first command installs the project with test dependencies. The next two verify the server import and run the suite without analytics credentials.

```bash
python -m pip install -e ".[dev]"
python -c "from mcp_server.server import mcp"
python -m pytest -q
```

This server uses the [v1 FastMCP API](https://py.sdk.modelcontextprotocol.io/v2/migration/). A clean install previously selected an incompatible major version. The package now declares that boundary.

## Connect your accounts

```bash
cp .env.example .env     # fill in your own credentials + property IDs
python -m mcp_server.server
```

Use your own analytics accounts. See `.env.example` for credential and property settings.

### Deploy (remote)

A `Dockerfile` + `Procfile` are included. Set `MCP_AUTH_TOKEN` so only requests
carrying the bearer token can connect, then deploy to any container host.
