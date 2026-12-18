"""Failed Rally research batches. Only explicit confirmation starts the fixed replay.

The chat receives stable references and measured summaries. Raw data, daily marks
and trade logs stay on the local web server. No model or broker calls in the queue.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from contextlib import suppress
from datetime import date

from aiohttp import web

import i18n
import market
import rally_engine
import rally_source

log = logging.getLogger("rally")
VARIANTS = [(rule, hold) for rule in rally_engine.RULES for hold in rally_engine.HOLDS]
ACTIVE = ("queued", "running")
SCHEMA = """
CREATE TABLE IF NOT EXISTS rally_batches(
 id INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, created REAL NOT NULL,
 spec TEXT NOT NULL, state TEXT NOT NULL, meta TEXT, error TEXT,
 completed INTEGER DEFAULT 0, failed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS rally_variants(
 batch INTEGER NOT NULL, variant TEXT NOT NULL, summary TEXT NOT NULL, result TEXT NOT NULL,
 PRIMARY KEY(batch, variant));
"""


def wants_plan(text: str) -> bool:
    """An explicit replay request offers the plan, never executes a screen or spends API calls."""
    text = unicodedata.normalize("NFKC", text)
    name = re.search(r"failed[\s_-]*rally|反発失敗|フェイルド[・\s]*ラリー", text, re.I)
    replay = re.search(r"back[\s-]*test|バックテスト|一括検証|10(?:案|パターン).{0,8}検証", text, re.I)
    if not name or not replay or re.search(r"しないで|不要|せず|実行しない|\b(?:do not|don't|without)\b", text, re.I):
        return False
    if re.search(r"(?:バックテスト|検証)(?:を|で)?(?:して|実行して|試し|やって|回して)"
                 r"|\b(?:start|launch|rerun)\b|^\s*(?:please\s+)?(?:backtest|run)\b", text, re.I):
        return True
    return not re.search(r"結果|成績|解説|説明|仕組み|とは|比較|分析|教えて|前回|実行済み"
                         r"|\b(?:results?|explain|why|how|compare|previous|analyze)\b", text, re.I)


def plan_text(has_files: bool = False) -> str:
    if i18n.lang() == "en":
        note = " Chat attachments are excluded from this test." if has_files else ""
        return ("Test whether declines continue after a failed rebound. Review the dates, source and costs "
                "for 10 fixed short variants. Only the settings on the form will run." + note)
    note = "チャットの添付ファイルは今回の検証には使いません。" if has_files else ""
    return ("反発失敗後も下落が続くか、日足・週足と保有5期間の計10案で検証できます。"
            "実行前に期間・データ・費用をご確認ください。条件表にある設定だけが適用されます。" + note)


def _error(code: str, status: int = 400) -> web.Response:
    return web.json_response({"error": code}, status=status)


def _plan(body: dict) -> tuple[str, dict]:
    if not isinstance(body, dict) or set(body) != {"request_id", "start", "end", "source", "cost_bps", "borrow_pct"}:
        raise ValueError
    key = body["request_id"]
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError
    spec = {k: v for k, v in body.items() if k != "request_id"}
    for k in ("start", "end"):
        if date.fromisoformat(spec[k]).isoformat() != spec[k]:
            raise ValueError
    if spec["start"] >= spec["end"] or spec["source"] not in ("FMP", "CSV"):
        raise ValueError
    for k, cap in (("cost_bps", 500), ("borrow_pct", 100)):
        if type(spec[k]) not in (float, int) or not 0 <= spec[k] <= cap:
            raise ValueError
    return key, spec


def _batch(row) -> dict:
    return dict(json.loads(row["spec"]), id=row["id"], created=row["created"], state=row["state"],
                completed=row["completed"], failed=row["failed"], error=row["error"],
                meta=json.loads(row["meta"] or "{}"))


def _read(bid: int) -> dict:
    with market.db() as db:
        row = db.execute("SELECT * FROM rally_batches WHERE id=?", (bid,)).fetchone()
        if row is None:
            raise web.HTTPNotFound()
        b = _batch(row)
        if b["state"] not in ACTIVE:
            rows = db.execute("SELECT result FROM rally_variants WHERE batch=? ORDER BY variant", (bid,))
            b["variants"] = [json.loads(r[0]) for r in rows]
        return b


def context(ref: dict) -> str:
    """Resolve the selection at send time. Never accept client-supplied metrics or arbitrary files."""
    if not isinstance(ref, dict) or set(ref) != {"id", "variants"}:
        raise web.HTTPBadRequest()
    bid, ids = ref.get("id"), ref.get("variants")
    if (type(bid) is not int or not 0 < bid < 2**63 or not isinstance(ids, list) or not 1 <= len(ids) <= 4
            or not all(isinstance(v, str) and re.fullmatch("FR-(?:0[1-9]|10)", v) for v in ids)
            or len(set(ids)) != len(ids)):
        raise web.HTTPBadRequest()
    with market.db() as db:
        row = db.execute("SELECT * FROM rally_batches WHERE id=?", (bid,)).fetchone()
        rows = db.execute("SELECT variant, summary FROM rally_variants WHERE batch=?", (bid,))
        summaries = {r[0]: json.loads(r[1]) for r in rows}
    if not row or row["state"] in ACTIVE or any(i not in summaries or "metrics" not in summaries[i] for i in ids):
        raise web.HTTPBadRequest()
    batch = _batch(row)
    source = {k: batch["meta"].get(k) for k in ("valid", "requested", "last_session", "excluded")}
    result = dict(batch_id=bid, **json.loads(row["spec"]), coverage=source, variants=[summaries[i] for i in ids])
    return ("\n\n<<<Failed Rally backtest, measured research data only. Percentage points, negative DD. "
            "Fixed sample, data availability through cutoff may bias selection. Short at next open after release, "
            "$100k, 10% prior NAV per name, "
            "up to 8, per-side cost_bps and annual borrow_pct. Cite batch and variant IDs. No live orders.\n"
            + json.dumps(result, allow_nan=False) + "\n>>>")


class Batches:
    """A single bounded worker per app. Avoid parallel FMP pulls and chat-turn contention."""

    def __init__(self, chat):
        self.chat = chat
        self.wake = asyncio.Event()
        self.current = None
        self.job = None

    def setup(self):
        # Never silently reissue a paid data request after a restart.
        with market.db() as db:
            db.executescript(SCHEMA)
            db.execute("""UPDATE rally_batches SET state=CASE WHEN completed>0 THEN 'partial' ELSE 'failed' END,
                          error='interrupted' WHERE state='running'""")
        self.wake.set()

    async def lifetime(self, app):
        self.setup()
        worker = asyncio.create_task(self.worker())
        yield
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker

    async def index(self, req):
        with market.db() as db:
            recent = [_batch(r) for r in db.execute("SELECT * FROM rally_batches ORDER BY id DESC LIMIT 50")]
        return web.json_response({"available": await asyncio.to_thread(rally_source.available), "batches": recent})

    async def detail(self, req):
        def response(bid):
            # A completed batch can exceed 1 MiB. Negotiate compression only
            # for large responses and keep both encoding steps off the event loop.
            limit = 64 * 1024
            data = json.dumps(_read(bid), allow_nan=False, separators=(",", ":"))
            result = web.Response(text=data, content_type="application/json",
                                  headers={"Cache-Control": "no-store", "Vary": "Accept-Encoding"},
                                  zlib_executor_size=limit)
            if len(data) > limit:
                result.enable_compression()
            return result

        return await asyncio.to_thread(response, int(req.match_info["bid"]))

    async def submit(self, req):
        try:
            key, spec = _plan(await req.json())
        except (TypeError, ValueError):
            return _error("invalid_plan")
        avail = await asyncio.to_thread(rally_source.available)
        with market.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,spec FROM rally_batches WHERE request_id=?", (key,)).fetchone()
            if row:
                if json.loads(row["spec"]) != spec:
                    return _error("duplicate", 409)
                return web.json_response({"id": row["id"]})
            if not avail["ready"]:
                return _error("skill_missing")
            if not avail[spec["source"].lower()]:
                return _error(spec["source"].lower() + "_missing")
            if not avail["earliest"] <= spec["start"] < spec["end"] <= avail["latest"]:
                return _error("invalid_range")
            if db.execute("SELECT count(*) FROM rally_batches WHERE state IN ('queued','running')").fetchone()[0] >= 3:
                return _error("queue_full", 429)
            bid = db.execute("INSERT INTO rally_batches(request_id,created,spec,state) VALUES(?,?,?,'queued')",
                             (key, time.time(), json.dumps(spec))).lastrowid
        self.wake.set()
        label = "Queued 10 variants" if i18n.lang() == "en" else "10案を受け付けました"
        self.notify(bid, f"{spec['start']} – {spec['end']} · {label}")
        return web.json_response({"id": bid}, status=202)

    async def cancel(self, req):
        bid = int(req.match_info["bid"])
        if self.current == bid and self.job and not self.job.done():
            self.job.cancel()
        else:
            with market.db() as db:
                changed = db.execute("UPDATE rally_batches SET state='cancelled' WHERE id=? AND state='queued'", (bid,))
                if not changed.rowcount:
                    return _error("finished", 409)
        return web.json_response({"ok": True})

    async def worker(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            while True:
                with market.db() as db:
                    row = db.execute("SELECT * FROM rally_batches WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
                    if not row:
                        break
                    bid = row["id"]
                    if not db.execute("UPDATE rally_batches SET state='running' WHERE id=? AND state='queued'", (bid,)).rowcount:
                        continue
                self.current = bid
                self.job = asyncio.create_task(self.run(bid, json.loads(row["spec"])))
                error = None
                try:
                    await self.job
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    error = "cancelled"
                except rally_source.SourceError as exc:
                    error = exc.code
                except Exception as exc:  # never forward subprocess output or paths to chat
                    log.error("Failed Rally #%d failed (%s)", bid, type(exc).__name__)
                    error = "invalid_output"
                finally:
                    self.current = self.job = None
                self.finish(bid, error)

    async def run(self, bid: int, spec: dict):
        work = market.RUN / "rally-runs" / str(bid)
        work.mkdir(mode=0o700, parents=True)
        data, meta = await rally_source.prepare(work, spec["start"], spec["end"], spec["source"])
        with market.db() as db:
            db.execute("UPDATE rally_batches SET meta=? WHERE id=?", (json.dumps(meta, allow_nan=False), bid))
        for i, (rule, hold) in enumerate(VARIANTS, 1):
            vid = f"FR-{i:02}"
            try:
                result = await asyncio.to_thread(rally_engine.simulate, data, rule, hold,
                                                 spec["cost_bps"], spec["borrow_pct"])
                result["id"] = vid
                raw = json.dumps(result, allow_nan=False)
                summary = {k: result[k] for k in ("id", "rule", "hold", "metrics")}
            except Exception as exc:
                log.error("Failed Rally #%d %s failed (%s)", bid, vid, type(exc).__name__)
                summary = dict(id=vid, rule=rule, hold=hold, error="simulation_failed")
                raw = json.dumps(summary)
            failed = int("error" in summary)
            with market.db() as db:
                db.execute("INSERT INTO rally_variants VALUES(?,?,?,?)", (bid, vid, json.dumps(summary), raw))
                db.execute("UPDATE rally_batches SET completed=completed+?, failed=failed+? WHERE id=?",
                           (1 - failed, failed, bid))

    def finish(self, bid: int, error: str | None):
        with market.db() as db:
            done, failed = db.execute("SELECT completed,failed FROM rally_batches WHERE id=?", (bid,)).fetchone()
            state = "done" if done == len(VARIANTS) else "partial" if done else "failed"
            if error == "cancelled" and not done:
                state = "cancelled"
            db.execute("UPDATE rally_batches SET state=?,error=? WHERE id=?", (state, error, bid))
        count = f"{done}/10 completed, {failed} failed" if i18n.lang() == "en" else f"完了 {done}/10案・計算エラー {failed}案"
        if error:
            count += f" ({error})"
        self.notify(bid, count)

    def notify(self, bid: int, text: str):
        try:
            self.chat.add("agent", f"Failed Rally #{bid} · {text}", "rally", rally_id=bid)
        except OSError:
            log.warning("Could not persist chat notice for Failed Rally #%d", bid)


def routes(app, chat):
    batches = Batches(chat)
    app.cleanup_ctx.append(batches.lifetime)
    app.add_routes([web.get("/api/rally", batches.index), web.post("/api/rally", batches.submit),
                    web.get(r"/api/rally/{bid:\d{1,18}}", batches.detail),
                    web.post(r"/api/rally/{bid:\d{1,18}}/cancel", batches.cancel)])
