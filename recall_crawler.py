"""Recall Crawler: fetches pages and archived copies for Recall, without Firecrawl.

Built from parts of Sande's old EnhancedScraper (URL normalization, the article
selectors, author/date from meta tags and JSON-LD, per-domain delay, retries
with backoff, proxy rotation and Playwright as a fallback), without the CTI,
AI and database parts.

Three functions are used by the MCP server in server.py:
  fetch(url)        raw text (JSON APIs such as Wayback CDX and Arquivo.pt)
  read(url)         readable text as Markdown + title, author, date, status
  web_search(q)     search the live web (Brave if a key is set, else DuckDuckGo/Mojeek)
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import random
import re
import socket
import threading
import time
from urllib.parse import parse_qs, parse_qsl, quote_plus, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

try:
    from markdownify import markdownify as _to_md
except ImportError:  # markdownify is optional; without it we return plain text
    _to_md = None

# ---------------------------------------------------------------- settings
UA = os.getenv(
    "RECALL_USER_AGENT",
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
)
TIMEOUT = float(os.getenv("RECALL_TIMEOUT", "30"))
DOMAIN_DELAY = float(os.getenv("RECALL_DOMAIN_DELAY", "1.0"))
MAX_RETRIES = int(os.getenv("RECALL_MAX_RETRIES", "3"))
MAX_BYTES = int(os.getenv("RECALL_MAX_BYTES", str(8 * 1024 * 1024)))
MAX_REDIRECTS = 8
CACHE_SECONDS = int(os.getenv("RECALL_CACHE_SECONDS", "600"))
BROWSER = os.getenv("RECALL_BROWSER", "auto").lower()  # auto | on | off
PROXY_FILE = os.getenv("RECALL_PROXY_FILE", "")
BRAVE_API_KEY = os.getenv("BRAVE_API_KEY", "")
ALLOW_PRIVATE = os.getenv("RECALL_ALLOW_PRIVATE", "0") == "1"  # for testing only

BLOCKED_EXT = (".zip", ".rar", ".7z", ".exe", ".msi", ".dmg", ".iso", ".mp4", ".mp3", ".avi", ".mov")
RETRY_STATUS = {429, 500, 502, 503, 504, 520, 522, 524}


class CrawlError(Exception):
    """Errors meant for the user (e.g. an invalid address)."""


# ---------------------------------------------------------------- helpers from the old program
def normalize_url(url: str) -> str:
    """Strip tracking parameters, fragments and trailing slashes."""
    try:
        p = urlparse(url.strip())
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
        path = p.path.rstrip("/") if p.path not in ("", "/") else "/"
        return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", urlencode(q, doseq=True), ""))
    except Exception:
        return url


def extract_domain(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().split(":")[0]
    except Exception:
        return ""


def extract_author_date_from_html(soup: BeautifulSoup) -> tuple[str, str]:
    """Author and date from meta tags, JSON-LD, itemprop and <time>."""
    author = date = ""

    def clean_author(v: str) -> str:
        v = (v or "").strip()
        return v[3:].strip() if v.lower().startswith("by ") else v

    a_keys = {"author", "article:author", "parsely-author", "dc.creator", "dc.contributor", "citation_author", "byl"}
    d_keys = {"article:published_time", "og:published_time", "publish-date", "publication_date", "date",
              "datepublished", "dc.date", "dc.date.issued", "citation_publication_date", "citation_date", "pubdate"}
    for tag in soup.find_all("meta"):
        key = (tag.get("name") or tag.get("property") or tag.get("itemprop") or "").strip().lower()
        content = (tag.get("content") or "").strip()
        if not author and key in a_keys and content:
            author = clean_author(content)
        if not date and key in d_keys and content:
            date = content
        if author and date:
            return author, date

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text(strip=True) or "null")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and "@graph" in item and isinstance(item["@graph"], list):
                items.extend(item["@graph"])
        for item in items:
            if not isinstance(item, dict):
                continue
            if not author:
                a = item.get("author")
                if isinstance(a, dict):
                    author = clean_author(a.get("name") or "")
                elif isinstance(a, list):
                    names = [x.get("name") if isinstance(x, dict) else x for x in a]
                    author = clean_author(", ".join(n for n in names if isinstance(n, str) and n))
                elif isinstance(a, str):
                    author = clean_author(a)
            if not date:
                date = item.get("datePublished") or item.get("dateCreated") or item.get("dateModified") or ""
            if author and date:
                break

    if not author:
        node = soup.find(attrs={"itemprop": "author"})
        if node:
            author = clean_author(node.get("content") or node.get_text(strip=True) or "")
    if not date:
        node = soup.find(attrs={"itemprop": "datePublished"})
        if node:
            date = node.get("content") or node.get_text(strip=True) or ""
    if not date:
        node = soup.find("time", attrs={"datetime": True})
        if node:
            date = node.get("datetime") or ""
    return author[:200], str(date)[:60]


CONTENT_SELECTORS = [
    "article", '[role="main"]', ".post-content", ".entry-content", ".article-content", ".article-body",
    ".story-body", ".post-body", "main", ".main-content", "#content", ".content",
]
NOISE_TAGS = ["script", "style", "noscript", "template", "svg", "iframe", "form", "nav", "header", "footer", "aside"]
# Wayback and Arquivo add their own toolbars to the page unless id_ addresses are used
ARCHIVE_NOISE = ["#wm-ipp-base", "#wm-ipp", "#donato", "#playback", ".wb-autocomplete-suggestions", "#replay_iframe_banner"]


# ---------------------------------------------------------------- safety
def _check_public(url: str) -> None:
    """Only allow http/https to public addresses (protects the Pi's home network)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise CrawlError("only http and https addresses can be fetched")
    if p.username or p.password:
        raise CrawlError("addresses with login details are not fetched")
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise CrawlError("the domain does not exist (DNS)")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise CrawlError("the address points to a private network and is not fetched")


# ---------------------------------------------------------------- network
class _Proxies:
    """Simple proxy rotation from a file (one proxy per line), as in the old program."""

    def __init__(self, path: str):
        self.list: list[str] = []
        self.fails: dict[str, int] = {}
        self.i = 0
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.list = [l.strip() for l in f if l.strip() and not l.startswith("#")]

    def next(self) -> str | None:
        alive = [p for p in self.list if self.fails.get(p, 0) < 3]
        if not alive:
            return None
        self.i = (self.i + 1) % len(alive)
        return alive[self.i]

    def failed(self, p: str | None):
        if p:
            self.fails[p] = self.fails.get(p, 0) + 1

    def ok(self, p: str | None):
        if p:
            self.fails[p] = 0


class Crawler:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "sv,en;q=0.8,*;q=0.5",
        })
        self.proxies = _Proxies(PROXY_FILE)
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict]] = {}
        self._browser_ok: bool | None = None

    # -- politeness: per-domain delay with some jitter (old _respect_domain_delay)
    def _wait_domain(self, url: str):
        dom = extract_domain(url) or "?"
        wait = DOMAIN_DELAY + random.uniform(0, max(0.1, DOMAIN_DELAY * 0.5))
        with self._lock:
            last = self._last.get(dom, 0)
            start = max(time.time(), last + wait)
            self._last[dom] = start
        if start > time.time():
            time.sleep(start - time.time())

    def _get_once(self, url: str, method: str = "GET", data=None, headers=None):
        """One request with manual redirect handling so every hop is checked."""
        cur = url
        for _ in range(MAX_REDIRECTS + 1):
            _check_public(cur)
            self._wait_domain(cur)
            proxy = self.proxies.next()
            try:
                r = self.session.request(method, cur, data=data, headers=headers, timeout=TIMEOUT,
                                         allow_redirects=False, stream=True,
                                         proxies={"http": proxy, "https": proxy} if proxy else None)
                self.proxies.ok(proxy)
            except requests.RequestException:
                self.proxies.failed(proxy)
                raise
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location")
                r.close()
                if not loc:
                    break
                cur = urljoin(cur, loc)
                if r.status_code == 303:
                    method, data = "GET", None
                continue
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    break
            r.close()
            return r, cur, body
        raise CrawlError("too many redirects")

    def _request(self, url: str, method: str = "GET", data=None, headers=None):
        """Retry with exponential backoff on 429/5xx and network errors (old MAX_RETRIES)."""
        err = None
        for attempt in range(MAX_RETRIES):
            try:
                r, final, body = self._get_once(url, method, data, headers)
                if r.status_code in RETRY_STATUS and attempt < MAX_RETRIES - 1:
                    ra = r.headers.get("Retry-After", "")
                    time.sleep(min(float(ra) if ra.isdigit() else 2 ** attempt * 2, 20))
                    continue
                return r, final, body
            except CrawlError:
                raise
            except requests.RequestException as e:
                err = e
                if attempt < MAX_RETRIES - 1:
                    time.sleep(2 ** attempt * 2)
        raise CrawlError(f"could not reach the page: {type(err).__name__}")

    @staticmethod
    def _decode(r, body: bytes) -> str:
        enc = r.encoding
        if not enc or enc.lower() == "iso-8859-1":
            m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', body[:4096], re.I)
            if m:
                enc = m.group(1).decode()
            else:  # old pages often lack a charset: try UTF-8, else Windows-1252
                try:
                    return body.decode("utf-8")
                except UnicodeDecodeError:
                    return body.decode("cp1252", errors="replace")
        try:
            return body.decode(enc, errors="replace")
        except LookupError:
            return body.decode("utf-8", errors="replace")

    def _cached(self, key: str):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return dict(hit[1], cached=True)
        return None

    def _store(self, key: str, val: dict) -> dict:
        if len(self._cache) > 500:
            for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:100]:
                self._cache.pop(k, None)
        self._cache[key] = (time.time(), val)
        return val

    # ------------------------------------------------------------ fetch
    def fetch(self, url: str, max_chars: int = 400_000, fresh: bool = False) -> dict:
        """Fetch an address and return the text as is (for JSON APIs)."""
        key = "f:" + url
        if not fresh and (hit := self._cached(key)):
            return hit
        r, final, body = self._request(url)
        text = self._decode(r, body)
        out = {
            "url": url, "final_url": final, "status": r.status_code,
            "content_type": r.headers.get("Content-Type", ""),
            "text": text[:max_chars], "truncated": len(text) > max_chars,
        }
        return self._store(key, out) if r.status_code < 500 else out

    # ------------------------------------------------------------ read
    def read(self, url: str, max_chars: int = 60_000, fresh: bool = False, render: str = "auto") -> dict:
        """Fetch a page and extract readable text as Markdown, plus metadata."""
        lower = url.lower().split("?")[0]
        if lower.endswith(BLOCKED_EXT):
            raise CrawlError("this file type is not read (not a web page)")
        key = f"r:{render}:{url}"
        if not fresh and (hit := self._cached(key)):
            return hit
        r, final, body = self._request(url)
        ctype = r.headers.get("Content-Type", "")
        out = {"url": url, "final_url": final, "status": r.status_code, "content_type": ctype,
               "title": "", "author": "", "date": "", "markdown": "", "method": "http"}
        if "pdf" in ctype.lower() or lower.endswith(".pdf"):
            out["markdown"] = _pdf_text(body)[:max_chars]
            out["method"] = "pdf"
            return self._store(key, out)
        html = self._decode(r, body)
        if "html" not in ctype.lower() and not re.search(r"<(html|body|p|div)\b", html[:2000], re.I):
            out["markdown"] = html[:max_chars]
            return self._store(key, out)
        parsed = extract_html(html, final)
        out.update(parsed)
        # Too little text? The page is probably built with JavaScript: try the browser.
        want_browser = render == "always" or (render == "auto" and r.status_code < 400 and len(parsed["markdown"]) < 400)
        if want_browser and self.browser_available():
            try:
                rendered = asyncio.run(_render_with_browser(final))
                if rendered and len(rendered["markdown"]) > len(out["markdown"]):
                    for k in ("title", "author", "date", "markdown"):
                        out[k] = rendered[k] or out[k]
                    out["method"] = "browser"
            except Exception as e:  # the browser is only a fallback
                out["browser_error"] = str(e)[:120]
        out["markdown"] = out["markdown"][:max_chars]
        return self._store(key, out) if r.status_code < 500 else out

    def browser_available(self) -> bool:
        if BROWSER == "off":
            return False
        if self._browser_ok is None:
            try:
                import playwright  # noqa: F401
                self._browser_ok = True
            except ImportError:
                self._browser_ok = False
        return self._browser_ok

    # ------------------------------------------------------------ web_search
    def web_search(self, query: str, limit: int = 10) -> dict:
        query = query.strip()
        if not query:
            raise CrawlError("empty search query")
        key = f"s:{limit}:{query}"
        if hit := self._cached(key):
            return hit
        errors = []
        engines = ([("brave", self._brave)] if BRAVE_API_KEY else []) + [("duckduckgo", self._ddg), ("mojeek", self._mojeek)]
        for name, fn in engines:
            try:
                res = fn(query, limit)
                if res:
                    return self._store(key, {"query": query, "engine": name, "results": res[:limit]})
                errors.append(f"{name}: no results")
            except Exception as e:
                errors.append(f"{name}: {str(e)[:80]}")
        return {"query": query, "engine": None, "results": [], "errors": errors}

    def _brave(self, q, limit):
        r = self.session.get("https://api.search.brave.com/res/v1/web/search",
                             params={"q": q, "count": min(limit, 20)}, timeout=TIMEOUT,
                             headers={"X-Subscription-Token": BRAVE_API_KEY, "Accept": "application/json"})
        r.raise_for_status()
        return [{"url": w.get("url"), "title": w.get("title", ""), "description": _strip_tags(w.get("description", ""))}
                for w in r.json().get("web", {}).get("results", [])]

    def _ddg(self, q, limit):
        r, _, body = self._request("https://html.duckduckgo.com/html/", method="POST", data={"q": q, "kl": "wt-wt"},
                                   headers={"Referer": "https://html.duckduckgo.com/"})
        if r.status_code != 200:
            raise CrawlError(f"responded {r.status_code}")
        soup = BeautifulSoup(self._decode(r, body), "html.parser")
        out = []
        for res in soup.select(".result"):
            if "result--ad" in (res.get("class") or []):
                continue
            a = res.select_one("a.result__a")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            if not href.startswith("http") or "duckduckgo.com/y.js" in href:
                continue
            snip = res.select_one(".result__snippet")
            out.append({"url": href, "title": a.get_text(" ", strip=True),
                        "description": snip.get_text(" ", strip=True) if snip else ""})
        return out

    def _mojeek(self, q, limit):
        r, _, body = self._request("https://www.mojeek.com/search?q=" + quote_plus(q))
        if r.status_code != 200:
            raise CrawlError(f"responded {r.status_code}")
        soup = BeautifulSoup(self._decode(r, body), "html.parser")
        out = []
        for li in soup.select("ul.results-standard li"):
            a = li.select_one("a.title") or li.select_one("h2 a")
            if not a or not a.get("href", "").startswith("http"):
                continue
            s = li.select_one("p.s")
            out.append({"url": a["href"], "title": a.get_text(" ", strip=True), "description": s.get_text(" ", strip=True) if s else ""})
        return out


# ---------------------------------------------------------------- extraction
def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "")


def _clean_text(t: str) -> str:
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    t = re.sub(r"\n\s*\n\s*\n+", "\n\n", t)
    return t.strip()


def extract_html(html: str, base_url: str = "") -> dict:
    """Title, author, date and main text (Markdown) from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    author, date = extract_author_date_from_html(soup)
    title = ""
    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        title = og["content"].strip()
    elif soup.title and soup.title.string:
        title = soup.title.string.strip()
    h1 = soup.find("h1")
    if not title and h1:
        title = h1.get_text(" ", strip=True)

    for sel in ARCHIVE_NOISE:
        for n in soup.select(sel):
            n.decompose()
    for tag in NOISE_TAGS:
        for n in soup.find_all(tag):
            n.decompose()

    node = None
    for sel in CONTENT_SELECTORS:
        cand = soup.select_one(sel)
        if cand and len(cand.get_text(" ", strip=True)) > 200:
            node = cand
            break
    if node is None:
        node = soup.body or soup

    if _to_md:
        md = _to_md(str(node), heading_style="ATX", strip=["img"])
        if base_url:  # make relative links absolute
            md = re.sub(r"\]\((?!https?:|mailto:|#)([^)\s]+)", lambda m: "](" + urljoin(base_url, m.group(1)), md)
    else:
        md = node.get_text("\n", strip=True)
    md = _clean_text(md)
    if title and not md.startswith("# "):
        md = f"# {title}\n\n{md}"
    return {"title": title[:300], "author": author, "date": date, "markdown": md}


def _pdf_text(body: bytes) -> str:
    try:
        from io import BytesIO
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(body))
        return _clean_text("\n\n".join((p.extract_text() or "") for p in reader.pages[:50]))
    except Exception:
        return "(PDF – the text could not be read; install pypdf on the Pi)"


async def _render_with_browser(url: str) -> dict | None:
    """Fallback for pages built with JavaScript (old extract_text_from_webpage, but with JS on)."""
    from playwright.async_api import async_playwright

    _check_public(url)
    exe = os.getenv("RECALL_CHROMIUM") or next((p for p in ("/usr/bin/chromium", "/usr/bin/chromium-browser") if os.path.exists(p)), None)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, executable_path=exe,
                                          args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
        try:
            ctx = await browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 900}, ignore_https_errors=True)

            async def guard(route):  # block requests to private networks and heavy resources
                req = route.request
                if req.resource_type in ("image", "media", "font"):
                    return await route.abort()
                try:
                    _check_public(req.url)
                except CrawlError:
                    return await route.abort()
                await route.continue_()

            await ctx.route("**/*", guard)
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=int(TIMEOUT * 1000))
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass
            return extract_html(await page.content(), page.url)
        finally:
            await browser.close()


crawler = Crawler()
