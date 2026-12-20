# Recall Crawler

Your own crawler for Recall, so searches don't cost Firecrawl credits. It runs
on your Raspberry Pi and is added to Claude as a custom connector. The Recall
page uses it first and only falls back to Firecrawl if the Pi doesn't answer.

It is built from parts of your old program (EnhancedScraper): URL
normalization, the article selectors, author and date from meta tags and
JSON-LD, per-site delay, retries with backoff, proxy rotation and Playwright as
a fallback for JavaScript pages. The CTI, AI and database parts are removed.

## Tools the connector provides

| Tool | Does | Replaces |
|---|---|---|
| `fetch_url` | Fetches an address as raw text (Wayback CDX, the Arquivo.pt API and so on) | `firecrawl_scrape` with rawHtml |
| `read_page` | Readable text as Markdown + title, author, date, status and final address | `firecrawl_scrape` with markdown |
| `web_search` | Searches the live web (Brave if you have a key, else DuckDuckGo, then Mojeek) | `firecrawl_search` |
| `post_status` | Is a social media post or profile still public today, and what does it say? X posts go through X's public embed service (404 = deleted or hidden). | new |
| `watch_add`, `watch_remove`, `watch_list` | The watch list: addresses the Pi saves every day at about 06:00 | new |
| `snapshots`, `snapshot_get` | The versions the Pi saved of a watched address (a new one only when the text changed) | new |

The watch list lives in `/opt/recall-crawler/recall-watch.db` (SQLite) and is run by `recall-snapshot.timer`.
Set `RECALL_SAVE_WAYBACK=1` in `/etc/recall-crawler.env` to also ask the Wayback Machine to keep a public copy of each watched address daily.

## Install (once, from your phone over SSH to the Pi)

    git clone https://github.com/pilotens/recall-crawler
    cd recall-crawler
    sudo bash install.sh

The script installs the program as a service that starts with the Pi, creates
a secret key and gives the Pi a secure https address through Tailscale Funnel
(free, no open ports on your router). Twice it shows a link to open on your
phone: signing in to Tailscale, and turning on Funnel. After the second one,
run `sudo bash install.sh` again.

At the end it prints your connector address. Add it in Claude under
Settings → Connectors → Add custom connector, named **Recall Crawler**
(exactly that, it's the name Recall looks for).

If you want the crawler to handle pages built with JavaScript too:
`sudo bash install.sh --browser` (installs Chromium, uses more memory).

## Maintenance

| What | Command |
|---|---|
| Status | `systemctl status recall-crawler` |
| Watch list now | `sudo -u recall /opt/recall-crawler/venv/bin/python /opt/recall-crawler/server.py snapshot-all` |
| Is a post still up? | `/opt/recall-crawler/venv/bin/python /opt/recall-crawler/server.py status https://x.com/user/status/123` |
| Next daily run | `systemctl list-timers recall-snapshot.timer` |
| Logs | `journalctl -u recall-crawler -n 50` |
| Show the connector address | `sudo cat /etc/recall-crawler.url` |
| Update | `git pull && sudo bash install.sh` |
| Test a page directly | `/opt/recall-crawler/venv/bin/python /opt/recall-crawler/server.py test https://example.com` |
| New secret key | `sudo rm /etc/recall-crawler.env && sudo bash install.sh`, then add the new address in Claude |

Settings live in `/etc/recall-crawler.env` (per-site delay, Brave key, proxy
file via `RECALL_PROXY_FILE`). Restart after a change:
`sudo systemctl restart recall-crawler`.

## Security

- The secret part of the address is the only thing protecting the connector. Don't share it.
- The crawler refuses to fetch addresses on private networks (your router, other devices at home).
- The service runs as its own user with no write access outside its folder.
