"""Latency of the main routes on a generated dataset (scripts/perf_aged_data.py).

    python scripts/perf_aged_bench.py DATASET_DIR [--age-app] [--profile grid|cockpit|projection|board] [--runs 5]

``--age-app`` fills the application tables with three months of use (journal, past cells, past trucks)."""
from __future__ import annotations

import argparse
import cProfile
import datetime as dt
import io
import json
import pstats
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402

from appro.api.main import create_app  # noqa: E402
from appro.config import Settings  # noqa: E402
from appro.data.assembler import erp_dataset  # noqa: E402
from appro.data.schemas import FACT_TABLES  # noqa: E402
from appro.data.sources import LocalCsvSource  # noqa: E402
from appro.data.store import (  # noqa: E402
    AppCellFlag,
    AppPlanCell,
    AppTransport,
    AppTransportOrder,
    AuditLog,
    init_store,
)
from appro.engine import run_mrp  # noqa: E402
from appro.services import mrp_service  # noqa: E402
from appro.services.context import AppContext, bootstrap_reference, set_context  # noqa: E402

AS_OF = dt.date(2026, 12, 18)
PLANNER = "QUENTIN"


def med(fn, runs: int) -> tuple[float, object]:
    xs, last = [], None
    for _ in range(runs):
        t0 = time.perf_counter()
        last = fn()
        xs.append(1000 * (time.perf_counter() - t0))
    return statistics.median(xs), last


def age_app(factory, ds, days: int = 91) -> dict[str, int]:
    """Three months of use : 150 writes a working day in the journal, the plan cells and refusals of the past weeks,
    25 trucks a working day with four orders each."""
    arts = [a.article_id for a in ds.articles]
    firm = [o for o in ds.orders if o.order_type.value == "FIRM" and o.supplier_id]
    n = {"audit": 0, "cells": 0, "flags": 0, "transports": 0, "transport_orders": 0}
    with factory() as s:
        k = 50000
        for back in range(1, days + 1):
            d = AS_OF - dt.timedelta(days=back)
            if d.isoweekday() > 5:
                continue
            for i in range(150):
                s.add(AuditLog(ts=dt.datetime.combine(d, dt.time(8)) + dt.timedelta(minutes=3 * i), user=f"appro{i % 5}@example.com", action="upsert",
                               entity_type="plan_cell", entity_id=f"x{back}-{i}", article_id=arts[(back * 7 + i) % len(arts)],
                               payload_json=json.dumps({"date": d.isoformat(), "supplier_id": "S-000545", "expression": "1600", "qty": 1600.0, "note": ""})))
                n["audit"] += 1
            for i in range(40):
                a = arts[(back * 13 + i * 3) % len(arts)]
                s.add(AppPlanCell(article_id=a, supplier_id="S-000545", date=d, qty=float(100 + i), expression=str(100 + i), updated_by="x"))
                n["cells"] += 1
            for i in range(10):
                s.add(AppCellFlag(kind="proposal_refused" if i % 2 else "order_ignored", article_id=arts[(back * 11 + i * 5) % len(arts)],
                                  supplier_id="S-000545", date=d, qty=0.0, note="", updated_by="x"))
                n["flags"] += 1
            for i in range(25):
                k += 1
                t = AppTransport(transport_id=f"EM{k:05d}A", supplier_id=firm[(k * 3) % len(firm)].supplier_id, date=d, time="08:00", docks="B15",
                                 mode="fournisseur", status="planned", created_by="application")
                for j in range(4):
                    o = firm[(k * 17 + j) % len(firm)]
                    t.orders.append(AppTransportOrder(order_id=o.order_id, article_id=o.article_id, supplier_id=o.supplier_id or "", ref=o.ref,
                                                      expected_date=d, qty=float(o.qty_ordered)))
                    n["transport_orders"] += 1
                s.add(t)
                n["transports"] += 1
        s.commit()
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("seed")
    ap.add_argument("--age-app", action="store_true")
    ap.add_argument("--profile", default="")
    ap.add_argument("--runs", type=int, default=5)
    a = ap.parse_args()
    seed = Path(a.seed)
    db = seed / "bench.db"
    if db.exists():
        db.unlink()
    engine = create_engine(f"sqlite:///{db}", connect_args={"check_same_thread": False})
    nq = [0]
    event.listen(engine, "before_cursor_execute", lambda *_: nq.__setitem__(0, nq[0] + 1))
    factory = init_store(engine)
    bootstrap_reference(factory, seed)
    source = LocalCsvSource(seed, cache_ttl_seconds=1e9)
    settings = Settings(data_source="local", seed_dir=seed, as_of=AS_OF, static_dir=seed / "no-such-dir", erp_stock_table="stock_snapshot")
    ctx = AppContext(settings=settings, source=source, session_factory=factory)
    set_context(ctx)
    client = TestClient(create_app(), headers={"x-forwarded-email": "bench@example.com"})

    out: list[tuple[str, float, str]] = []
    t0 = time.perf_counter()
    rows = {n: len(source.table(n)) for n in FACT_TABLES}
    out.append(("lecture des tables de faits (CSV → pandas)", 1000 * (time.perf_counter() - t0), f"{sum(rows.values()):,} lignes".replace(",", " ")))
    ms, ds = med(lambda: erp_dataset(ctx.table), 3)
    out.append(("erp_dataset complet (appelé par /grid, /projection, /config…)", ms, f"{len(ds.articles)} articles"))
    with ctx.session() as session:        # the engine alone, on one portfolio : cost per article and length of the window
        params = mrp_service.build_params(ctx, session)
        dsp = erp_dataset(ctx.table, planner=PLANNER, holidays=settings.holiday_dates)
        mrp_service.app_entries_into_dataset(dsp, session, params)
        ms, res = med(lambda: run_mrp(dsp, params), 3)
        days = len(next(iter(res.articles.values())).dates)
        out.append(("moteur seul, un portefeuille", ms, f"{len(res.articles)} articles · {ms / len(res.articles):.1f} ms/article · fenêtre de {days} jours"))
    aged = age_app(factory, ds) if a.age_app else {}
    if aged:
        ctx.bump()
    arts = [x.article_id for x in ds.articles if x.planner == PLANNER]

    def get(path: str, **params):
        q0 = nq[0]
        r = client.get(path, params={k: v for k, v in params.items() if v is not None})
        assert r.status_code == 200, (path, r.status_code, r.text[:300])
        return len(r.content), nq[0] - q0

    def row(label: str, path: str, runs: int = a.runs, **params):
        ms, (size, q) = med(lambda: get(path, **params), runs)
        out.append((label, ms, f"{size / 1024:.0f} ko · {q} req. SQL"))

    row("config (premier appel de chaque page)", "/api/config")
    row("tableau de bord, cache froid", "/api/cockpit", runs=1, planner=PLANNER)
    row("tableau de bord, cache chaud", "/api/cockpit", planner=PLANNER)
    row("tableau d'appro page de 20, cache chaud", "/api/grid", planner=PLANNER, page=1, page_size=20)
    row("fiche article, article jamais ouvert", f"/api/articles/{arts[3]}/projection", runs=1)
    row("fiche article, cache chaud", f"/api/articles/{arts[3]}/projection")
    row("flux du jour", "/api/flows", planner=PLANNER)
    row("file d'exceptions", "/api/exceptions", planner=PLANNER)
    row("planning transport, première lecture (réconciliation)", "/api/transports/board", runs=1, planner=PLANNER)
    row("planning transport, lecture suivante", "/api/transports/board", planner=PLANNER)
    row("journal des actions", "/api/actions")

    day = (AS_OF + dt.timedelta(days=3)).isoformat()
    i = [0]

    def write_then_read():
        i[0] += 1
        q0 = nq[0]
        r = client.put("/api/entries/plan", json={"article_id": arts[0], "supplier_id": "S-000545", "date": day, "expression": str(100 + i[0])})
        assert r.status_code == 200, r.text
        size, _ = get("/api/grid", planner=PLANNER, page=1, page_size=20)
        return size, nq[0] - q0

    ms, (size, q) = med(write_then_read, 3)
    out.append(("saisie d'une cellule + relecture du tableau", ms, f"{size / 1024:.0f} ko · {q} req. SQL"))

    print(f"\n=== {seed.name}{' + tables applicatives vieillies ' + str(aged) if aged else ''}")
    print("    " + " · ".join(f"{k[4:]} {v:,}".replace(",", " ") for k, v in rows.items()))
    for label, ms, extra in out:
        print(f"{label:62} {ms:9.0f} ms   {extra}")

    if a.profile:
        target = {"grid": lambda: get("/api/grid", planner=PLANNER, page=1, page_size=20),
                  "cockpit": lambda: (ctx.bump(), get("/api/cockpit", planner=PLANNER)),
                  "projection": lambda: get(f"/api/articles/{arts[5]}/projection"),
                  "board": lambda: get("/api/transports/board", planner=PLANNER)}[a.profile]
        pr = cProfile.Profile()
        pr.enable()
        target()
        pr.disable()
        buf = io.StringIO()
        pstats.Stats(pr, stream=buf).sort_stats("cumulative").print_stats(28)
        print("\n".join(l for l in buf.getvalue().splitlines() if l.strip())[:6000])
    set_context(None)


if __name__ == "__main__":
    main()
