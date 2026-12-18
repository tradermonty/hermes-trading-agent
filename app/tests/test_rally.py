"""Local chat, queue and recovery tests. No live data, model, broker or external HTTP."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat  # noqa: E402
import market  # noqa: E402
import rally  # noqa: E402
import rally_engine  # noqa: E402
import rally_source  # noqa: E402
import server  # noqa: E402

PLAN = dict(request_id="a" * 32, source="CSV", start="2025-04-10", end="2025-04-17", cost_bps=5, borrow_pct=3)
DATES = ["2025-04-10", "2025-04-11", "2025-04-14", "2025-04-15", "2025-04-16", "2025-04-17"]


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "STORE", tmp_path / "chat.json")
    monkeypatch.setattr(market, "RUN", tmp_path)
    monkeypatch.setattr(market, "DB", tmp_path / "market.db")
    monkeypatch.setattr(rally_source, "available", lambda: dict(
        ready=True, csv=True, fmp=False, earliest=DATES[0], latest=DATES[-1]))


async def prepared(work, start, end, source):
    (work / "prices.csv").write_text("symbol,date,open,close\n" + "".join(f"XYZ,{d},100,99\n" for d in DATES))
    (work / "signals.csv").write_text("symbol,rule,heat,signal,release\nXYZ,day,True,2025-04-10,2025-04-10\n")
    return rally_engine.load_data(work, DATES, start, end), dict(valid=1, requested=1, last_session=end)


async def wait_for_result(client, bid=1):
    async with asyncio.timeout(5):
        while True:
            detail = await (await client.get(f"/api/rally/{bid}")).json()
            if detail["state"] not in rally.ACTIVE:
                return detail
            await asyncio.sleep(.01)


def test_intent():
    for q in ("Failed rally screenerでバックテストしてみて", "Failed-Rallyをバックテストして結果を比較して",
              "Backtest Failed Rally and show results", "反発失敗の１０パターンを検証"):
        assert rally.wants_plan(q)
    for q in ("Run failed-rally-screener", "Failed Rally のバックテスト結果を解説して", "Backtest VCP",
              "Failed Rally のバックテスト結果を比較して", "Failed Rally のバックテストの仕組みを教えて",
              "Failed Rally でバックテストしないで", "Explain Failed Rally backtest results"):
        assert not rally.wants_plan(q)


def test_chat_confirmation_replay_and_followup(local, monkeypatch):
    calls, turns = [], []

    async def fake_prepare(*args):
        calls.append(args)
        return await prepared(*args)

    async def idle(*args):
        await asyncio.Future()

    async def answer(self, http, text):
        turns.append(text)
        return "Research only."

    monkeypatch.setattr(rally_source, "prepare", fake_prepare)
    monkeypatch.setattr(market, "keep_fresh", idle)
    monkeypatch.setattr(chat.Chat, "_ask", answer)

    async def scenario():
        app = web.Application()
        chat.routes(app)
        async with TestClient(TestServer(app)) as client:
            prompt = "Failed rally screenerでバックテストしてみて"
            resp = await client.post("/api/chat", json={"text": prompt})
            assert (await resp.json())["rally_plan"]
            assert (await (await client.get("/api/chat")).json())["messages"][-1]["rally_id"] == 0
            assert not turns and not calls
            post = await client.post("/api/rally", json=PLAN)
            assert post.status == 202 and (await post.json())["id"] == 1
            assert await (await client.post("/api/rally", json=PLAN)).json() == {"id": 1}
            assert (await client.post("/api/rally", json=dict(PLAN, cost_bps=10))).status == 409
            result = await wait_for_result(client)
            assert result["state"] == "done" and len(calls) == 1
            assert [v["id"] for v in result["variants"]] == [f"FR-{i:02}" for i in range(1, 11)]
            assert result["variants"][0]["trades"][0]["entry"] == DATES[1]
            history = await (await client.get("/api/rally")).json()
            assert history["batches"][0]["completed"] == 10 and "variants" not in history["batches"][0]
            messages = (await (await client.get("/api/chat")).json())["messages"]
            assert sum(m.get("rally_id") == 1 for m in messages) == 2  # one receipt, one completion
            ref = dict(id=1, variants=["FR-03", "FR-08"])
            for bad in (dict(ref, id=2), dict(ref, nav=999), dict(ref, variants=["FR-11"])):
                assert (await client.post("/api/chat", json=dict(text="DD?", rally=bad))).status == 400
            await client.post("/api/chat", json=dict(text="Explain drawdown", rally=ref))
            async with asyncio.timeout(2):
                while not turns:
                    await asyncio.sleep(.01)
            assert "FR-03" in turns[0] and "FR-08" in turns[0] and "FR-02" not in turns[0]
            assert "max_dd" in turns[0] and "nav\": [" not in turns[0]
        assert rally._read(1) == result

    asyncio.run(scenario())


def test_large_detail_compression_preserves_results(local, monkeypatch):
    data = dict(id=2, state="done", variants=[dict(nav=[100000.25] * 1500)] * 10)
    monkeypatch.setattr(rally, "_read", lambda bid: data)

    async def scenario():
        app = web.Application()
        rally.routes(app, chat.Chat())
        async with TestClient(TestServer(app)) as client:
            plain = await client.get("/api/rally/2", headers={"Accept-Encoding": "identity"})
            assert "Content-Encoding" not in plain.headers
            assert await plain.json() == data
            zipped = await client.get("/api/rally/2", headers={"Accept-Encoding": "gzip"})
            assert zipped.headers["Content-Encoding"] == "gzip"
            assert zipped.headers["Vary"] == "Accept-Encoding"
            assert zipped.headers["Cache-Control"] == "no-store"
            assert zipped.content_length < plain.content_length
            assert await zipped.json() == data

    asyncio.run(scenario())


def test_partial_batch_and_recovery(local, monkeypatch):
    original = rally_engine.simulate

    def fail_one(data, rule, hold, *args):
        if (rule, hold) == ("day", 10):
            raise ValueError("do-not-leak-this-text")
        return original(data, rule, hold, *args)

    monkeypatch.setattr(rally_source, "prepare", prepared)
    monkeypatch.setattr(rally_engine, "simulate", fail_one)

    async def scenario():
        app = web.Application()
        rally.routes(app, chat.Chat())
        async with TestClient(TestServer(app)) as client:
            for bad in (dict(PLAN, cost_bps=True), dict(PLAN, start=PLAN["end"]), dict(PLAN, source="FMP"),
                        dict(PLAN, script="unexpected"), dict(PLAN, borrow_pct=-1)):
                assert (await client.post("/api/rally", json=bad)).status == 400
            await client.post("/api/rally", json=PLAN)
            result = await wait_for_result(client)
            assert result["state"] == "partial" and result["completed"] == 9 and result["failed"] == 1
            assert "do-not-leak" not in json.dumps(result)
            assert "simulation_failed" == result["variants"][2]["error"]
            with pytest.raises(web.HTTPBadRequest):
                rally.context({"id": 1, "variants": ["FR-03"]})
        with market.db() as db:
            db.execute("UPDATE rally_batches SET state='running' WHERE id=1")
        rally.Batches(chat.Chat()).setup()
        recovered = rally._read(1)
        assert recovered["state"] == "partial" and recovered["error"] == "interrupted"
        assert recovered["variants"] == result["variants"]

    asyncio.run(scenario())


def test_cancel_and_source_failure_do_not_block_queue(local, monkeypatch):
    async def scenario():
        busy = asyncio.Event()

        async def fetch(work, *args):
            if work.name == "1":
                busy.set()
                await asyncio.Future()
            raise rally_source.SourceError("screen_failed")

        monkeypatch.setattr(rally_source, "prepare", fetch)
        app = web.Application()
        rally.routes(app, chat.Chat())
        async with TestClient(TestServer(app)) as client:
            for c in "abc":
                assert (await client.post("/api/rally", json=dict(PLAN, request_id=c * 32))).status == 202
            await asyncio.wait_for(busy.wait(), 2)
            assert (await client.post("/api/rally", json=dict(PLAN, request_id="d"*32))).status == 429
            for bid in (2, 1):
                assert (await client.post(f"/api/rally/{bid}/cancel")).status == 200
                assert (await wait_for_result(client, bid))["state"] == "cancelled"
            assert (await wait_for_result(client, 3))["error"] == "screen_failed"

    asyncio.run(scenario())


def test_no_replay_routes_with_chat_disabled(monkeypatch):
    monkeypatch.setattr(server, "CHAT_ON", False)
    assert not any(r.canonical.startswith("/api/rally") for r in server.make_app().router.resources())
