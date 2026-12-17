"""Attachments for the chat: images, PDFs and long pasted text.

The chat model cannot see images, so each attachment becomes text when it arrives:
an image is read by a vision model (the picture is sent to OpenCode for that), a PDF's text is taken out here,
and pasted text is kept as is. Files stay in RUN/attachments on this machine.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

import aiohttp

import market

DIR = market.RUN / "attachments"
VISION_MODEL = os.environ.get("DEMO_VISION_MODEL", "glm-5.3-flash")
OPENCODE = "https://opencode.ai/inference/openai/v1/chat/completions"
MAX_BYTES = 10 * 1024 * 1024
MAX_TEXT = 20000  # characters of one attachment given to the model
MAX_PAGES = 60
MAX_PIXELS = 40_000_000
MAX_PDF_TEXT = 400_000  # characters taken from one PDF
SCHEMA = """CREATE TABLE IF NOT EXISTS attachments (id INTEGER PRIMARY KEY, created REAL, name TEXT, kind TEXT,
                                                       file TEXT, text TEXT, note TEXT);"""
READ_IMAGE = """Describe this image for someone who cannot see it, so they can discuss it. Write plain text, no preamble.
If it is a price chart: the ticker or name, the time frame and date range shown, the price scale, the latest price,
the trend, highs and lows with their levels, indicators and lines drawn (moving averages, volume, trendlines, labels),
and anything marked by the person. Copy every number and label you can read exactly; say "unreadable" rather than guess.
If it is a table, screenshot or document, transcribe its text and numbers. Do not give advice or predictions.
Answer in the language of the text in the image; if there is none, in Japanese."""


class AttachError(Exception):
    """A message that is safe to show the user."""


@contextmanager
def _db():
    with market.db() as c:
        c.executescript(SCHEMA)
        yield c


def _name(v: str, default: str) -> str:
    v = re.sub(r"[\x00-\x1f/\\\\]", "", str(v or "")).strip()
    return v[:80] or default


def _key() -> str:
    k = os.environ.get("OPENCODE_API_KEY", "")
    if not k:
        try:
            k = json.loads((Path.home() / ".local/share/opencode/auth.json").read_text())["opencode"]["key"]
        except (OSError, KeyError, ValueError):
            k = ""
    return k


def _jpeg(data: bytes) -> bytes:
    """Any image the browser sends, re-encoded as a JPEG of at most 2000 px (this also drops anything hidden in it)."""
    from PIL import Image, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        im = Image.open(io.BytesIO(data))  # reads the header only
        if im.width * im.height > MAX_PIXELS:
            raise AttachError("画像が大きすぎます。")
        im.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AttachError("画像が大きすぎます。") from None
    except (UnidentifiedImageError, OSError, ValueError):
        raise AttachError("画像として読めませんでした。PNG か JPEG で送ってください。") from None
    im.thumbnail((2000, 2000))
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue()


async def _read_image(http: aiohttp.ClientSession, jpeg: bytes) -> str:
    key = _key()
    if not key:
        raise AttachError("画像を読むための設定がありません。")
    body = {"model": VISION_MODEL, "max_tokens": 6000, "messages": [{"role": "user", "content": [
        {"type": "text", "text": READ_IMAGE},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}}]}]}
    try:
        async with http.post(OPENCODE, json=body, timeout=aiohttp.ClientTimeout(total=120),
                             headers={"Authorization": "Bearer " + key, "User-Agent": "trading-demo/1"}) as r:
            if r.status != 200:
                raise AttachError(f"画像を読めませんでした（HTTP {r.status}）。")
            d = await r.json()
    except aiohttp.ClientError as e:
        raise AttachError(f"画像を読めませんでした（{type(e).__name__}）。") from None
    text = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not text.strip():
        raise AttachError("画像から何も読み取れませんでした。")
    return text.strip()


def _read_pdf(data: bytes) -> tuple[str, str]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted:
            raise AttachError("パスワード付きの PDF は読めません。")
        parts, size = [], 0
        for i, page in enumerate(r.pages[:MAX_PAGES]):
            t = (page.extract_text() or "").strip()[:MAX_PDF_TEXT - size]
            parts.append(f"[p.{i + 1}]\n{t}")
            size += len(t)
            if size >= MAX_PDF_TEXT:
                break
    except (PdfReadError, ValueError, RecursionError):
        raise AttachError("PDF として読めませんでした。") from None
    text = "\n\n".join(parts)
    note = f"{len(r.pages)} ページ" + (f"（最初の {MAX_PAGES} ページだけ）" if len(r.pages) > MAX_PAGES else "")
    if len(re.sub(r"\[p\.\d+\]|\s", "", text)) < 100:
        raise AttachError("この PDF には文字がほとんどありません。画像だけの PDF は、ページを画像にして送ってください。")
    return text, note


async def add(http: aiohttp.ClientSession, name: str, mime: str, data: bytes | None = None, text: str | None = None) -> dict:
    """Store one attachment and turn it into text. Raises AttachError with a message for the user."""
    DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if text is not None:
        text = text.replace("\r\n", "\n").strip()
        if not text:
            raise AttachError("空のテキストです。")
        if len(text) > 200_000:
            raise AttachError("テキストが長すぎます（20万字まで）。")
        kind = "markdown" if re.search(r"(?m)^(#{1,6} |[-*] |\d+\. |\|.+\|$|```)", text) else "text"
        body, ext, note = text.encode("utf-8"), ".md" if kind == "markdown" else ".txt", f"{len(text):,} 字"
        content = text
    else:
        if not data:
            raise AttachError("ファイルが空です。")
        if len(data) > MAX_BYTES:
            raise AttachError("ファイルが大きすぎます（10MB まで）。")
        if mime.startswith("image/"):
            kind, ext = "image", ".jpg"
            body = await asyncio.wait_for(asyncio.to_thread(_jpeg, data), 30)
            content, note = await _read_image(http, body), "画像"
        elif mime == "application/pdf" or data[:5] == b"%PDF-":
            kind, ext, body = "pdf", ".pdf", data
            content, note = await asyncio.wait_for(asyncio.to_thread(_read_pdf, data), 60)
        elif mime.startswith("text/") or name.lower().endswith((".md", ".txt", ".csv")):
            try:
                return await add(http, name, "text/plain", text=data.decode("utf-8"))
            except UnicodeDecodeError:
                raise AttachError("テキストの文字コードが読めませんでした（UTF-8 にしてください）。") from None
        else:
            raise AttachError("送れるのは画像、PDF、テキストです。")
    with _db() as c:
        aid = c.execute("INSERT INTO attachments (created, name, kind, text, note) VALUES (?, ?, ?, ?, ?)",
                        (time.time(), _name(name, "添付"), kind, content, note)).lastrowid
        fname = f"{aid}{ext}"
        c.execute("UPDATE attachments SET file=? WHERE id=?", (fname, aid))
    old = os.umask(0o077)
    try:
        (DIR / fname).write_bytes(body)
    finally:
        os.umask(old)
    return info(aid)


def info(aid: int) -> dict | None:
    with _db() as c:
        r = c.execute("SELECT id, name, kind, note, length(text) AS chars FROM attachments WHERE id=?", (aid,)).fetchone()
    return dict(r) if r else None


def path(aid: int) -> tuple[Path, str] | None:
    with _db() as c:
        r = c.execute("SELECT file, kind FROM attachments WHERE id=?", (aid,)).fetchone()
    if not r or not r["file"]:
        return None
    return DIR / r["file"], r["kind"]


def for_model(ids: list[int]) -> str:
    """The attachments as text blocks to put after the user's message."""
    out = []
    with _db() as c:
        for aid in ids:
            r = c.execute("SELECT name, kind, text, note FROM attachments WHERE id=?", (aid,)).fetchone()
            if not r:
                continue
            what = {"image": "画像（別のモデルが読み取った内容）", "pdf": "PDF の本文", "markdown": "貼り付けたテキスト",
                    "text": "貼り付けたテキスト"}[r["kind"]]
            text = r["text"]
            cut = f"（長いので最初の {MAX_TEXT:,} 字だけ。全体は {len(text):,} 字）" if len(text) > MAX_TEXT else ""
            out.append(f"--- 添付: {r['name']}（{what}、{r['note']}）{cut} ---\n{text[:MAX_TEXT]}\n--- 添付ここまで ---")
    return "\n\n".join(out)
