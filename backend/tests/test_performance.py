"""What keeps the application fast as it ages (docs/revue_performance.md) : every test names the action it guards.

The rule behind them all : an optimisation never changes an answer.  The dataset of a perimeter is the same whether
it is built from the frames or taken from the full dataset ; a result kept per article is the result a fresh
calculation gives ; a write only recomputes what it touches."""
from __future__ import annotations

import datetime as dt
import io

import numpy as np
from openpyxl import load_workbook
from sqlalchemy import create_engine, event, text
from test_api import AID, AS_OF, client  # noqa: F401
from test_engine_units import MON, make_dataset, run

from appro import timing
from appro.data.assembler import ArticleIndex, erp_dataset, perimeter_view
from appro.data.sources import LakebaseSource
from appro.data.store import ERP_MODELS, AuditLog, init_store, purge_audit, utcnow
from appro.engine.models import CellFlag
from appro.engine.projection import shortage_running_sum
from appro.engine.supply import blocked_days
from appro.services import mrp_service
from appro.services import otd as otd_service
from appro.services.context import get_context

SUP = "S-000545"


def _statements(c):
    """Count the SQL statements the application runs (its engine is the one of the test context)."""
    n = [0]
    engine = get_context().session_factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", lambda *_a, **_k: n.__setitem__(0, n[0] + 1))
    return n


# ----------------------------------------------------------------------------- 1.3 / 1.4 : the engine
def test_running_shortage_sum_is_the_loop_it_replaces():
    """Action 1.3 : the vectorised running sum gives what the day-by-day loop gave – the same zeros exactly, the
    same sums to the last bits of a float (a sum restarted after a reset is a difference of two cumulated sums)."""
    def loop(stock, shortage):
        out, acc = np.zeros(len(stock)), 0.0
        for i in range(len(stock)):
            if shortage[i] > 1e-9:
                acc += float(shortage[i])
            elif stock[i] > 1e-9:
                acc = 0.0
            out[i] = acc
        return out

    rnd = np.random.default_rng(3)
    for _ in range(200):
        n = int(rnd.integers(1, 400))
        shortage = np.where(rnd.random(n) < 0.3, rnd.random(n) * 50, 0.0)
        stock = np.where(rnd.random(n) < 0.5, rnd.random(n) * 100, 0.0)
        got, want = shortage_running_sum(stock, shortage), loop(stock, shortage)
        assert np.allclose(got, want, rtol=0, atol=1e-9) and np.array_equal(got == 0, want == 0)
        whole = np.round(shortage)             # quantities in whole units : exactly the same
        assert np.array_equal(shortage_running_sum(stock, whole), loop(stock, whole))
    assert shortage_running_sum(np.zeros(0), np.zeros(0)).shape == (0,)


def test_an_expired_refusal_no_longer_costs_a_second_calculation(monkeypatch):
    """Action 1.4 : a refusal dated before today blocks nothing (no proposal is placed in the past) ; it is left out
    of the blocked days, so the engine does not compute the proposals of the article twice – same proposals."""
    flags = [CellFlag("A1", "S1", MON - dt.timedelta(days=30), "proposal_refused", 0.0), CellFlag("A1", "S1", MON + dt.timedelta(days=2), "proposal_refused", 0.0)]
    assert blocked_days(flags, "A1") == {"S1": {MON - dt.timedelta(days=30), MON + dt.timedelta(days=2)}}
    assert blocked_days(flags, "A1", since=MON) == {"S1": {MON + dt.timedelta(days=2)}}
    assert blocked_days(flags[:1], "A1", since=MON) == {}
    import appro.engine.runner as runner
    calls = [0]
    real = runner.generate_proposals

    def counted(*a, **k):
        calls[0] += 1
        return real(*a, **k)
    monkeypatch.setattr(runner, "generate_proposals", counted)
    ds = make_dataset()
    plain = run(ds, horizon_days=40)
    first = calls[0]
    ds.flags = [CellFlag("A1", None, MON - dt.timedelta(days=5), "proposal_refused", 0.0)]
    again = run(ds, horizon_days=40)
    assert first == 1 and calls[0] == 2                # one pass per article, with or without an expired refusal
    assert plain.proposals and [(p.delivery_date, p.qty, p.supplier_id) for p in plain.proposals] == [(p.delivery_date, p.qty, p.supplier_id) for p in again.proposals]
    ds.flags = [CellFlag("A1", None, plain.proposals[0].delivery_date, "proposal_refused", 0.0)]
    refused = run(ds, horizon_days=40)                 # a refusal that still stands : the second pass lists what it hides
    assert calls[0] == 4 and refused.proposals_ignored and refused.proposals[0].delivery_date != plain.proposals[0].delivery_date


# ----------------------------------------------------------------------------- 1.1 / 1.2 : the dataset, once
def test_a_perimeter_view_is_the_dataset_built_for_that_perimeter(seed_source):
    """Actions 1.1 and 1.2 : the view of a perimeter taken from the full dataset holds the very records, in the
    same order, :func:`erp_dataset` builds for it – a planner, one article (through the per-article index),
    several, none."""
    full = erp_dataset(seed_source)
    index = ArticleIndex(full)
    ids = [a.article_id for a in full.articles]
    cases = [dict(planner="QUENTIN"), dict(planner="quentin"), dict(planner="NOBODY"), dict(article_ids=ids[2:7]), dict(article_ids=["nope"]),
             dict(planner="QUENTIN", article_ids=ids[:3]), *[dict(article_ids=[i]) for i in ids]]
    for case in cases:
        assert perimeter_view(full, index=index, **case) == erp_dataset(seed_source, **case), case
    assert perimeter_view(full) is full


def test_a_derived_article_brings_the_consumption_of_its_sources(seed_source):
    """A derived article reads the reported consumption of its sources : the view of that single article holds
    them, as the direct build does (the per-article index is not used for it)."""
    import pandas as pd
    terms = pd.DataFrame([{"article_id": AID, "source_article_id": "P-00003751", "coef": 2.0}])
    arts = seed_source.table("ref_articles").copy()
    arts.loc[arts["article_id"] == AID, "consumption_source"] = "derived"
    frames = {"ref_consumption_terms": terms, "ref_articles": arts}
    table = lambda name: frames.get(name, seed_source.table(name))  # noqa: E731
    full = erp_dataset(table)
    view = perimeter_view(full, article_ids=[AID], index=ArticleIndex(full))
    assert view == erp_dataset(table, article_ids=[AID])
    assert {c.article_id for c in view.consumption} == {AID, "P-00003751"}


def test_the_dataset_is_built_once_and_rebuilt_when_a_table_it_reads_changes(client):  # noqa: F811
    """Action 1.1 : reads and planner writes share one dataset ; a reference row that really changes rebuilds it ;
    a reference write that changes nothing does not."""
    ctx = get_context()
    for path, params in (("/api/config", {}), ("/api/grid", {"planner": "QUENTIN"}), (f"/api/articles/{AID}/projection", {}),
                         ("/api/flows", {}), ("/api/data/calendar", {}), ("/api/transports/board", {})):
        assert client.get(path, params=params).status_code == 200, path
    built = ctx.stats["dataset_builds"]
    assert 1 <= built <= 2                              # the two variants : with / without the holidays of the configuration
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "expression": "1200"}).status_code == 200
    assert client.post("/api/entries/flags/toggle", json={"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "kind": "proposal_refused"}).status_code == 200
    for path in ("/api/config", "/api/grid", f"/api/articles/{AID}/projection", "/api/flows", "/api/transports/board"):
        assert client.get(path).status_code == 200
    assert ctx.stats["dataset_builds"] == built        # planner cells are not part of the dataset
    row = next(r for r in client.get("/api/reference/ref_suppliers/rows").json() if r["supplier_id"] == SUP)
    same = {k: v for k, v in row.items() if k not in ("updated_at", "updated_by", "planners", "articles", "article_count")}
    assert client.put("/api/reference/ref_suppliers/rows", json={"values": same}).status_code == 200
    assert client.get("/api/grid").status_code == 200
    assert ctx.stats["dataset_builds"] == built        # the row was saved as it was : same fingerprint, same dataset
    assert client.put("/api/reference/ref_suppliers/rows", json={"values": {**same, "lead_time_days": 9}}).status_code == 200
    links = {l["supplier_id"]: l for l in client.get("/api/reference/links", params={"article_id": AID}).json()}
    assert links[SUP]["lead_time_days"] == 9 and ctx.stats["dataset_builds"] > built      # the change is read, the dataset rebuilt


def test_a_write_recomputes_the_article_it_touches_and_no_other(client):  # noqa: F811
    """Actions 3.1 and 3.2 : one result per article, kept as long as what the article reads stands.  A cell typed on
    one article recomputes that article ; the page of another article and the whole portfolio reuse the rest ;
    what is served equals a calculation made from nothing."""
    def computed(body) -> tuple[int, int]:
        line = next(d for d in reversed(body["diagnostics"]) if d.startswith("calcul "))
        return int(line.split()[1]), int(line.split()[4])

    first = client.get("/api/grid", params={"planner": "QUENTIN", "page_size": 200}).json()
    n = first["total"]
    assert computed(first) == (n, n)
    other = next(a["article"]["article_id"] for a in first["articles"] if a["article"]["article_id"] != AID)
    assert computed(client.get(f"/api/articles/{other}/projection").json()) == (0, 1)      # taken from the portfolio's results
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "expression": "1234"}).status_code == 200
    after = client.get("/api/grid", params={"planner": "QUENTIN", "page_size": 200}).json()
    assert computed(after) == (1, n)
    assert computed(client.get("/api/cockpit").json()) == (0, 16)                           # every article, another perimeter : nothing to compute
    # the same answers from a context that has kept nothing
    ctx = get_context()
    with ctx.session() as s:
        kept = mrp_service.compute(ctx, s, planner="QUENTIN")
        ctx._cache.clear()
        ctx._results.clear()
        fresh = mrp_service.compute(ctx, s, planner="QUENTIN")
    assert set(kept.articles) == set(fresh.articles)
    for aid, ar in fresh.articles.items():
        assert ar.kpis == kept.articles[aid].kpis and np.array_equal(ar.stock_plan, kept.articles[aid].stock_plan)
        assert [(p.delivery_date, p.qty) for p in ar.proposals] == [(p.delivery_date, p.qty) for p in kept.articles[aid].proposals]
    cell = next(c for c in client.get("/api/entries/plan", params={"article_id": AID}).json() if c["date"] == "2026-09-30")
    assert cell["qty"] == 1234 and kept.articles[AID].kpis["plan_cell_count"] >= 1


def test_weekly_parameters_never_leak_into_the_shared_dataset(client):  # noqa: F811
    """The article records are shared between requests : a weekly value is put on a copy.  Removing the value gives
    back the plain article – a mutated shared record would have kept it."""
    def week(wk):
        return next(w for w in client.get(f"/api/articles/{AID}/weekly-params").json()["weeks"] if w["week"] == wk)
    base = int(week("2026-W40")["values"]["coverage_target_days"])
    assert client.put("/api/params/overrides", json={"scope": "article_week", "key1": AID, "key2": "2026-W40", "field": "coverage_target_days", "value": base + 9}).status_code == 200
    assert week("2026-W40")["values"]["coverage_target_days"] == base + 9
    assert client.put("/api/params/overrides", json={"scope": "article_week", "key1": AID, "key2": "2026-W40", "field": "coverage_target_days", "value": None}).status_code == 200
    assert week("2026-W40")["values"]["coverage_target_days"] == base and week("2026-W40")["overridden"] == []
    assert all(not a.weekly for a in get_context().dataset().articles)


# ----------------------------------------------------------------------------- 1.5 – 1.10 : the server
def test_truck_marks_are_read_for_the_articles_shown(client):  # noqa: F811
    """Action 1.5 : the grid and the article page ask for the trucks of their own articles, with one statement."""
    from appro.services.transports import transports_by_order
    board = client.get("/api/transports/board", params={"weeks": 3}).json()
    truck = next(t for t in board["transports"] if t["orders"])
    aid, order_id = truck["orders"][0]["article_id"], truck["orders"][0]["order_id"]
    ctx = get_context()
    with ctx.session() as s:
        n = _statements(client)
        mine = transports_by_order(s, None, [aid])
        assert n[0] == 1 and truck["transport_id"] in mine[order_id]
        assert transports_by_order(s, None, []) == {} and transports_by_order(s, None, ["nope"]) == {}
        everything = transports_by_order(s)
        assert all(everything[k] == v for k, v in mine.items()) and len(everything) >= len(mine)
    lanes = client.get(f"/api/articles/{aid}/projection").json()["lanes"]
    assert any(truck["transport_id"] in o["transports"] for l in lanes for o in l["orders"] if o["order_id"] == order_id)


def test_the_undo_journal_reads_its_rows_in_batches_and_still_sees_a_conflict(client):  # noqa: F811
    """Action 1.6 : listing the journal no longer runs one statement per action ; « modifié depuis » is still found."""
    days = [f"2026-10-{d:02d}" for d in range(1, 31)]
    for i, day in enumerate(days):
        assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": day, "expression": str(100 + i)}).status_code == 200
    n = _statements(client)
    acts = client.get("/api/actions", params={"mine": "true", "limit": 40}).json()
    assert len(acts) == 30 and n[0] <= 12 and all(a["conflict"] is None and a["can_act"] for a in acts)
    # somebody else rewrites one of the cells : that action alone is in conflict
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": days[4], "expression": "999"},
                      headers={"x-forwarded-email": "alice@example.com"}).status_code == 200
    acts = client.get("/api/actions", params={"mine": "true", "limit": 40}).json()
    hit = [a for a in acts if a["conflict"]]
    assert len(hit) == 1 and "alice@example.com" in hit[0]["conflict"] and "02/10" not in hit[0]["label"]
    # a cell emptied since : « absent » is a state like another
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": days[9], "expression": ""},
                      headers={"x-forwarded-email": "alice@example.com"}).status_code == 200
    assert len([a for a in client.get("/api/actions", params={"mine": "true", "limit": 40}).json() if a["conflict"]]) == 2


def test_entry_lists_are_scoped_to_the_page(client):  # noqa: F811
    """Action 1.7 : the supply table asks for the cells of its articles from its first day, not for every row."""
    other = "P-00003751"
    for aid, day in ((AID, "2026-09-22"), (AID, "2026-10-06"), (other, "2026-10-06")):
        assert client.put("/api/entries/adjustments", json={"article_id": aid, "date": day, "expression": "5"}).status_code == 200
        assert client.post("/api/entries/flags/toggle", json={"article_id": aid, "supplier_id": None, "date": day, "kind": "proposal_refused"}).status_code == 200
    for path in ("/api/entries/adjustments", "/api/entries/flags"):
        assert len(client.get(path).json()) == 3
        assert {(r["article_id"], r["date"]) for r in client.get(path, params={"article_ids": [AID]}).json()} == {(AID, "2026-09-22"), (AID, "2026-10-06")}
        assert {(r["article_id"], r["date"]) for r in client.get(path, params={"article_ids": [AID, other], "date_from": "2026-10-01"}).json()} == {(AID, "2026-10-06"), (other, "2026-10-06")}
    assert client.get("/api/entries/plan", params={"article_ids": [AID], "date_from": "2026-09-01"}).json() == []


def test_a_week_of_flags_is_one_request_one_action(client):  # noqa: F811
    """Action 1.11 : the clicks of a week column travel together – one data version, one action to undo."""
    ctx = get_context()
    days = ["2026-09-28", "2026-09-29", "2026-09-30"]
    v0 = ctx.sync_version()
    r = client.post("/api/entries/flags/toggle-batch", json={"flags": [{"article_id": AID, "supplier_id": SUP, "date": d, "kind": "proposal_refused"} for d in days]})
    assert r.status_code == 200 and [f["date"] for f in r.json()] == days and "3 jours" in client.get("/api/actions").json()[0]["label"]
    assert ctx.sync_version() == v0 + 1 and len(client.get("/api/entries/flags", params={"article_id": AID}).json()) == 3
    assert client.post("/api/actions/undo-last").status_code == 200
    assert client.get("/api/entries/flags", params={"article_id": AID}).json() == []
    # nothing is written when one of them is refused : an ignored order before the reference day
    bad = [{"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "kind": "order_ignored"}, {"article_id": AID, "supplier_id": SUP, "date": "2026-09-01", "kind": "order_ignored"}]
    assert client.post("/api/entries/flags/toggle-batch", json={"flags": bad}).status_code == 422
    assert client.get("/api/entries/flags", params={"article_id": AID}).json() == []
    assert client.post("/api/entries/flags/toggle-batch", json={"flags": []}).json() == []


def test_answers_are_compressed_and_timed(client):  # noqa: F811
    """Actions 1.8 and 4.3 : a large answer travels gzipped ; every API answer says how long it took and how many
    SQL statements it ran ; ``/api/health`` gives the percentiles per route."""
    timing.reset()
    r = client.get("/api/grid", params={"planner": "QUENTIN"}, headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip" and r.json()["total"] >= 15
    assert "app;dur=" in r.headers["server-timing"] and "sql;desc=" in r.headers["server-timing"]
    small = client.get("/api/data/sync", headers={"Accept-Encoding": "gzip"})
    assert small.status_code == 200
    assert client.get("/api/grid", headers={"Accept-Encoding": "identity"}).headers.get("content-encoding") is None
    rows = {t["route"]: t for t in client.get("/api/health").json()["timings"]}
    assert rows["GET /api/grid"]["calls"] == 2 and rows["GET /api/grid"]["p95_ms"] >= rows["GET /api/grid"]["p50_ms"] >= 0


def test_the_grid_sends_the_erp_snapshots_of_its_window_only(client):  # noqa: F811
    """Action 1.9 : the list of ERP stock snapshots sent with each article of the table stops at the first day
    shown ; the article page keeps the whole history."""
    ctx = get_context()
    ctx.settings.erp_stock_table = "stock_snapshot"
    page = client.get("/api/grid", params={"planner": "QUENTIN", "history_weeks": 0}).json()
    art = next(a for a in page["articles"] if a["article"]["article_id"] == AID)
    full = client.get(f"/api/articles/{AID}/projection", params={"history_weeks": 0}).json()["erp_snapshots"]
    assert full and all(e["date"] >= page["period_start"][0] for e in art["erp_snapshots"])
    assert art["erp_snapshots"] == [e for e in full if e["date"] >= page["period_start"][0]]


def test_rights_are_resolved_once_and_follow_the_reference(client, monkeypatch):  # noqa: F811
    """Action 1.10 : the rights of a user are worked out when the tables they come from move, not twice a request."""
    import appro.api.deps as deps
    calls = [0]
    real = deps.resolve_access

    def counted(*a, **k):
        calls[0] += 1
        return real(*a, **k)
    monkeypatch.setattr(deps, "resolve_access", counted)
    deps._ACCESS.clear()
    for _ in range(4):
        assert client.get("/api/config").json()["access"]["role"] == "admin"       # no planner declared yet : everybody is admin
    assert calls[0] == 1
    put = lambda vals, h=None: client.put("/api/reference/ref_planners/rows", json={"values": vals}, headers=h or {})  # noqa: E731
    assert put({"planner_id": "PROC0", "name": "ROOT", "email": "root@example.com", "role": "admin", "active": True}).status_code == 200
    assert client.get("/api/config").json()["access"]["role"] == "reader"          # the table moved : the rights are read again
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "expression": "1"}).status_code == 403


def test_the_otd_lines_survive_a_planner_write(client, monkeypatch):  # noqa: F811
    """Action 2.6 : the OTD reads the ERP facts and a few reference tables ; a cell typed in the supply table does
    not rebuild its lines, a supplier that changes does."""
    builds = [0]
    real = otd_service.build

    def counted(*a, **k):
        builds[0] += 1
        return real(*a, **k)
    monkeypatch.setattr(otd_service, "build", counted)
    first = client.get("/api/performance/otd").json()
    assert builds[0] == 1
    assert client.put("/api/entries/plan", json={"article_id": AID, "supplier_id": SUP, "date": "2026-09-30", "expression": "77"}).status_code == 200
    assert client.get("/api/performance/otd").json()["totals"] == first["totals"] and builds[0] == 1
    row = next(r for r in client.get("/api/reference/ref_suppliers/rows").json() if r["supplier_id"] == SUP)
    vals = {k: v for k, v in row.items() if k not in ("updated_at", "updated_by", "planners", "articles", "article_count")}
    assert client.put("/api/reference/ref_suppliers/rows", json={"values": {**vals, "name": "ELANTAS (renommé)"}}).status_code == 200
    assert client.get("/api/performance/otd").status_code == 200 and builds[0] == 2


# ----------------------------------------------------------------------------- 2.2 / 2.4 : the ERP mirror
def test_the_mirror_is_reloaded_when_the_job_wrote_it_not_on_a_timer(tmp_path):
    """Action 2.4 : a mirror table is read again when the journal of the synchronisation says its content moved
    (fingerprint, else copy time and row count) – not every five minutes ; a table the job only **checked**
    (same fingerprint, new time) stays in memory."""
    engine = create_engine(f"sqlite:///{tmp_path / 'mirror.db'}")
    init_store(engine)
    table = ERP_MODELS["fct_prices"].__tablename__
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO {table} (article_id, price) VALUES ('A', 1.5)"))
        conn.execute(text("INSERT INTO erp_sync_log (table_name, row_count, synced_at, source, run_id, content_hash) VALUES (:t, 1, :at, '', 'r1', '1:42')"),
                     {"t": table, "at": utcnow()})
    src = LakebaseSource(engine, cache_ttl_seconds=3600.0)
    loads = [0]
    real = src._load
    src._load = lambda name: (loads.__setitem__(0, loads[0] + 1), real(name))[1]
    df, gen = src.frame_gen("fct_prices")
    assert len(df) == 1 and gen == 1
    src.invalidate()
    assert src.frame_gen("fct_prices")[1] == 1 and loads[0] == 1          # same mark : same frame
    with engine.begin() as conn:                                          # the job checked the table : unchanged
        conn.execute(text("UPDATE erp_sync_log SET synced_at = :at, run_id = 'r2' WHERE table_name = :t"), {"t": table, "at": utcnow() + dt.timedelta(hours=1)})
    src.invalidate()
    assert src.table("fct_prices") is df and loads[0] == 1
    with engine.begin() as conn:                                          # the job rewrote it
        conn.execute(text(f"INSERT INTO {table} (article_id, price) VALUES ('B', 2.5)"))
        conn.execute(text("UPDATE erp_sync_log SET row_count = 2, content_hash = '2:99' WHERE table_name = :t"), {"t": table})
    assert src.table("fct_prices") is df                                  # nobody said the data moved : the journal is not read again
    src.invalidate()                                                      # the data version moved
    df2, gen2 = src.frame_gen("fct_prices")
    assert len(df2) == 2 and gen2 == 2 and loads[0] == 2
    # a job of an earlier version writes no fingerprint : the copy time and the row count stand for it
    with engine.begin() as conn:
        conn.execute(text("UPDATE erp_sync_log SET content_hash = NULL WHERE table_name = :t"), {"t": table})
    src.invalidate()
    assert src.frame_gen("fct_prices")[1] == 3
    src.invalidate()
    assert src.frame_gen("fct_prices")[1] == 3
    # a table the job never logged falls back on the TTL : kept one hour here, reloaded at once with a TTL of zero
    assert src.frame_gen("fct_desadv")[1] == 1 and src.frame_gen("fct_desadv")[1] == 1
    hasty = LakebaseSource(engine, cache_ttl_seconds=0.0)
    assert hasty.frame_gen("fct_desadv")[1] == 1 and hasty.frame_gen("fct_desadv")[1] == 2


def test_one_thread_loads_a_table_the_others_wait(seed_source):
    """Action 2.4 : several requests arriving on a table that must be reloaded start one load, not one each."""
    import threading
    import time

    from appro.data.sources import LocalCsvSource
    src = LocalCsvSource(seed_source.folder)
    loads = [0]
    real = src._load

    def slow(name):
        loads[0] += 1
        time.sleep(0.05)
        return real(name)
    src._load = slow
    threads = [threading.Thread(target=src.table, args=("fct_receipts",)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert loads[0] == 1 and src.frame_gen("fct_receipts")[1] == 1


def test_the_job_leaves_an_unchanged_table_alone():
    """Action 2.2 : the job compares the fingerprint of the source content with the one it recorded ; the copy and
    the bump of the data version only happen when something moved."""
    import importlib.util

    from tests.conftest import SEED
    spec = importlib.util.spec_from_file_location("sync_job_perf", SEED.parents[1] / "jobs" / "sync_erp_to_lakebase.py")
    job = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(job)

    class _Df:
        def __init__(self, row):
            self._row = row

        def selectExpr(self, *exprs):
            assert "xxhash64(*)" in exprs[1]
            return self

        def first(self):
            if self._row is None:
                raise RuntimeError("no xxhash64 here")
            return self._row
    assert job.content_fingerprint(_Df({"n": 3, "h": 123456789012345678901234})) == "3:123456789012345678901234"
    assert job.content_fingerprint(_Df(None)) is None

    class _Cur:
        def __init__(self, answers):
            self.answers, self.last = answers, None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, query, params=None):
            self.last = "count" if "count(*)" in str(query) else "hash"

        def fetchone(self):
            return self.answers[self.last]

    class _Conn:
        def __init__(self, **answers):
            self.answers = answers

        def cursor(self):
            return _Cur(self.answers)
    assert job.unchanged(_Conn(hash=("3:1",), count=(3,)), "appro", "erp_prices", "3:1") is True
    assert job.unchanged(_Conn(hash=("3:2",), count=(3,)), "appro", "erp_prices", "3:1") is False     # the content moved
    assert job.unchanged(_Conn(hash=("3:1",), count=(0,)), "appro", "erp_prices", "3:1") is False     # the mirror was emptied
    assert job.unchanged(_Conn(hash=None, count=(3,)), "appro", "erp_prices", "3:1") is False         # never copied
    assert job.unchanged(_Conn(hash=("3:1",), count=(3,)), "appro", "erp_prices", None) is False      # no fingerprint : copy


# ----------------------------------------------------------------------------- 4.1 / 4.2 : what stops the drift
def test_moving_the_point_zero_forward_archives_the_adjustments_it_already_holds(client):  # noqa: F811
    """Action 4.1 : the reference stock is replaced by a stock counted at a later date.  The adjustments dated up to
    that date corrected the old reference stock ; the engine adds every adjustment dated on or before the point zero
    to the reference stock : they are archived (audit journal), or they would be counted twice."""
    for day, qty in (("2026-09-17", "-10"), ("2026-09-19", "-20"), ("2026-09-22", "-30")):
        assert client.put("/api/entries/adjustments", json={"article_id": AID, "date": day, "expression": qty}).status_code == 200
    before = client.get(f"/api/articles/{AID}/projection").json()
    assert before["init_date"] == "2026-09-18" and before["kpis"]["reference_correction"] == -10
    wb = load_workbook(io.BytesIO(client.get("/api/reference/fct_stock/template.xlsx", params={"filled": "true"}).content))
    ws = wb[wb.sheetnames[0]]
    col = next(c.column for c in ws[2] if str(c.value)[:10] == "2026-09-18")
    for row in range(2, ws.max_row + 1):
        ws.cell(row=row, column=col).value = dt.date(2026, 9, 19)
    buf = io.BytesIO()
    wb.save(buf)
    rep = client.post("/api/reference/fct_stock/import", files={"file": ("stock.xlsx", buf.getvalue())}, data={"mode": "replace"})
    assert rep.status_code == 201, rep.text
    note = rep.json()["notes"][0]
    assert "Point zéro recalé du 18/09/2026 au 19/09/2026" in note and "2 ajustement(s)" in note
    left = client.get("/api/entries/adjustments", params={"article_id": AID}).json()
    assert [(a["date"], a["qty"]) for a in left] == [("2026-09-22", -30)]
    after = client.get(f"/api/articles/{AID}/projection").json()
    assert after["init_date"] == "2026-09-19" and after["kpis"]["reference_correction"] == 0
    assert after["kpis"]["stock_reference"] == after["kpis"]["stock_on_hand"]
    archived = [a for a in client.get("/api/entries/audit", params={"limit": 50}).json() if a["action"] == "archive"]
    assert sorted(a["payload"]["date"] for a in archived) == ["2026-09-17", "2026-09-19"] and all("recalage" in a["payload"]["reason"] for a in archived)
    # the same file again : the date does not move, nothing is archived
    rep = client.post("/api/reference/fct_stock/import", files={"file": ("stock.xlsx", buf.getvalue())}, data={"mode": "replace"})
    assert rep.status_code == 201 and not any("recalé" in n for n in rep.json()["notes"]) and len(client.get("/api/entries/adjustments", params={"article_id": AID}).json()) == 1


def test_old_audit_rows_leave_at_start_up(client):  # noqa: F811
    """Action 4.2 : the audit journal keeps ``APPRO_AUDIT_RETENTION_DAYS`` days (0 : everything)."""
    ctx = get_context()
    with ctx.session() as s:
        s.add(AuditLog(ts=utcnow() - dt.timedelta(days=500), user="x", action="upsert", entity_type="plan_cell", payload_json="{}"))
        s.add(AuditLog(ts=utcnow() - dt.timedelta(days=30), user="x", action="upsert", entity_type="plan_cell", payload_json="{}"))
        s.commit()
        assert purge_audit(s, 0) == 0 and purge_audit(s, 400) == 1 and purge_audit(s, 400) == 0
        assert s.query(AuditLog).count() == 1


def test_indexes_declared_later_are_created_on_existing_tables(tmp_path):
    """Action 4.2 : the index that finds « the versions holding this week » is created on a base that predates it."""
    from sqlalchemy import inspect

    from appro.data.store import ensure_indexes
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    init_store(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_app_pdp_lines_week_version"))
    assert "ix_app_pdp_lines_week_version" not in {i["name"] for i in inspect(engine).get_indexes("app_pdp_lines")}
    assert ensure_indexes(engine) == ["ix_app_pdp_lines_week_version"] and ensure_indexes(engine) == []


def test_reference_counts_and_pdp_statistics_take_one_statement_each(client):  # noqa: F811
    """Actions 4.2 and 5.3 : the list of the reference tables counts its rows in the database ; the list of the
    PDP versions reads the statistics of every version together."""
    tables = {t["name"]: t["rows"] for t in client.get("/api/reference/tables").json()}
    assert tables["ref_articles"] == 16 and tables["ref_suppliers"] == 11
    n = _statements(client)
    versions = client.get("/api/pdp/versions").json()
    assert versions and versions[0]["line_count"] > 0 and versions[0]["programs"] > 0 and n[0] <= 3
    assert AS_OF == "2026-09-19"
