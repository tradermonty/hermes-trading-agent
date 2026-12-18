"""Mobile web app for the trading research runtime.

Serves one page that runs the public `hermes-trading` CLI on synthetic data:
the `example week` working directory under ~/.trading-app/week. It never
reads the normal state directory, never calls a broker or a model, and
places no orders. Every screen is research output with a human decision gate.

Access: with no passphrase set, only this machine and devices on the
Tailscale network (100.64.0.0/10, fd7a:115c:a1e0::/48) may look. Set
APP_PASS to add a passphrase gate (cookie). Bind addresses come from
HOSTS (comma separated).
"""
from __future__ import annotations

import os

# The python.org installer leaves Python without CA certificates until "Install Certificates" is run.
# Use certifi's bundle when nothing else is set, so HTTPS works on a fresh machine (the Mac mini).
if not os.environ.get("SSL_CERT_FILE"):
    try:
        import certifi
        os.environ["SSL_CERT_FILE"] = certifi.where()
    except ImportError:
        pass
import asyncio
import hashlib
from urllib.parse import quote, urlparse
import hmac
import ipaddress
import json
import logging
import re
import secrets
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

import chat
import i18n
import explainers
import history

HERE = Path(__file__).parent
STATIC = HERE / "static"
RUN = Path(os.environ.get("TRADING_APP_HOME", Path.home() / ".trading-app"))
CHAT_ON = os.environ.get("CHAT", "1") == "1"  # CHAT=0: no Hermes and no model calls of any kind
CHECKS = os.environ.get("APP_CHECKS") == "1"  # Review > Checks (concentration, Lab results): off until tried out
WEEK = RUN / "week"
BIN = os.environ.get("HERMES_TRADING_BIN", "hermes-trading")
BY = "Owner"
NY = ZoneInfo("America/New_York")
DEMO_WEEK = ("2026-12-07", "2026-12-11", "2026-12-12T10:00:00-05:00")
PASS = os.environ.get("APP_PASS", "")
KEY = os.environ.get("APP_KEY") or secrets.token_hex(24)
TOKEN = hmac.new(KEY.encode(), b"gate:" + PASS.encode(), hashlib.sha256).hexdigest()
fails: list[float] = []
lock = asyncio.Lock()  # one CLI run at a time: the state files are shared


# --- CLI ---------------------------------------------------------------------

def _env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(WEEK / "home"), "LANG": "en_US.UTF-8",
            "HERMES_TRADING_STATE_DIR": str(WEEK / "state"), "HERMES_TRADING_CONFIG": str(WEEK / "runtime.yaml")}


async def cli(*args: str, stdin: str | None = None, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    async with lock:
        proc = await asyncio.create_subprocess_exec(
            BIN, *args, env=env or _env(), stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), 60)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "", "timed out"
    return proc.returncode, out.decode(), err.decode()


def _error(err: str, code: int) -> web.Response:
    lines = [ln for ln in err.strip().splitlines() if ln.strip()]
    # code is an HTTP status (404, 422) or a CLI exit code; exit codes answer 400
    return web.json_response({"error": lines[-1] if lines else f"exit {code}"}, status=code if 400 <= code < 600 else 400)


async def ensure_demo() -> None:
    """Create (or top up) the synthetic week. Reruns add nothing."""
    RUN.mkdir(mode=0o700, exist_ok=True)
    code, _out, err = await cli("example", "week", "--workdir", str(WEEK), env={
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(RUN), "LANG": "en_US.UTF-8"})
    if code != 0:
        raise SystemExit(f"example week failed: {err.strip()[-400:]}")


# --- API -----------------------------------------------------------------------

async def api_market(req: web.Request) -> web.Response:
    import market
    with market.db() as c:
        run = c.execute("SELECT * FROM runs ORDER BY at DESC LIMIT 1").fetchone()
    en = i18n.lang() == "en"
    quotes = market.snapshot()
    newest = max((q.get("fetched_at") or "" for q in quotes), default="")
    none_new = bool(run) and not run["quotes"]  # the last collection fetched no quote at all
    for q in quotes:  # every quote of one collection shares its time; an older one could not be refreshed
        q["stale"] = none_new or (bool(q.get("fetched_at")) and q["fetched_at"] < newest)
    return web.json_response({"quotes": i18n.quotes(quotes) if en else quotes, "notes": market.notes(3, 3),
                              "news": market.headlines(2, limit=12), "source": market.PRICE_SOURCE,
                              "last_run": dict(run) if run else None})


async def api_compass(req: web.Request) -> web.Response:
    import compass
    rows = compass.latest(1)
    s = rows[0] if rows else {}
    return web.json_response(i18n.compass(s) if i18n.lang() == "en" else s)


async def api_calendar(req: web.Request) -> web.Response:
    import events
    rows = events.calendar(3, 10)
    return web.json_response({"events": i18n.events(rows) if i18n.lang() == "en" else rows})


async def api_draft(req: web.Request) -> web.Response:
    """A record draft the agent made in the chat. POST {"action": "save"|"discard"} decides it once."""
    import journal
    try:
        did = int(req.match_info["did"])
    except ValueError:
        return _error("not found", 404)
    d = journal.load_draft(did)
    if not d:
        return _error("not found", 404)
    if chat.Chat._blocked(" ".join(str(d.get(k, "")) for k in ("setup", "rationale", "skip_reason"))):
        return web.json_response({"blocked": True})
    if req.method == "GET":
        return web.json_response(d)
    action = (await req.json()).get("action")
    if d["status"] != "draft":
        return web.json_response(d, status=409)
    if action == "discard":
        journal.mark_draft(did, "discarded")
    elif action == "save":
        if not journal.mark_draft(did, "saving"):
            return web.json_response(journal.load_draft(did), status=409)
        fields = {k: d[k] for k in ("ticker", "decision", "decision_date", "setup", "rationale", "skip_reason")}

        async def save() -> web.Response:
            resp = await _save_record(fields)  # an exception leaves the draft 'saving': never saved twice
            if resp.status == 200:
                journal.finish_draft(did, json.loads(resp.body).get("record_id", ""))
            else:
                journal.reopen_draft(did)  # the CLI refused it: nothing was written
            return resp

        # shield: a dropped request does not stop a save half way or reopen a draft whose record exists
        resp = await asyncio.shield(asyncio.ensure_future(save()))
        if resp.status != 200:
            return resp
    else:
        return _error("action must be save or discard", 400)
    return web.json_response(journal.load_draft(did))


async def api_journal(req: web.Request) -> web.Response:
    """GET: the latest daily journals. POST: write today's now (New York date) from today's chat."""
    import journal
    if req.method == "POST":
        if "make_journal" not in req.app:
            return _error("chat is off", 400)
        day = datetime.now(NY).date().isoformat()
        text = await req.app["make_journal"](req.app, day)
        if not text:
            return web.json_response({"made": False, "journals": journal.journals()})
    return web.json_response({"made": req.method == "POST", "journals": journal.journals()})


async def api_attach(req: web.Request) -> web.Response:
    """POST {name, type, data: base64} or {name, text}: store an attachment and read it into text.
    GET /api/attach/{aid}: the stored file, for the chat to show."""
    import base64
    import binascii

    import aiohttp
    if not CHAT_ON:
        return _error("attachments need the chat (CHAT=1)", 404)

    import attachments
    if req.method == "GET":
        try:
            found = attachments.path(int(req.match_info["aid"]))
        except ValueError:
            found = None
        if not found or not found[0].exists():
            return web.Response(status=404)
        file, kind = found
        ctype = {"image": "image/jpeg", "pdf": "application/pdf", "markdown": "text/plain; charset=utf-8",
                 "text": "text/plain; charset=utf-8"}[kind]
        return web.FileResponse(file, headers={"Content-Type": ctype, "X-Content-Type-Options": "nosniff",
                                               "Content-Disposition": "inline", "Cache-Control": "private, max-age=86400",
                                               "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"})
    body = await req.json()
    name, mime = str(body.get("name") or ""), str(body.get("type") or "")
    http = req.app.get("http")
    own = http is None
    if own:
        http = aiohttp.ClientSession()
    try:
        if "text" in body:
            return web.json_response(await attachments.add(http, name or "貼り付けたテキスト", "text/plain", text=str(body["text"])))
        try:
            data = base64.b64decode(str(body.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            return _error("ファイルを受け取れませんでした。", 400)
        return web.json_response(await attachments.add(http, name, mime, data=data))
    except attachments.AttachError as e:
        return _error(str(e), 400)
    except TimeoutError:
        return _error("読み込みに時間がかかりすぎました。小さいファイルで試してください。", 400)
    finally:
        if own:
            await http.close()


async def api_settings(req: web.Request) -> web.Response:
    if req.method == "POST":
        try:
            i18n.set_lang(str((await req.json()).get("lang")))
        except ValueError:
            return _error("lang must be ja or en", 400)
    return web.json_response({"lang": i18n.lang(), "checks": CHECKS, "chat": CHAT_ON})


async def api_today(req: web.Request) -> web.Response:
    now = datetime.now(NY)
    code, out, err = await cli("market", "session", "--json")
    session = json.loads(out)["session"] if code == 0 else {"status": "degraded", "reason": err.strip()[-200:]}
    code, out, _ = await cli("review", "followup", "list", "--json")
    follow = json.loads(out)["counts"] if code == 0 else {}
    records = sorted((WEEK / "state" / "reviews" / "records").glob("*.json"))
    return web.json_response({"now": now.isoformat(timespec="minutes"), "session": session,
                              "followups": follow, "records": len(records),
                              "data": "synthetic example week (fictional SYN-* symbols)"})


async def _skills_update_loop() -> None:
    """Refresh claude-trading-skills once a week while the server runs (run.sh does it at start)."""
    stamp = RUN / "skills-updated"
    while True:
        await asyncio.sleep(3600)
        try:
            age = time.time() - float(stamp.read_text().strip())
        except (OSError, ValueError):
            age = 1e9
        if age < 7 * 86400:
            continue
        try:
            proc = await asyncio.create_subprocess_exec("bash", str(HERE / "update_skills.sh"),
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            logging.info("skills update (exit %s): %s", proc.returncode, out.decode(errors="replace")[-600:])
            ok = proc.returncode == 0
        except Exception:  # noqa: BLE001
            logging.exception("skills update failed")
            ok = False
        if not ok:
            stamp.write_text(str(int(time.time() - 6 * 86400)))  # try again in a day, not every hour


async def _start_skills_update(app_: web.Application) -> None:
    app_["skills_update"] = asyncio.create_task(_skills_update_loop())


def _records() -> list[dict]:
    out = []
    for path in sorted((WEEK / "state" / "reviews" / "records").glob("*.json"), reverse=True)[:30]:
        try:
            r = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        rec = r.get("record", r)
        out.append({k: rec.get(k) for k in ("record_id", "ticker", "setup", "decision", "decision_date",
                                            "rationale", "skip_reason")} | {"record_id": r.get("record_id", path.stem)})
    return out


async def api_reviews(req: web.Request) -> web.Response:
    """GET: recent weeks, newest first, each with its summary, daily diaries and decision records.
    POST {"week": "YYYY-MM-DD"}: write that week's summary now (a Monday; default: this week)."""
    import journal
    from datetime import date, timedelta
    today = datetime.now(NY).date()
    if req.method == "POST":
        if "make_weekly" not in req.app:
            return _error("chat is off", 400)
        try:
            week = journal.monday(date.fromisoformat(str((await req.json()).get("week") or today))).isoformat()
        except ValueError:
            return _error("week must be YYYY-MM-DD", 400)
        if await req.app["make_weekly"](req.app, week) is False:
            return _error("the summary could not be written; try again later", 502)
    folder = WEEK / "state" / "reviews" / "records"
    weeks = {journal.monday(today).isoformat()}
    weeks |= {w["week"] for w in journal.weeklies(26)}
    weeks |= {journal.monday(date.fromisoformat(j["day"])).isoformat() for j in journal.journals(120)}
    weeks |= {journal.monday(date.fromisoformat(r["decision_date"])).isoformat()
              for r in journal.records(folder) if r.get("decision_date")}
    out = []
    for week in sorted(weeks, reverse=True)[:26]:
        last = (date.fromisoformat(week) + timedelta(days=6)).isoformat()
        out.append({"week": week, "last": last, "summary": journal.weekly(week),
                    "journals": journal.journals_between(week, last)[::-1], "records": journal.records(folder, week, last)})
    return web.json_response({"weeks": out, "this_week": journal.monday(today).isoformat()})


async def api_records(req: web.Request) -> web.Response:
    return web.json_response({"records": _records()})


async def api_record_save(req: web.Request) -> web.Response:
    return await _save_record(await req.json())


async def _save_record(body: dict) -> web.Response:
    allowed = {"ticker", "setup", "decision", "decision_date", "rationale", "skip_reason", "evaluability"}
    record = {k: str(v).strip() for k, v in body.items() if k in allowed and str(v).strip()}
    record.setdefault("evaluability", "assessable")
    record["outcome"] = {"status": "open" if record.get("decision") == "enter" else "unknown"}
    code, out, err = await cli("review", "record", "--file", "-", "--json", stdin=json.dumps(record))
    if code != 0:
        return _error(err, code)
    return web.json_response(json.loads(out))


async def api_weekly(req: web.Request) -> web.Response:
    mode = req.query.get("mode", "trade")
    if mode not in ("trade", "investment", "both"):
        return web.json_response({"error": "mode"}, status=400)
    first, last, as_of = (req.query.get("from") or DEMO_WEEK[0], req.query.get("to") or DEMO_WEEK[1],
                          req.query.get("as_of") or DEMO_WEEK[2])
    args = ["review", "weekly", "--mode", mode, "--from", first, "--to", last, "--as-of", as_of]
    if mode != "trade":
        args += ["--portfolio", str(WEEK / "inputs" / "portfolio-core.yaml")]
    code, out, err = await cli(*args)
    if code not in (0, 1):
        return _error(err, code)
    return web.json_response({"markdown": out})


async def api_followups(req: web.Request) -> web.Response:
    on = req.query.get("on") or datetime.now(NY).date().isoformat()
    code, out, err = await cli("review", "followup", "list", "--on", on, "--json")
    if code != 0:
        return _error(err, code)
    return web.json_response(json.loads(out))


async def api_followup_act(req: web.Request) -> web.Response:
    """complete / defer / withdraw. The page asks the person to confirm first (the CLI asks on a terminal)."""
    from hermes_trading_runtime import followups
    from hermes_trading_runtime.review import ReviewError

    body = await req.json()
    action, fid = body.get("action"), req.match_info["fid"]
    if action not in ("complete", "defer", "withdraw"):
        return web.json_response({"error": "action"}, status=400)
    state = WEEK / "state"
    async with lock:
        try:
            followups.check_action(state, fid, action, by=BY, due=body.get("due") or None)
            item = followups.act(state, fid, action, by=BY, note=body.get("note") or None,
                                 due=body.get("due") or None)
        except ReviewError as exc:
            return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "item": item})


async def api_portfolio(req: web.Request) -> web.Response:
    if not CHECKS:
        raise web.HTTPNotFound()
    cap = req.query.get("cap", "30")
    code, out, err = await cli("portfolio", "check", "--snapshot", str(WEEK / "inputs" / "snapshot.json"),
                               "--cap-pct", cap, "--as-of", "2026-12-11T16:30:00-05:00")
    if code not in (0, 1):
        return _error(err, code)
    return web.json_response({"markdown": out})


async def api_lab(req: web.Request) -> web.Response:
    if not CHECKS:
        raise web.HTTPNotFound()
    if req.method == "POST":
        text = (await req.json()).get("json", "")
        if len(text) > 256 * 1024:
            return web.json_response({"error": "too large"}, status=400)
        with tempfile.NamedTemporaryFile("w", suffix=".json", dir=RUN, delete=False, encoding="utf-8") as f:
            f.write(text)
            path = f.name
    else:
        lang = "ja" if req.query.get("lang") == "ja" else "en"
        path = str(Path(__file__).resolve().parents[1] / "runtime" / "tests" / "fixtures" / "lab" / f"handoff_{lang}.json")
    try:
        code, out, err = await cli("review", "lab-check", "--file", path)
    finally:
        if req.method == "POST":
            Path(path).unlink(missing_ok=True)
    if code == 0:
        return web.json_response({"valid": True, "markdown": out})
    if code == 1:
        return web.json_response({"valid": False, "markdown": "\n".join(err.strip().splitlines())})
    return _error(err, code)


# --- gate and pages --------------------------------------------------------------

_PORT = os.environ.get("PORT", "8766")
# Host names this server answers to. Anything else (a rebinding domain pointing at this machine) is refused.
ALLOWED_HOSTS = {f"{h}:{_PORT}" for h in ["127.0.0.1", "localhost", "[::1]"]
                 + [h.strip() for h in os.environ.get("HOSTS", "127.0.0.1").split(",") if h.strip()]}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
# An HTTPS address in front of this server (tailscale serve, tailnet only), e.g.
# PUBLIC_ORIGIN=https://my-mac.tailnet.ts.net:8443. Push notifications on iOS need HTTPS.
PUBLIC_ORIGIN = os.environ.get("PUBLIC_ORIGIN", "").rstrip("/")
if PUBLIC_ORIGIN:
    _pub = urlparse(PUBLIC_ORIGIN)
    ALLOWED_ORIGINS.add(PUBLIC_ORIGIN)
    ALLOWED_HOSTS.update({_pub.netloc, _pub.hostname or ""})


def _same_origin(req: web.Request) -> bool:
    """A state-changing request must come from this page: Origin, when the browser sends it, must be our own host."""
    origin = req.headers.get("Origin")
    return origin is None or origin in ALLOWED_ORIGINS


TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def _local_or_tailnet(remote: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(remote or "")
    except ValueError:
        return False
    return ip.is_loopback or any(ip in net for net in TAILNET)


def _allowed(req: web.Request) -> bool:
    if not PASS:
        return _local_or_tailnet(req.remote)
    return hmac.compare_digest(req.cookies.get("gate", "").encode(), TOKEN.encode())


def _page(name: str, note: str = "", status: int = 200) -> web.Response:
    html = (STATIC / name).read_text("utf-8").replace("__NOTE__", note)
    return web.Response(text=html, content_type="text/html", status=status,
                        headers={"Cache-Control": "no-store"})


@web.middleware
async def gate(req: web.Request, handler):  # noqa: ANN001
    if req.host not in ALLOWED_HOSTS:
        return web.Response(status=421, text="unknown host")
    # The login form may arrive with Origin "null" (Safari); it only checks the passphrase, so that is safe there.
    if req.method not in ("GET", "HEAD") and not _same_origin(req) and not (
            req.path == "/enter" and req.headers.get("Origin") == "null"):
        return web.json_response({"error": "origin"}, status=403)
    if req.path in ("/healthz", "/enter") or req.path in PUBLIC_FILES or _allowed(req):
        resp = await handler(req)
    elif req.path.startswith("/api/"):
        resp = web.json_response({"error": "gate"}, status=403)
    else:
        resp = _page("gate.html", "合言葉を入力してください" if PASS else "このパソコンか Tailscale の端末からだけ開けます")
    resp.headers["X-Robots-Tag"] = "noindex"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


async def enter(req: web.Request) -> web.Response:
    given = str((await req.post()).get("pass", "")).strip()
    now = time.time()
    fails[:] = [t for t in fails if now - t < 600]
    if len(fails) >= 10:
        return _page("gate.html", "しばらくしてから、もう一度お試しください", 429)
    if not PASS or not hmac.compare_digest(given.encode(), PASS.encode()):
        fails.append(now)
        await asyncio.sleep(1)
        return _page("gate.html", "合言葉が違います", 403)
    resp = web.Response(status=303, headers={"Location": "/"})
    resp.set_cookie("gate", TOKEN, httponly=True, samesite="Strict", max_age=86400 * 14)
    return resp


async def index(req: web.Request) -> web.Response:
    return _page("index.html")


# Files a phone fetches to install the Home Screen app; they hold nothing private.
PUBLIC_FILES = {"/favicon.png": ("favicon.png", "image/png"), "/icon-180.png": ("icon-180.png", "image/png"),
                "/icon-512.png": ("icon-512.png", "image/png"),
                "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
                "/sw.js": ("sw.js", "text/javascript")}


async def research_asset(req: web.Request) -> web.Response:
    # Routes are literal and gated, never a file path supplied by a model.
    return web.FileResponse(STATIC / req.path[1:], headers={"Cache-Control": "no-cache"})


async def public_file(req: web.Request) -> web.Response:
    name, kind = PUBLIC_FILES[req.path]
    cache = "no-cache" if name in ("sw.js", "manifest.webmanifest") else "max-age=3600"
    return web.Response(body=(STATIC / name).read_bytes(), content_type=kind, headers={"Cache-Control": cache})


async def api_push_key(req: web.Request) -> web.Response:
    import push
    return web.json_response({"key": push.public_key(), "devices": push.count()})


async def api_push_subscribe(req: web.Request) -> web.Response:
    import push
    if not push.subscribe(await req.json()):
        return _error("bad subscription", 400)
    return web.json_response({"ok": True, "devices": push.count()})


async def api_push_test(req: web.Request) -> web.Response:
    import push
    n = await asyncio.get_running_loop().run_in_executor(
        None, push.send, *(("Test notification", "This device can receive notifications") if i18n.lang() == "en"
                           else ("通知のテスト", "この端末で通知を受け取れます")), "/#chat")
    return web.json_response({"sent": n})


async def healthz(req: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def api_chart(req: web.Request) -> web.Response:
    """Daily closes for a chart in the chat: ?s=ORCL,XLU&from=YYYY-MM-DD&to=YYYY-MM-DD"""
    syms = [x.strip().upper() for x in req.query.get("s", "").split(",") if x.strip()][:4]
    span = history.resolve(start=req.query.get("from", ""), end=req.query.get("to", ""))
    if not syms or not all(history._ok_symbol(x) for x in syms) or not span:
        return _error("bad chart request", 400)
    d = await history.chart(syms, *span)
    return web.json_response(i18n.chart(d) if i18n.lang() == "en" else d, headers={"Cache-Control": "max-age=3600"})


def app_chat_messages(app: web.Application) -> list[dict]:
    chat_ = app.get("chat")
    return chat_.state["messages"] if chat_ else []


def _blocked_document(text: str) -> bool:
    """Check both source and visible text for the Markdown supported by the reader and PDF."""
    if chat.Chat._blocked(text):
        return True
    visible = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:#{1,3}|[-*])\s+", "", line)
        cells = line.strip().strip("|").split("|") if line.lstrip().startswith("|") else [line]
        for cell in cells:
            label = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", cell)
            visible.append(label.replace("**", "").replace("`", "").strip())
    return chat.Chat._blocked("\n".join(visible))


async def api_library(req: web.Request) -> web.Response:
    """Everything the chat made: reports, skill run reports, explainers and charts."""
    import library
    items = library.items(app_chat_messages(req.app))
    for i in items:
        if _blocked_document(i["title"]):
            i["title"] = "（表示しませんでした）" if i18n.lang() != "en" else "(not shown)"
    return web.json_response({"items": items})


async def api_library_doc(req: web.Request) -> web.Response:
    """One report or skill run report: JSON to read, or ?fmt=md / ?fmt=pdf to download."""
    import library
    kind, key = req.match_info["kind"], req.match_info["key"]
    if kind == "report":
        try:
            doc = library.report(int(key))
        except ValueError:
            doc = None
    elif kind == "run":
        doc = library.run_doc(key)
    else:
        doc = None
    if not doc:
        return _error("not found", 404)
    fmt = req.query.get("fmt", "")
    if _blocked_document(doc["title"]) or _blocked_document(doc["body"]):
        return _error("blocked", 422) if fmt else web.json_response({"blocked": True})
    stem = re.sub(r"[^\w.-]+", "_", doc["title"]).strip("_")[:60] or "report"
    if fmt == "md":
        return web.Response(body=doc["body"].encode("utf-8"), content_type="text/markdown", charset="utf-8",
                            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem)}.md"})
    if fmt == "pdf":
        body = await asyncio.to_thread(library.pdf, doc["title"], doc["body"], doc["created"])
        return web.Response(body=body, content_type="application/pdf",
                            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem)}.pdf"})
    return web.json_response(doc)


async def api_explainer(req: web.Request) -> web.Response:
    """One stored explainer spec. Checked again for buy/sell wording before it is shown."""
    try:
        spec = explainers.load(int(req.match_info["eid"]))
    except ValueError:
        spec = None
    if not spec:
        return _error("not found", 404)
    if chat.Chat._blocked(explainers.texts(spec)):
        return web.json_response({"blocked": True})
    return web.json_response(spec, headers={"Cache-Control": "max-age=86400"})


def make_app() -> web.Application:
    app = web.Application(middlewares=[gate], client_max_size=15 * 1024 * 1024)  # attachments: 10 MB as base64
    app.add_routes([
        web.get("/", index), web.get("/healthz", healthz), web.post("/enter", enter),
        *[web.get(path, public_file) for path in PUBLIC_FILES],
        *[web.get("/" + name, research_asset) for name in ("research.js", "research.css", "rally.js", "rally.css")],
        web.get("/api/draft/{did}", api_draft), web.post("/api/draft/{did}", api_draft),
        web.get("/api/library", api_library), web.get("/api/library/{kind}/{key}", api_library_doc),
        web.get("/api/journal", api_journal), web.post("/api/journal", api_journal),
        web.get("/api/reviews", api_reviews), web.post("/api/reviews", api_reviews),
        web.post("/api/attach", api_attach), web.get("/api/attach/{aid}", api_attach),
        web.get("/api/settings", api_settings), web.post("/api/settings", api_settings),
        web.get("/api/push/key", api_push_key), web.post("/api/push/subscribe", api_push_subscribe),
        web.post("/api/push/test", api_push_test),
        web.get("/api/today", api_today), web.get("/api/market", api_market), web.get("/api/compass", api_compass), web.get("/api/calendar", api_calendar), web.get("/api/chart", api_chart), web.get("/api/explainer/{eid}", api_explainer), web.get("/api/records", api_records),
        web.post("/api/records", api_record_save), web.get("/api/weekly", api_weekly),
        web.get("/api/followups", api_followups), web.post("/api/followups/{fid}", api_followup_act),
        web.get("/api/portfolio", api_portfolio), web.get("/api/lab", api_lab), web.post("/api/lab", api_lab),
    ])
    app.on_startup.append(_start_skills_update)
    if CHAT_ON:
        chat.routes(app)
    return app


def setup_storage() -> None:
    """Tables every screen reads, created at start whether or not FMP or the chat is configured."""
    import events
    import market
    events.setup()
    market.setup()  # Today reads these tables even when the chat (and its collector) is off


async def _main() -> None:
    logging.basicConfig(level=logging.INFO)
    import redact
    redact.install()
    setup_storage()
    await ensure_demo()
    runner = web.AppRunner(make_app())
    await runner.setup()
    port = int(os.environ.get("PORT", "8766"))
    hosts = [h.strip() for h in os.environ.get("HOSTS", "127.0.0.1").split(",") if h.strip()]
    for host in hosts:
        await web.TCPSite(runner, host, port).start()
        print(f"http://{host}:{port}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_main())
