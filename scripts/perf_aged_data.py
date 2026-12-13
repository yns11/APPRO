"""Generate a seed-shaped dataset to measure how the application ages.

    python scripts/perf_aged_data.py OUT --k 25 --init-age 7                      # « jour 1 » : point zero one week old
    python scripts/perf_aged_data.py OUT --k 25 --init-age 91                     # same facts, point zero three months old
    python scripts/perf_aged_data.py OUT --k 25 --init-age 91 --extra-items 3000  # + the ERP rows of the articles outside the reference

Every scenario has the same « today » (AS_OF) and the same future ; only the age of the point zero and the
volume of the fact tables change.  The seed (16 articles) is replicated K times."""
from __future__ import annotations

import argparse
import datetime as dt
import random
import shutil
from pathlib import Path

import pandas as pd

SEED = Path(__file__).resolve().parents[1] / "data" / "seed"
SEED_AS_OF = dt.date(2026, 9, 25)
AS_OF = dt.date(2026, 12, 18)
SHIFT = (AS_OF - SEED_AS_OF).days        # 84 days : every seed date moves with « today »


def shift(col: pd.Series, days: int = SHIFT) -> pd.Series:
    d = pd.to_datetime(col, errors="coerce") + pd.Timedelta(days=days)
    return d.dt.strftime("%Y-%m-%d").fillna("")


def rep(df: pd.DataFrame, k: int, cols: dict[str, str]) -> pd.DataFrame:
    """K copies of the frame ; ``cols`` : column → separator of the copy suffix."""
    out = [df]
    for i in range(1, k):
        c = df.copy()
        for col, sep in cols.items():
            c[col] = c[col].where(c[col] == "", c[col] + f"{sep}{i:02d}")
        out.append(c)
    return pd.concat(out, ignore_index=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--k", type=int, default=25)
    ap.add_argument("--init-age", type=int, default=7, help="days between the point zero and today")
    ap.add_argument("--extra-items", type=int, default=0, help="ERP items outside the reference (snapshots, receipts, orders)")
    ap.add_argument("--snap-days", type=int, default=0, help="days of ERP stock snapshots kept (default : since the point zero)")
    a = ap.parse_args()
    out = Path(a.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    rnd = random.Random(7)
    read = lambda n: pd.read_csv(SEED / f"{n}.csv", dtype=str, keep_default_na=False)  # noqa: E731
    init = AS_OF - dt.timedelta(days=a.init_age)

    # ---- reference : the articles (and what hangs on them) K times ; suppliers, programmes, calendars as they are
    for n in ("ref_suppliers", "ref_programs", "ref_carriers", "ref_delivery_schedule", "ref_consumption_terms", "ref_closed_orders"):
        if (SEED / f"{n}.csv").exists():
            shutil.copy(SEED / f"{n}.csv", out / f"{n}.csv")
    ra = rep(read("ref_articles"), a.k, {"article_id": "-"})
    # five portfolios : the copies are dealt between QUENTIN and four colleagues
    n0 = len(read("ref_articles"))
    ra["planner"] = [p if (i // n0) % 5 == 0 or not p else f"APPRO{(i // n0) % 5}" for i, p in enumerate(ra["planner"])]
    ra.to_csv(out / "ref_articles.csv", index=False)
    rep(read("ref_article_suppliers"), a.k, {"article_id": "-"}).to_csv(out / "ref_article_suppliers.csv", index=False)
    rep(read("ref_bom"), a.k, {"article_id": "-"}).to_csv(out / "ref_bom.csv", index=False)
    rep(read("fct_prices"), a.k, {"article_id": "-"}).to_csv(out / "fct_prices.csv", index=False)
    pdp = read("pdp_seed")
    pdp["week_start"] = shift(pdp["week_start"])
    pdp.to_csv(out / "pdp_seed.csv", index=False)

    # ---- facts, moved with « today »
    stock = rep(read("fct_stock"), a.k, {"article_id": "-"})
    stock["snapshot_date"] = init.isoformat()
    stock.to_csv(out / "fct_stock.csv", index=False)
    arts = list(stock["article_id"])

    po = read("fct_purchase_orders")
    po["expected_date"] = shift(po["expected_date"])
    po = rep(po, a.k, {"article_id": "-", "order_id": "-"})
    rc = read("fct_receipts")
    rc["receipt_date"] = shift(rc["receipt_date"])
    rc = rep(rc, a.k, {"article_id": "-", "receipt_id": "-"})
    cs = read("fct_consumption_actual")
    cs["date"] = shift(cs["date"])
    # the seed stops a week before its « today » : fill the gap up to yesterday with the last known days
    tail = cs[cs["date"] >= (AS_OF - dt.timedelta(days=21)).isoformat()].copy()
    tail["date"] = shift(tail["date"], 7)
    cs = pd.concat([cs, tail[tail["date"] < AS_OF.isoformat()]], ignore_index=True).drop_duplicates(["article_id", "date"])
    cs = rep(cs, a.k, {"article_id": "-"})
    dv = read("fct_desadv")
    dv["issue_date"] = shift(dv["issue_date"])
    dv = rep(dv, a.k, {"article_id": "-", "desadv_id": "-"})

    # ---- ERP stock snapshots : every day of the window, B06 for everyone, B06VRAC for a third
    days = a.snap_days or a.init_age
    snap_days = [AS_OF - dt.timedelta(days=i) for i in range(1, days + 1)]
    rows = []
    items = arts + [f"X-{i:06d}" for i in range(a.extra_items)]
    for it in items:
        base = rnd.uniform(200, 20000)
        vrac = rnd.random() < 0.33
        for d in snap_days:
            rows.append((it, d.isoformat(), "B06", round(base * rnd.uniform(0.6, 1.2), 2)))
            if vrac:
                rows.append((it, d.isoformat(), "B06VRAC", round(base * 0.1, 2)))
    pd.DataFrame(rows, columns=["article_id", "snapshot_date", "warehouse", "qty"]).to_csv(out / "fct_stock_snapshot.csv", index=False)

    # ---- the ERP extractions hold every article of the plant, not only the reference : same density per item
    if a.extra_items:
        per_po, per_rc, per_cs = len(po) / len(arts), len(rc) / len(arts), len(cs) / len(arts)
        x = [f"X-{i:06d}" for i in range(a.extra_items)]
        n = int(per_po * len(x))
        xpo = po.sample(n=n, replace=True, random_state=1).reset_index(drop=True)
        xpo["article_id"] = [x[i % len(x)] for i in range(n)]
        xpo["order_id"] = [f"XPO-{i:07d}" for i in range(n)]
        po = pd.concat([po, xpo], ignore_index=True)
        n = int(per_rc * len(x))
        xrc = rc.sample(n=n, replace=True, random_state=2).reset_index(drop=True)
        xrc["article_id"] = [x[i % len(x)] for i in range(n)]
        xrc["receipt_id"] = [f"XRC-{i:07d}" for i in range(n)]
        rc = pd.concat([rc, xrc], ignore_index=True)
        n = int(per_cs * len(x))
        xcs = cs.sample(n=n, replace=True, random_state=3).reset_index(drop=True)
        xcs["article_id"] = [x[i % len(x)] for i in range(n)]
        cs = pd.concat([cs, xcs], ignore_index=True).drop_duplicates(["article_id", "date"])
    po.to_csv(out / "fct_purchase_orders.csv", index=False)
    rc.to_csv(out / "fct_receipts.csv", index=False)
    cs.to_csv(out / "fct_consumption_actual.csv", index=False)
    dv.to_csv(out / "fct_desadv.csv", index=False)
    print(f"{out.name}: {len(arts)} articles · init {init} · orders {len(po)} · receipts {len(rc)} · consumption {len(cs)} · snapshots {len(rows)}")


if __name__ == "__main__":
    main()
