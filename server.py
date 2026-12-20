"""MCP server for Recall Crawler. Added to Claude as a custom connector.

Start:  python server.py                 (reads RECALL_TOKEN and RECALL_PORT)
Test:   python server.py test URL        (fetches one page without the server)
        python server.py search "query"
        python server.py status URL      (is a social media post still public?)
        python server.py watch URL       (add to the watch list)
        python server.py snapshot-all    (save today's versions; run daily by recall-snapshot.timer)

The address becomes  https://<your-pi>/mcp/<RECALL_TOKEN>  – the secret part of
the address is what stops others from using your Pi as a crawler.
"""
from __future__ import annotations

import json
import os
import secrets
import sys

import anyio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from recall_crawler import CrawlError, crawler
import recall_social as social

TOKEN = os.getenv("RECALL_TOKEN", "")
PORT = int(os.getenv("RECALL_PORT", "8787"))
HOST = os.getenv("RECALL_HOST", "127.0.0.1")

INSTRUCTIONS = (
    "Recall Crawler runs on the user's own Raspberry Pi. It fetches web pages and web-archive copies "
    "(Wayback Machine, Arquivo.pt and others) without third-party credits. Use fetch_url for JSON APIs, "
    "read_page for readable text, web_search to find live pages. post_status checks whether a social media post "
    "or profile is still public today. watch_add / watch_list / snapshots / snapshot_get manage the daily watch list."
)


def _err(e: Exception) -> dict:
    return {"error": str(e) if isinstance(e, CrawlError) else f"{type(e).__name__}: {str(e)[:200]}"}


def build():
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer(name="Recall Crawler", instructions=INSTRUCTIONS, version="0.2.0")

    @mcp.tool(description="Fetch a URL and return its raw body as text, with HTTP status, final URL after redirects "
                          "and content type. Use for JSON APIs such as the Wayback CDX API or Arquivo.pt textsearch.")
    async def fetch_url(url: str, max_chars: int = 400000, fresh: bool = False) -> dict:
        try:
            return await anyio.to_thread.run_sync(lambda: crawler.fetch(url, max_chars=max_chars, fresh=fresh))
        except Exception as e:
            return _err(e)

    @mcp.tool(description="Fetch a web page (live or an archived copy) and return its main readable content as Markdown, "
                          "with title, author, publish date, HTTP status and final URL. render: 'auto' uses a headless "
                          "browser only when the page has almost no text, 'always' forces it, 'never' skips it. "
                          "fresh=true bypasses the 10-minute cache (use when checking whether a page still exists).")
    async def read_page(url: str, max_chars: int = 60000, fresh: bool = False, render: str = "auto") -> dict:
        try:
            return await anyio.to_thread.run_sync(lambda: crawler.read(url, max_chars=max_chars, fresh=fresh, render=render))
        except Exception as e:
            return _err(e)

    @mcp.tool(description="Search the live web. Returns results with url, title and description. Uses Brave Search if "
                          "BRAVE_API_KEY is set on the Pi, otherwise DuckDuckGo, then Mojeek.")
    async def web_search(query: str, limit: int = 10) -> dict:
        try:
            return await anyio.to_thread.run_sync(lambda: crawler.web_search(query, limit=max(1, min(limit, 30))))
        except Exception as e:
            return _err(e)

    async def _run(fn):
        try:
            return await anyio.to_thread.run_sync(fn)
        except Exception as e:
            return _err(e)

    @mcp.tool(description="Check whether a social media post or profile (X, Facebook, Instagram, LinkedIn, TikTok) is still "
                          "visible to the public today, and return its text. visible: true, false (deleted or hidden) or "
                          "null (can't be verified, e.g. a login wall). X posts are checked through X's public embed service.")
    async def post_status(url: str) -> dict:
        return await _run(lambda: social.post_status(url))

    @mcp.tool(description="Add an address (a profile, a post or any page) to the watch list. The Pi saves a new version "
                          "every day when the text or visibility changed, and one right away.")
    async def watch_add(url: str, label: str = "") -> dict:
        return await _run(lambda: social.watch_add(url, label))

    @mcp.tool(description="Remove an address from the watch list. Versions already saved are kept.")
    async def watch_remove(url: str) -> dict:
        return await _run(lambda: social.watch_remove(url))

    @mcp.tool(description="List the watched addresses with the number of saved versions and the last check.")
    async def watch_list() -> dict:
        return await _run(social.watch_list)

    @mcp.tool(description="List the versions the Pi saved of one watched address, newest first (id, time, visible, size).")
    async def snapshots(url: str, limit: int = 60) -> dict:
        return await _run(lambda: social.snapshots(url, limit))

    @mcp.tool(description="Get the full text of one saved version by its id (from snapshots).")
    async def snapshot_get(snapshot_id: int) -> dict:
        return await _run(lambda: social.snapshot_get(snapshot_id))

    return mcp


def app():
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    if len(TOKEN) < 24:
        sys.exit("RECALL_TOKEN is missing or too short. Run install.sh, or set a long random token.")
    mcp = build()
    a = mcp.streamable_http_app(
        streamable_http_path=f"/mcp/{TOKEN}",
        stateless_http=True,
        json_response=True,
        # The tunnel sends its own host name; the secret path is the protection.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=HOST,
    )
    a.router.routes.append(Route("/health", lambda req: PlainTextResponse("ok")))
    return a


def main():
    args = sys.argv[1:]
    if args[:1] == ["token"]:
        print(secrets.token_urlsafe(32))
    elif args[:1] == ["test"] and len(args) > 1:
        print(json.dumps(crawler.read(args[1]), ensure_ascii=False, indent=2)[:4000])
    elif args[:1] == ["fetch"] and len(args) > 1:
        print(json.dumps(crawler.fetch(args[1]), ensure_ascii=False, indent=2)[:4000])
    elif args[:1] == ["status"] and len(args) > 1:
        print(json.dumps(social.post_status(args[1]), ensure_ascii=False, indent=2))
    elif args[:1] == ["watch"] and len(args) > 1:
        print(json.dumps(social.watch_add(args[1], " ".join(args[2:])), ensure_ascii=False, indent=2))
    elif args[:1] == ["snapshot-all"]:
        for r in social.snapshot_all():
            print(json.dumps(r, ensure_ascii=False))
    elif args[:1] == ["search"] and len(args) > 1:
        print(json.dumps(crawler.web_search(" ".join(args[1:])), ensure_ascii=False, indent=2))
    else:
        import uvicorn
        uvicorn.run(app(), host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
