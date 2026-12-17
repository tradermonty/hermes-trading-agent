"""Links read_link may open: ones the user pasted in the chat, and the exact result URLs of a news search."""
from __future__ import annotations

import re
import time

import market

URL = re.compile(r"https?://[^\s<>\"'）)」』、。]+")
KEEP = 3 * 86400  # seconds a pasted link stays openable
SCHEMA = "CREATE TABLE IF NOT EXISTS user_links (url TEXT PRIMARY KEY, at REAL)"


def _clean(url: str) -> str:
    return url.strip().rstrip(".,;:!?")


def remember(text: str) -> None:
    urls = {_clean(u) for u in URL.findall(text or "")}
    if not urls:
        return
    with market.db() as c:
        c.execute(SCHEMA)
        c.executemany("INSERT OR REPLACE INTO user_links VALUES (?, ?)", [(u[:2000], time.time()) for u in urls])


def found(urls: list[str]) -> None:
    """Result URLs from search_news: fixed by the search, not written by the model."""
    rows = [(u[:2000], time.time()) for u in urls if isinstance(u, str) and URL.fullmatch(u)]
    if rows:
        with market.db() as c:
            c.execute(SCHEMA)
            c.executemany("INSERT OR REPLACE INTO user_links VALUES (?, ?)", rows)


def pasted(url: str) -> bool:
    with market.db() as c:
        c.execute(SCHEMA)
        r = c.execute("SELECT at FROM user_links WHERE url=?", (url.strip(),)).fetchone()
    return bool(r) and time.time() - r[0] < KEEP
