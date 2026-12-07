"""HERMES-05a: run / capture / ticket / broker ID store."""
from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest
from store_fakes import (
    ACCOUNT_ID,
    DIVIDEND,
    ORDER_A,
    ORDER_B,
    OTHER_ACCOUNT_ID,
    fill,
    make_capture,
    order,
    ticket,
)

from hermes_trading_runtime import ingest as ingest_mod
from hermes_trading_runtime import store as store_mod
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.store import ConflictError, Store, StoreError

REPO_ROOT = Path(__file__).resolve().parents[2]
SCOPE = f"alpaca/paper/{ACCOUNT_ID}"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def caps(tmp_path: Path) -> Path:
    path = tmp_path / "captures"
    path.mkdir()
    return path


VOLATILE = {"registered_at", "recorded_at", "updated_at", "created_at", "stored_path"}


def contents(store: Store) -> dict:
    """Every row of every table, without wall-clock columns, for comparing two stores."""
    out = {}
    for (table,) in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
        rows = [
            tuple(sorted((k, row[k]) for k in row.keys() if k not in VOLATILE))
            for row in store.conn.execute(f"SELECT * FROM {table}")  # noqa: S608
        ]
        out[table] = sorted(rows)
    return out


def counts(store: Store) -> dict:
    tables = ("captures", "originals", "order_observations", "orders", "fills", "tickets", "links", "events", "conflicts")
    return {t: store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}  # noqa: S608


def first_capture(caps: Path) -> Path:
    return make_capture(caps, "cap-1", orders=[order()], activities=[fill("f1"), DIVIDEND])


# -- store file, schema and migration ---------------------------------------


def test_store_is_private_and_versioned(state):
    with Store(state) as s:
        assert s.schema_version() == store_mod.STORE_SCHEMA_VERSION
    path = state / "runs" / "store.sqlite3"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "runs").stat().st_mode) == 0o700


def test_reopening_is_idempotent_and_keeps_data(state):
    with Store(state) as s:
        s.add_ticket(ticket())
    with Store(state) as s:
        assert s.schema_version() == store_mod.STORE_SCHEMA_VERSION
        assert counts(s)["tickets"] == 1


def test_newer_store_schema_is_refused_not_downgraded(state):
    with Store(state):
        pass
    conn = sqlite3.connect(state / "runs" / "store.sqlite3")
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(StoreError, match="newer than this runtime"):
        Store(state)
    conn = sqlite3.connect(state / "runs" / "store.sqlite3")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
    conn.close()


def test_migrations_are_listed_for_every_version():
    assert sorted(store_mod.MIGRATIONS) == list(range(1, store_mod.STORE_SCHEMA_VERSION + 1))


@pytest.mark.parametrize("table", store_mod.IMMUTABLE_TABLES)
def test_originals_and_observations_cannot_be_changed(state, caps, table):
    with Store(state) as s:
        ingest_capture(s, first_capture(caps))
        s.add_ticket(ticket())
        s.record_event("evt-1", "delivery", {"to": "local"})
        if table == "conflicts":
            with s.tx() as db:
                s.record_conflict(db, "fill", "x", "a", "b", "cap-1")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            s.conn.execute(f"UPDATE {table} SET rowid = rowid")  # noqa: S608
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            s.conn.execute(f"DELETE FROM {table}")  # noqa: S608


# -- capture ingestion: idempotency -----------------------------------------


def test_same_capture_twice_adds_nothing(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        first = ingest_capture(s, cap)
        before = counts(s)
        again = ingest_capture(s, cap)
        assert counts(s) == before
    assert first.outcome == "ingested" and first.fills_new == 1 and first.orders_observed == 1
    assert again.outcome == "already_ingested" and again.fills_new == 0


def test_same_fill_in_two_captures_is_one_fill(state, caps):
    a = first_capture(caps)
    b = make_capture(caps, "cap-2", orders=[order()], activities=[fill("f1")], received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        second = ingest_capture(s, b)
        assert second.fills_new == 0 and second.fills_known == 1
        assert counts(s)["fills"] == 1
        assert counts(s)["orders"] == 1
        assert counts(s)["order_observations"] == 2  # one observation per capture


def test_cumulative_filled_qty_is_never_counted_as_a_new_fill(state, caps):
    # cap-2: the order now reports filled_qty 10 (cumulative) and the second fill of 6.
    a = first_capture(caps)
    b = make_capture(caps, "cap-2", orders=[order(filled="10", status="filled")],
                     activities=[fill("f1"), fill("f2", qty="6", cum="10", leaves="0", kind="fill",
                                                  when="2026-12-01T15:05:00Z")],
                     received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        report = ingest_capture(s, b)
        qty = [r[0] for r in s.conn.execute("SELECT qty FROM fills ORDER BY fill_id")]
        assert qty == ["4", "6"]
        assert report.fill_gaps == []


def test_fill_missing_from_activities_is_a_gap_not_a_made_up_fill(state, caps):
    a = first_capture(caps)
    b = make_capture(caps, "cap-2", orders=[order(filled="10", status="filled")], activities=[],
                     received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        report = ingest_capture(s, b)
        assert counts(s)["fills"] == 1
    assert report.fill_gaps == [{
        "order": f"{SCOPE}/{ORDER_A}", "symbol": "FICTA", "status": "filled", "order_filled_qty": "10",
        "known_fills_qty": "4", "fills": 1, "last_capture_id": "cap-2",
    }]


def test_older_capture_does_not_roll_order_state_back(state, caps):
    new = make_capture(caps, "cap-new", orders=[order(filled="10", status="filled")], activities=[],
                       received_at="2026-12-06T18:00:00Z")
    old = make_capture(caps, "cap-old", orders=[order()], activities=[], received_at="2026-12-06T16:00:00Z")
    with Store(state) as s:
        ingest_capture(s, new)
        ingest_capture(s, old)
        row = s.conn.execute("SELECT status, filled_qty, last_capture_id FROM orders").fetchone()
        assert tuple(row) == ("filled", "10", "cap-new")


def test_same_fill_id_with_different_content_keeps_the_first_and_logs_a_conflict(state, caps):
    a = first_capture(caps)
    b = make_capture(caps, "cap-2", activities=[fill("f1", price="99")], received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        report = ingest_capture(s, b)
        assert report.fill_conflicts == 1
        assert s.conn.execute("SELECT price FROM fills").fetchone()[0] == "12.5"
        assert counts(s)["conflicts"] == 1
        ingest_capture(s, b)
        assert counts(s)["conflicts"] == 1


def test_fill_quantities_are_exact_decimal_text(state, caps):
    cap = make_capture(caps, "cap-1", activities=[fill("f1", qty="0.125", cum="0.125", price="200.10")])
    with Store(state) as s:
        ingest_capture(s, cap)
        assert tuple(s.conn.execute("SELECT qty, price FROM fills").fetchone()) == ("0.125", "200.1")


def test_malformed_fill_rows_are_skipped_and_reported(state, caps):
    bad = fill("f-bad")
    del bad["price"]
    text_qty = fill("f-text")
    text_qty["qty"] = "abc"
    number_qty = fill("f-number")
    number_qty["qty"] = 0.1  # a JSON number is read exactly, not through a binary float
    cap = make_capture(caps, "cap-1", activities=[bad, text_qty, number_qty, fill("f-ok")])
    with Store(state) as s:
        report = ingest_capture(s, cap)
        assert [r["id"] for r in report.skipped_fill_rows] == ["f-bad", "f-text"]
        assert counts(s)["fills"] == 2
        assert s.conn.execute("SELECT qty FROM fills WHERE fill_id = 'f-number'").fetchone()[0] == "0.1"


def test_bracket_legs_are_kept_with_their_parent(state, caps):
    child = order(ORDER_B, filled="0", status="held", qty="10", client="leg")
    cap = make_capture(caps, "cap-1", orders=[order(legs=[child])], activities=[])
    with Store(state) as s:
        ingest_capture(s, cap)
        row = s.conn.execute("SELECT parent_order_id FROM orders WHERE order_id = ?", (ORDER_B,)).fetchone()
        assert row[0] == ORDER_A


def test_open_orders_page_and_window_page_are_one_observation(state, caps):
    cap = make_capture(caps, "cap-1", orders=[order()], open_orders=[order()], activities=[])
    with Store(state) as s:
        ingest_capture(s, cap)
        assert counts(s)["order_observations"] == 1


# -- refusing what cannot be attributed or verified --------------------------


def test_tampered_page_is_refused_and_nothing_is_written(state, caps):
    cap = first_capture(caps)
    (cap / "activities-001.json").write_text(json.dumps([fill("f1", qty="400")]))
    with Store(state) as s:
        with pytest.raises(StoreError, match="SHA-256"):
            ingest_capture(s, cap)
        assert counts(s)["captures"] == 0 and counts(s)["fills"] == 0


def test_account_mismatch_capture_is_kept_but_yields_no_orders_or_fills(state, caps):
    cap = make_capture(caps, "cap-1", orders=[order()], activities=[fill("f1")], status="account_mismatch")
    with Store(state) as s:
        report = ingest_capture(s, cap)
        assert not report.attributable
        assert counts(s)["captures"] == 1 and counts(s)["originals"] == 4
        assert counts(s)["orders"] == 0 and counts(s)["fills"] == 0


def test_fills_are_scoped_by_account(state, caps):
    a = make_capture(caps, "cap-1", activities=[fill("f1")])
    b = make_capture(caps, "cap-2", activities=[fill("f1")], account_id=OTHER_ACCOUNT_ID)
    with Store(state) as s:
        ingest_capture(s, a)
        ingest_capture(s, b)
        assert counts(s)["fills"] == 2
        with pytest.raises(StoreError, match="more than one account"):
            s.resolve("fill", "f1")
        assert s.resolve("fill", f"{SCOPE}/f1") == f"{SCOPE}/f1"


def test_reingesting_a_changed_manifest_is_a_conflict(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        ingest_capture(s, cap)
        manifest = json.loads((cap / "manifest.json").read_text())
        manifest["status"] = "partial"
        (cap / "manifest.json").write_text(json.dumps(manifest))
        with pytest.raises(ConflictError, match="different manifest"):
            ingest_capture(s, cap)


def test_capture_id_must_match_directory(state, caps):
    cap = first_capture(caps)
    renamed = cap.rename(caps / "other")
    with Store(state) as s, pytest.raises(StoreError, match="does not match the directory"):
        ingest_capture(s, renamed)


# -- restart and partial failure ---------------------------------------------


@pytest.mark.parametrize("fail_in", ["_ingest_orders", "_ingest_fills"])
def test_stop_inside_a_stage_resumes_to_the_same_result(state, caps, tmp_path, monkeypatch, fail_in):
    cap = first_capture(caps)
    clean_state = tmp_path / "clean"
    with Store(clean_state) as s:
        ingest_capture(s, cap)
        expected = contents(s)

    real = getattr(ingest_mod, fail_in)

    def boom(*args, **kwargs):
        real(*args, **kwargs)  # do the work, then die before the stage commits
        raise KeyboardInterrupt("simulated stop")

    monkeypatch.setattr(ingest_mod, fail_in, boom)
    with Store(state) as s, pytest.raises(KeyboardInterrupt):
        ingest_capture(s, cap)
    monkeypatch.setattr(ingest_mod, fail_in, real)

    with Store(state) as s:  # a restarted process
        stage = s.conn.execute("SELECT stage FROM ingestions").fetchone()[0]
        assert stage == ("registered" if fail_in == "_ingest_orders" else "orders")
        report = ingest_capture(s, cap)
        assert report.outcome == "resumed"
        assert contents(s) == expected
        assert ingest_capture(s, cap).outcome == "already_ingested"
        assert contents(s) == expected


def test_stop_after_copying_originals_before_registering_resumes(state, caps, monkeypatch):
    cap = first_capture(caps)
    real_tx = Store.tx
    calls = {"n": 0}

    def failing_tx(self):
        calls["n"] += 1
        if calls["n"] == 1:  # the registration transaction (the store is already open)
            raise KeyboardInterrupt("simulated stop")
        return real_tx(self)

    with Store(state) as s:
        monkeypatch.setattr(Store, "tx", failing_tx)
        with pytest.raises(KeyboardInterrupt):
            ingest_capture(s, cap)
        monkeypatch.setattr(Store, "tx", real_tx)
        assert counts(s)["captures"] == 0
        assert any((state / "runs" / "originals" / "alpaca_capture" / "cap-1").iterdir())
        report = ingest_capture(s, cap)
        assert report.outcome == "ingested" and report.fills_new == 1


def test_stored_original_is_never_overwritten_with_different_bytes(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        s.keep_original("alpaca_capture", "cap-1", "activities-001.json", b"[]")
        with pytest.raises(ConflictError, match="different content"):
            ingest_capture(s, cap)


# -- tracing from the originals ----------------------------------------------


def test_trace_from_capture_reaches_orders_fills_and_verified_originals(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        run_id = s.start_run("alpaca-capture", run_id="run-test-1")
        ingest_capture(s, cap, run_id=run_id)
        trace = s.trace("capture", "cap-1")
        assert trace["capture"]["run_id"] == run_id
        assert trace["ingestion"]["stage"] == "done"
        assert {o["check"] for o in trace["originals"]} == {"ok"}
        assert [o["name"] for o in trace["originals"]] == [
            "account-001.json", "activities-001.json", "manifest.json", "orders-001.json"]
        assert [f["fill_id"] for f in trace["fills_first_seen"]] == ["f1"]
        assert trace["fills_first_seen"][0]["original_name"] == "activities-001.json"
        assert trace["orders_observed"][0]["original_name"] == "orders-001.json"
        assert s.trace("run", run_id)["captures"] == ["cap-1"]

        stored = state / trace["originals"][1]["path"]
        stored.chmod(0o600)
        stored.write_text("[]")
        assert s.trace("capture", "cap-1")["originals"][1]["check"] == "modified"


def test_trace_order_lists_observations_and_fills(state, caps):
    with Store(state) as s:
        ingest_capture(s, first_capture(caps))
        ingest_capture(s, make_capture(caps, "cap-2", orders=[order(filled="10", status="filled")],
                                       activities=[fill("f2", qty="6", cum="10", leaves="0")],
                                       received_at="2026-12-06T17:00:00Z"))
        trace = s.trace("order", ORDER_A)
        assert [o["capture_id"] for o in trace["observations"]] == ["cap-1", "cap-2"]
        assert [f["fill_id"] for f in trace["fills"]] == ["f1", "f2"]


def test_capture_from_unknown_run_is_refused(state, caps):
    with Store(state) as s, pytest.raises(StoreError, match="no run"):
        ingest_capture(s, first_capture(caps), run_id="run-missing")


# -- tickets -------------------------------------------------------------------


def test_same_ticket_twice_is_one_version(state):
    with Store(state) as s:
        a = s.add_ticket(ticket())
        b = s.add_ticket(ticket())
        assert a["created"] and not b["created"] and a["version"] == b["version"] == 1
        assert counts(s)["tickets"] == 1 and counts(s)["originals"] == 1


def test_status_change_is_a_new_version_and_the_old_one_is_kept(state):
    with Store(state) as s:
        s.add_ticket(ticket("REVIEW_READY"))
        approved = s.add_ticket(ticket("APPROVED"))
        assert approved["version"] == 2
        versions = s.trace("ticket", "TKT-20261206-abc123")["versions"]
        assert [v["research_status"] for v in versions] == ["REVIEW_READY", "APPROVED"]


def test_approved_ticket_stays_a_research_state(state):
    with Store(state) as s:
        s.add_ticket(ticket("APPROVED"))
        assert counts(s)["orders"] == 0 and counts(s)["links"] == 0
        trace = s.trace("ticket", "TKT-20261206-abc123")
        assert "APPROVED does not mean an order exists" in trace["note"]
        assert s.unassigned()["tickets_without_broker_link"][0]["research_status"] == "APPROVED"
    tables = {r[0] for r in sqlite3.connect(state / "runs" / "store.sqlite3").execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not any("execut" in t or "submit" in t for t in tables)


@pytest.mark.parametrize("mutate, message", [
    (lambda t: t.replace("TKT-20261206-abc123", "TKT-1"), "does not match"),
    (lambda t: t.replace("status: REVIEW_READY", "status: SENT"), "is not one of"),
    (lambda t: t.replace("approved: false", "approved: true"), "exactly when status is APPROVED"),
    (lambda t: t.split("candidate:")[0], "missing"),
])
def test_invalid_tickets_are_refused(state, mutate, message):
    with Store(state) as s:
        with pytest.raises(StoreError, match=message):
            s.add_ticket(mutate(ticket().decode()).encode())
        assert counts(s)["tickets"] == 0


def test_runtime_ticket_checks_match_the_profile_schema():
    schema = json.loads((REPO_ROOT / "schemas" / "trade-ticket.schema.json").read_text())
    assert schema["properties"]["ticket_id"]["pattern"] == store_mod.TICKET_ID_PATTERN
    assert tuple(schema["properties"]["status"]["enum"]) == store_mod.TICKET_STATUSES
    assert tuple(schema["required"]) == store_mod.TICKET_REQUIRED


def test_ticket_schema_is_unchanged_by_the_store():
    # The store keeps run/capture/broker IDs in its own tables, not in tickets.
    schema = json.loads((REPO_ROOT / "schemas" / "trade-ticket.schema.json").read_text())
    assert "run_id" not in schema["properties"] and "broker" not in json.dumps(schema["properties"])


# -- links and unassigned IDs ------------------------------------------------


def test_links_are_operator_made_and_deduplicated(state, caps):
    with Store(state) as s:
        ingest_capture(s, first_capture(caps))
        s.add_ticket(ticket("APPROVED"))
        a = s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="operator")
        b = s.link(("order", ORDER_A), ("ticket", "TKT-20261206-abc123"), created_by="operator")
        assert a["created"] and not b["created"] and a["link_id"] == b["link_id"]
        assert counts(s)["links"] == 1


def test_manual_trade_stays_unassigned_until_linked(state, caps):
    with Store(state) as s:
        ingest_capture(s, first_capture(caps))
        s.add_ticket(ticket("APPROVED"))  # same symbol, but nothing is guessed
        left = s.unassigned()
        assert [o["order"] for o in left["orders"]] == [f"{SCOPE}/{ORDER_A}"]
        assert [f["fill"] for f in left["fills"]] == [f"{SCOPE}/f1"]

        link = s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="operator")
        left = s.unassigned()
        assert left["orders"] == [] and left["fills"] == [] and left["tickets_without_broker_link"] == []

        s.retract_link(link["link_id"], retracted_by="operator", note="wrong ticket")
        assert len(s.unassigned()["fills"]) == 1
        history = s.links_of("ticket", "TKT-20261206-abc123", include_retracted=True)
        assert [h["state"] for h in history] == ["retracted"]


def test_retracted_link_can_be_made_again_and_history_is_kept(state):
    with Store(state) as s:
        s.add_ticket(ticket())
        first = s.link(("ticket", "TKT-20261206-abc123"), ("thesis", "th_fic_001"), created_by="operator")
        s.retract_link(first["link_id"], retracted_by="operator")
        again = s.link(("ticket", "TKT-20261206-abc123"), ("thesis", "th_fic_001"), created_by="operator")
        assert again["created"] and again["link_id"] != first["link_id"]
        with pytest.raises(sqlite3.IntegrityError, match="active to retracted"):
            s.conn.execute("UPDATE links SET state = 'active' WHERE link_id = ?", (first["link_id"],))


def test_link_needs_existing_ids_and_a_person(state):
    with Store(state) as s:
        s.add_ticket(ticket())
        with pytest.raises(StoreError, match="no order"):
            s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="operator")
        with pytest.raises(StoreError, match="created_by"):
            s.link(("ticket", "TKT-20261206-abc123"), ("strategy", "vcp"), created_by=" ")
        with pytest.raises(StoreError, match="kind must be"):
            s.link(("ticket", "TKT-20261206-abc123"), ("account", "x"), created_by="operator")


def test_bracket_leg_fill_is_assigned_through_the_parent_order(state, caps):
    child = order(ORDER_B, filled="10", status="filled", client="leg")
    cap = make_capture(caps, "cap-1", orders=[order(legs=[child])],
                       activities=[fill("f9", order_id=ORDER_B, qty="10", cum="10", leaves="0")])
    with Store(state) as s:
        ingest_capture(s, cap)
        s.add_ticket(ticket("APPROVED"))
        s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="operator")
        left = s.unassigned()
        assert left["fills"] == [] and left["orders"] == []


# -- runs and events -----------------------------------------------------------


def test_run_status_moves_once(state):
    with Store(state) as s:
        run_id = s.start_run("pre-market-routine")
        assert s.start_run("pre-market-routine", run_id=run_id) == run_id
        s.finish_run(run_id, "succeeded")
        assert s.finish_run(run_id, "succeeded")["status"] == "succeeded"
        with pytest.raises(ConflictError):
            s.finish_run(run_id, "failed")
        with pytest.raises(ConflictError):
            s.start_run("other-kind", run_id=run_id)


def test_same_event_twice_is_kept_once_and_a_changed_one_conflicts(state):
    with Store(state) as s:
        run_id = s.start_run("after-close-review", run_id="run-evt")
        assert s.record_event("delivery:run-evt:local", "delivery", {"target": "local"}, run_id=run_id)["created"]
        assert not s.record_event("delivery:run-evt:local", "delivery", {"target": "local"}, run_id=run_id)["created"]
        with pytest.raises(ConflictError):
            s.record_event("delivery:run-evt:local", "delivery", {"target": "telegram"}, run_id=run_id)
        assert counts(s)["events"] == 1
        assert [e["event_key"] for e in s.trace("run", run_id)["events"]] == ["delivery:run-evt:local"]


# -- review fixes ----------------------------------------------------------------


def test_leg_seen_later_at_top_level_keeps_its_parent(state, caps):
    child = order(ORDER_B, filled="0", status="held", client="leg")
    a = make_capture(caps, "cap-1", orders=[order(legs=[child])], activities=[])
    b = make_capture(caps, "cap-2", orders=[], open_orders=[dict(child, status="new")], activities=[],
                     received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        ingest_capture(s, b)
        row = s.conn.execute("SELECT parent_order_id, status FROM orders WHERE order_id = ?", (ORDER_B,)).fetchone()
        assert tuple(row) == (ORDER_A, "new")


def test_resume_uses_the_stored_copies_when_the_source_is_gone(state, caps, monkeypatch):
    import shutil

    cap = first_capture(caps)
    real = ingest_mod._ingest_orders

    def boom(*args, **kwargs):
        raise KeyboardInterrupt("simulated stop")

    monkeypatch.setattr(ingest_mod, "_ingest_orders", boom)
    with Store(state) as s, pytest.raises(KeyboardInterrupt):
        ingest_capture(s, cap)
    monkeypatch.setattr(ingest_mod, "_ingest_orders", real)
    shutil.rmtree(cap)
    with Store(state) as s:
        report = ingest_capture(s, cap)
        assert report.outcome == "resumed" and report.fills_new == 1


def test_resume_refuses_a_modified_stored_copy(state, caps, monkeypatch):
    cap = first_capture(caps)
    monkeypatch.setattr(ingest_mod, "_ingest_orders", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with Store(state) as s, pytest.raises(KeyboardInterrupt):
        ingest_capture(s, cap)
    monkeypatch.undo()
    stored = state / "runs" / "originals" / "alpaca_capture" / "cap-1" / "activities-001.json"
    stored.write_text("[]")
    with Store(state) as s, pytest.raises(StoreError, match="was modified"):
        ingest_capture(s, cap)


def test_run_given_after_the_first_ingest_is_linked_not_dropped(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        ingest_capture(s, cap)
        run_id = s.start_run("alpaca-capture", run_id="run-late")
        report = ingest_capture(s, cap, run_id=run_id)
        assert report.outcome == "already_ingested" and report.run_linked
        assert [(link["kind"], link["id"]) for link in s.links_of("run", run_id)] == [("capture", "cap-1")]
        assert not ingest_capture(s, cap, run_id=run_id).run_linked
        other = s.start_run("alpaca-capture", run_id="run-other")
        with pytest.raises(ConflictError, match="already linked to run run-late"):
            ingest_capture(s, cap, run_id=other)


def test_capture_attached_to_a_run_refuses_another_run(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        s.start_run("alpaca-capture", run_id="run-a")
        s.start_run("alpaca-capture", run_id="run-b")
        ingest_capture(s, cap, run_id="run-a")
        with pytest.raises(ConflictError, match="already attached"):
            ingest_capture(s, cap, run_id="run-b")


def test_unknown_run_is_refused_before_anything_is_copied(state, caps):
    with Store(state) as s, pytest.raises(StoreError, match="no run"):
        ingest_capture(s, first_capture(caps), run_id="run-missing")
    assert not (state / "runs" / "originals").exists()


@pytest.mark.parametrize("recheck", [None, {"error": {"kind": "network"}}, {"account_id": OTHER_ACCOUNT_ID}])
def test_capture_without_a_confirming_account_reread_is_not_attributable(state, caps, recheck):
    cap = make_capture(caps, "cap-1", orders=[order()], activities=[fill("f1")], status="partial", recheck=recheck)
    with Store(state) as s:
        report = ingest_capture(s, cap)
        assert not report.attributable
        assert counts(s)["fills"] == 0 and counts(s)["orders"] == 0


def test_fill_gaps_in_the_report_are_only_for_orders_this_capture_saw(state, caps):
    old = make_capture(caps, "cap-1", orders=[order(filled="10", status="filled")], activities=[])
    new = make_capture(caps, "cap-2", orders=[order(ORDER_B, filled="1", status="filled", symbol="FICTB")],
                       activities=[fill("f9", order_id=ORDER_B, qty="1", symbol="FICTB")],
                       received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        assert len(ingest_capture(s, old).fill_gaps) == 1
        assert ingest_capture(s, new).fill_gaps == []
        assert len(ingest_capture(s, old).fill_gaps) == 1  # the same answer when repeated
        assert len(s.fill_gaps()) == 1


def test_changing_order_status_on_a_fill_activity_is_not_a_conflict(state, caps):
    a = make_capture(caps, "cap-1", activities=[dict(fill("f1"), order_status="partially_filled")])
    b = make_capture(caps, "cap-2", activities=[dict(fill("f1"), order_status="filled")],
                     received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        report = ingest_capture(s, b)
        assert report.fill_conflicts == 0 and report.fills_known == 1


def test_order_state_uses_time_order_not_text_order(state, caps):
    # "...:01Z" sorts after "...:01.500000Z" as text, but is earlier in time.
    later = make_capture(caps, "cap-a", orders=[order(filled="10", status="filled")], activities=[],
                         received_at="2026-12-06T16:00:01.500000Z")
    earlier = make_capture(caps, "cap-b", orders=[order()], activities=[], received_at="2026-12-06T16:00:01Z")
    with Store(state) as s:
        ingest_capture(s, later)
        ingest_capture(s, earlier)
        assert s.conn.execute("SELECT last_capture_id FROM orders").fetchone()[0] == "cap-a"


@pytest.mark.parametrize("name", ["", "a\x00b", "../x", ".hidden", "sub/page.json"])
def test_unsafe_file_names_in_the_manifest_are_refused(state, caps, name):
    cap = first_capture(caps)
    manifest = json.loads((cap / "manifest.json").read_text())
    manifest["files"][0]["path"] = name
    (cap / "manifest.json").write_text(json.dumps(manifest))
    with Store(state) as s, pytest.raises(StoreError, match="unexpected file"):
        ingest_capture(s, cap)


def test_ticket_copy_left_by_a_stop_does_not_block_a_reformatted_save(state, monkeypatch):
    real_tx = Store.tx
    with Store(state) as s:
        def failing_tx(self):
            raise KeyboardInterrupt("simulated stop")

        raw = ticket()
        # Simulate a stop after the original was written but before COMMIT.
        monkeypatch.setattr(Store, "tx", failing_tx)
        with pytest.raises(KeyboardInterrupt):
            s.add_ticket(raw)
        monkeypatch.setattr(Store, "tx", real_tx)
        s.keep_original("ticket", "TKT-20261206-abc123", "v001-" + store_mod.sha256_bytes(raw)[:12] + ".ticket", raw)
        result = s.add_ticket(b"# saved again with a comment\n" + raw)
        assert result["created"] and result["version"] == 1


def test_readers_do_not_take_the_write_lock(state):
    with Store(state):
        pass
    holder = sqlite3.connect(state / "runs" / "store.sqlite3", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with Store(state) as s:  # would wait and fail if opening took the write lock
            assert s.unassigned()["orders"] == []
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_parent_from_an_older_capture_ingested_later_is_recorded(state, caps):
    child = order(ORDER_B, filled="0", status="held", client="leg")
    old = make_capture(caps, "cap-old", orders=[order(legs=[child])], activities=[])
    new = make_capture(caps, "cap-new", orders=[], open_orders=[dict(child, status="new")], activities=[],
                       received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, new)
        ingest_capture(s, old)
        row = s.conn.execute("SELECT parent_order_id, status FROM orders WHERE order_id = ?", (ORDER_B,)).fetchone()
        assert tuple(row) == (ORDER_A, "new")
        s.add_ticket(ticket("APPROVED"))
        s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="operator")
        assert s.unassigned()["orders"] == []


def test_a_different_parent_is_a_reported_conflict(state, caps):
    other_parent = "aaaaaaaa-0000-0000-0000-000000000009"
    child = order(ORDER_B, filled="0", status="held", client="leg")
    a = make_capture(caps, "cap-1", orders=[order(legs=[child])], activities=[])
    b = make_capture(caps, "cap-2", orders=[order(other_parent, legs=[child])], activities=[],
                     received_at="2026-12-06T17:00:00Z")
    with Store(state) as s:
        ingest_capture(s, a)
        report = ingest_capture(s, b)
        assert report.order_conflicts == 1
        assert s.conn.execute("SELECT parent_order_id FROM orders WHERE order_id = ?", (ORDER_B,)).fetchone()[0] == ORDER_A


def test_finished_capture_with_a_damaged_stored_copy_is_refused_clearly(state, caps):
    cap = first_capture(caps)
    with Store(state) as s:
        ingest_capture(s, cap)
        stored = state / "runs" / "originals" / "alpaca_capture" / "cap-1" / "orders-001.json"
        stored.write_text("[]")
        with pytest.raises(StoreError, match="damaged in the store"):
            ingest_capture(s, cap)
        assert [o["check"] for o in s.trace("capture", "cap-1")["originals"] if o["name"] == "orders-001.json"] == ["modified"]
