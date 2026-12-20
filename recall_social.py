"""Social media posts and the watch list for Recall.

post_status(url)     Is a post or profile still visible today, and what does it say?
extract(url, html)   The text of a post or profile from a page (live or archived copy)
Watch list           Addresses the Pi saves every day (SQLite). `python server.py snapshot-all`
                     runs from a systemd timer and stores a new version only when the text changed.

What works where (tested December 2026):
  Facebook  Archived post pages from about 2023 on carry the full post text in the page's JSON.
            Older copies are mostly login walls. Live posts often show a login wall too.
  X         Wayback copies of x.com/twitter.com are JavaScript shells without the text.
            Live posts are checked through X's public embed (oEmbed): 404 means deleted or hidden.
  Instagram, LinkedIn, TikTok
            Only the profile's title and description (bio, counts) are readable without login.
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import os
import re
import sqlite3
import threading
import time
from urllib.parse import quote, urlparse

from recall_crawler import CrawlError, crawler

DB_PATH = os.getenv("RECALL_DB", os.path.join(os.getenv("STATE_DIRECTORY", os.path.expanduser("~")), "recall-watch.db"))
SAVE_WAYBACK = os.getenv("RECALL_SAVE_WAYBACK", "0") == "1"
MAX_WATCH = int(os.getenv("RECALL_MAX_WATCH", "200"))

PLATFORMS = {
    "x.com": "x", "twitter.com": "x", "mobile.twitter.com": "x",
    "facebook.com": "facebook", "m.facebook.com": "facebook",
    "instagram.com": "instagram", "linkedin.com": "linkedin", "tiktok.com": "tiktok",
    "youtube.com": "youtube",
}
LOGIN_WALL = re.compile(r"Log (in|into) (or sign up )?(to )?(view|Facebook|continue)|Log In or Sign Up to View|Sign in to view|"
                        r"authwall|Join LinkedIn|Login • Instagram", re.I)
GONE_TEXT = re.compile(r"This content isn.t available|This page isn.t available|Sorry, this page isn.t available|"
                       r"Hmm\.\.\.this page doesn.t exist|This post is unavailable|Page not found|"
                       r"Det här innehållet är inte tillgängligt|Sidan är inte tillgänglig", re.I)


def platform(url: str) -> str:
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return PLATFORMS.get(host, "web")


def x_post_id(url: str) -> str:
    m = re.search(r"/status(?:es)?/(\d{6,25})", url)
    return m.group(1) if m else ""


def x_post_date(post_id: str) -> str:
    """X post ids carry their creation time (milliseconds since 2010-11-04)."""
    try:
        ms = (int(post_id) >> 22) + 1288834974657
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ms / 1000)) if int(post_id) > 2 ** 32 else ""
    except ValueError:
        return ""


def _meta(html: str, name: str) -> str:
    n = re.escape(name)
    for q in ('"', "'"):
        for pat in (rf'<meta[^>]+?(?:property|name)=["\']{n}["\'][^>]*?content={q}([^{q}]*){q}',
                    rf'<meta[^>]+?content={q}([^{q}]*){q}[^>]*?(?:property|name)=["\']{n}["\']'):
            m = re.search(pat, html, re.I)
            if m:
                return _html.unescape(m.group(1)).strip()
    return ""


def _json_str(raw: str) -> str:
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return raw


def extract(url: str, html: str) -> dict:
    """Text of a post or profile page. Works on live pages and on raw archived copies (id_ URLs)."""
    pf = platform(url)
    out = {"platform": pf, "text": "", "title": "", "posted": "", "login_wall": False, "gone": False}
    out["title"] = _meta(html, "og:title") or (re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I) or [None, ""])[1].strip()
    out["title"] = _html.unescape(out["title"])
    desc = _meta(html, "og:description") or _meta(html, "description")
    if pf == "facebook":
        m = re.search(r'"message":\{"text":"((?:[^"\\]|\\.)*)"', html)
        if m:
            out["text"] = _json_str(m.group(1))
        t = re.search(r'"creation_time":(\d{9,11})', html)
        if t:
            out["posted"] = time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(t.group(1))))
    elif pf == "x":
        # Old server-rendered twitter.com pages (before 2020) had the text in og:description or a <p class="tweet-text">
        m = re.search(r'<p[^>]+class="[^"]*(?:tweet-text|TweetTextSize)[^"]*"[^>]*>(.*?)</p>', html, re.S)
        if m:
            out["text"] = _html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        pid = x_post_id(url)
        out["posted"] = x_post_date(pid) if pid else ""
    if not out["text"] and desc and not LOGIN_WALL.search(desc) and desc != "See posts, photos and more on Facebook.":
        out["text"] = desc.strip("“”\" ")
    if LOGIN_WALL.search(out["title"] + " " + html[:20000]) and not out["text"]:
        out["login_wall"] = True
    if GONE_TEXT.search(out["title"] + " " + re.sub(r"<script.*?</script>", "", html[:200000], flags=re.S)[:60000]) and not out["text"]:
        out["gone"] = True
    return out


def _x_oembed(url: str) -> dict:
    pid = x_post_id(url)
    m = re.search(r"(?:x|twitter)\.com/([^/?#]+)", url)
    canon = f"https://twitter.com/{m.group(1) if m else 'i'}/status/{pid}"
    f = crawler.fetch("https://publish.twitter.com/oembed?omit_script=1&dnt=1&url=" + quote(canon, safe=""), fresh=True)
    st = f.get("status")
    if st == 200:
        try:
            j = json.loads(f.get("text") or "{}")
        except ValueError:
            j = {}
        body = re.sub(r"<br\s*/?>", "\n", j.get("html", ""))
        p = re.search(r"<p[^>]*>(.*?)</p>", body, re.S)
        text = _html.unescape(re.sub(r"<[^>]+>", "", p.group(1) if p else body)).strip()
        return {"visible": True, "text": text, "reason": "the post is public on X", "posted": x_post_date(pid)}
    if st == 404:
        return {"visible": False, "text": "", "reason": "X says the post doesn't exist: deleted, or the account is private or suspended",
                "posted": x_post_date(pid)}
    return {"visible": None, "text": "", "reason": f"X's embed service answered {st}", "posted": x_post_date(pid)}


def post_status(url: str) -> dict:
    """Is a post or profile visible to the public today, and what does it say?"""
    pf = platform(url)
    if pf == "x" and x_post_id(url):
        out = _x_oembed(url)
    else:
        f = crawler.fetch(url, max_chars=3_000_000, fresh=True)
        st = f.get("status", 0)
        ex = extract(f.get("final_url") or url, f.get("text") or "")
        final = (f.get("final_url") or url).lower()
        if st in (404, 410):
            out = {"visible": False, "text": "", "reason": f"the address responds {st}"}
        elif ex["gone"]:
            out = {"visible": False, "text": "", "reason": "the page says the content isn't available (deleted or hidden)"}
        elif ex["text"]:
            out = {"visible": True, "text": ex["text"], "reason": "the text is public"}
        elif ex["login_wall"] or "/login" in final or "authwall" in final:
            out = {"visible": None, "text": "", "reason": "the site shows a login wall, so it can't be verified without an account"}
        else:
            out = {"visible": None, "text": "", "reason": f"no readable text (status {st})"}
        out["posted"] = ex["posted"]
        out["title"] = ex["title"]
    out.update({"url": url, "platform": pf, "checked": time.strftime("%Y-%m-%d %H:%M", time.gmtime())})
    return out


# ---------------------------------------------------------------- watch list
_db_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
        CREATE TABLE IF NOT EXISTS watch(url TEXT PRIMARY KEY, label TEXT, platform TEXT, added TEXT, last_check TEXT, last_status TEXT);
        CREATE TABLE IF NOT EXISTS snapshot(id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, taken TEXT, hash TEXT,
                                            visible INTEGER, title TEXT, text TEXT, note TEXT);
        CREATE INDEX IF NOT EXISTS snap_url ON snapshot(url, taken);
    """)
    return c


def _clean_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise CrawlError("empty address")
    if "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise CrawlError("not a web address")
    return url


def watch_add(url: str, label: str = "") -> dict:
    url = _clean_url(url)
    with _db_lock, _db() as c:
        n = c.execute("SELECT COUNT(*) FROM watch").fetchone()[0]
        if n >= MAX_WATCH and not c.execute("SELECT 1 FROM watch WHERE url=?", (url,)).fetchone():
            raise CrawlError(f"the watch list is full ({MAX_WATCH} addresses)")
        c.execute("INSERT OR IGNORE INTO watch(url,label,platform,added) VALUES(?,?,?,?)",
                  (url, label[:200], platform(url), time.strftime("%Y-%m-%d %H:%M", time.gmtime())))
        if label:
            c.execute("UPDATE watch SET label=? WHERE url=?", (label[:200], url))
    snap = snapshot(url)  # first version right away
    return {"watching": url, "first_snapshot": {k: snap.get(k) for k in ("taken", "visible", "changed", "note")}}


def watch_remove(url: str) -> dict:
    url = _clean_url(url)
    with _db_lock, _db() as c:
        c.execute("DELETE FROM watch WHERE url=?", (url,))
    return {"removed": url, "note": "Saved versions are kept."}


def watch_list() -> dict:
    with _db_lock, _db() as c:
        rows = c.execute("""SELECT w.url, w.label, w.platform, w.added, w.last_check, w.last_status,
                                   (SELECT COUNT(*) FROM snapshot s WHERE s.url = w.url)
                            FROM watch w ORDER BY w.added""").fetchall()
    return {"watching": [dict(zip(("url", "label", "platform", "added", "last_check", "last_status", "versions"), r)) for r in rows],
            "db": DB_PATH}


def snapshots(url: str, limit: int = 60) -> dict:
    url = _clean_url(url)
    with _db_lock, _db() as c:
        rows = c.execute("SELECT id, taken, visible, title, length(text), note FROM snapshot WHERE url=? ORDER BY taken DESC LIMIT ?",
                         (url, max(1, min(limit, 500)))).fetchall()
    return {"url": url, "versions": [dict(zip(("id", "taken", "visible", "title", "chars", "note"), r)) for r in rows]}


def snapshot_get(snapshot_id: int) -> dict:
    with _db_lock, _db() as c:
        r = c.execute("SELECT id, url, taken, visible, title, text, note FROM snapshot WHERE id=?", (int(snapshot_id),)).fetchone()
    if not r:
        raise CrawlError("no saved version with that id")
    return dict(zip(("id", "url", "taken", "visible", "title", "text", "note"), r))


def _text_of(url: str) -> dict:
    """What a watched address says today: post/profile text for social sites, readable text for other pages."""
    if platform(url) != "web":
        s = post_status(url)
        return {"visible": s["visible"], "title": s.get("title", ""), "text": s["text"], "note": s["reason"]}
    r = crawler.read(url, max_chars=200_000, fresh=True)
    gone = r.get("status") in (404, 410)
    return {"visible": False if gone else True, "title": r.get("title", ""), "text": "" if gone else r.get("markdown", ""),
            "note": f"status {r.get('status')}"}


def snapshot(url: str) -> dict:
    """Save a new version of a watched address if its text or visibility changed since the last one."""
    url = _clean_url(url)
    now = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    try:
        t = _text_of(url)
    except Exception as e:  # noqa: BLE001 - one bad address must not stop the daily run
        with _db_lock, _db() as c:
            c.execute("UPDATE watch SET last_check=?, last_status=? WHERE url=?", (now, f"failed: {str(e)[:120]}", url))
        return {"url": url, "taken": now, "changed": False, "visible": None, "note": f"failed: {e}"}
    h = hashlib.sha256(f"{t['visible']}|{t['text']}".encode()).hexdigest()
    with _db_lock, _db() as c:
        last = c.execute("SELECT hash FROM snapshot WHERE url=? ORDER BY taken DESC, id DESC LIMIT 1", (url,)).fetchone()
        changed = not last or last[0] != h
        if changed:
            c.execute("INSERT INTO snapshot(url,taken,hash,visible,title,text,note) VALUES(?,?,?,?,?,?,?)",
                      (url, now, h, None if t["visible"] is None else int(bool(t["visible"])), t["title"][:500], t["text"], t["note"]))
        status = ("new version saved" if changed else "no change") + f" · {t['note']}"
        c.execute("UPDATE watch SET last_check=?, last_status=? WHERE url=?", (now, status, url))
    if SAVE_WAYBACK:
        try:  # also ask the Wayback Machine to keep a public copy (Save Page Now)
            crawler.fetch("https://web.archive.org/save/" + url, max_chars=1000, fresh=True)
        except Exception:  # noqa: BLE001
            pass
    return {"url": url, "taken": now, "changed": changed, "visible": t["visible"], "note": t["note"]}


def snapshot_all() -> list[dict]:
    with _db_lock, _db() as c:
        urls = [r[0] for r in c.execute("SELECT url FROM watch ORDER BY added")]
    return [snapshot(u) for u in urls]
