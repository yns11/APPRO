"""Assemble the dataset (reference + ERP facts + planner cells + parameters + active PDP) and run the engine."""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import logging
import time
from collections import defaultdict
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.store import (
    AppAdjustment,
    AppCellFlag,
    AppPlanCell,
    ParamOverride,
    PdpLine,
    PdpVersion,
    ProgramScrap,
    audit,
)
from ..engine import run_mrp
from ..engine.calendar import iso_week_label, iso_week_monday
from ..engine.models import AdjustCell, CellFlag, Dataset, EngineParams, MrpResult, PlanCell
from ..engine.models import PdpLine as EnginePdpLine
from ..engine.runner import resolve_as_of, resolve_init_date
from .context import AppContext, article_size
from .expression import evaluate

log = logging.getLogger(__name__)

# stock-policy parameters that may be customised per ISO week (scope ``article_week``, key2 = "2026-W40")
ARTICLE_WEEK_FIELDS = {"coverage_target_days": int, "alert_red_days": int, "alert_yellow_days": int, "overstock_days": int}
GLOBAL_FIELDS = {f.name: f.type for f in dataclasses.fields(EngineParams)}
#: the rules a user may change from the Paramètres screen (the others are display or technical)
EDITABLE_GLOBAL_FIELDS = ("target_tolerance_pct", "lead_margin_days", "stock_drift_pct", "stock_drift_min_packs", "stock_drift_persist",
                          "otd_weight_qty", "otd_weight_punctuality", "otd_weight_desadv", "otd_band1_days", "otd_band1_score",
                          "otd_band2_days", "otd_band2_score", "abc_a_pct", "abc_b_pct", "xyz_x_cv", "xyz_y_cv",
                          "segment_coverage_days", "segment_service_pct",
                          "dock_slot_start", "dock_slot_end", "dock_slot_minutes", "dock_slot_capacity")


def cutoff_passed(suppliers: Iterable[Any], now: dt.datetime | None = None, tz: str = "Europe/Paris") -> tuple[str, ...]:
    """Suppliers whose order cut-off hour (``ref_suppliers.cutoff_time``, Paris time) is already past : an order
    placed now leaves on the next working day.  The tuple is part of the cache key, so a result is recomputed
    only when a cut-off is crossed, never at every minute."""
    if now is None:
        try:
            from zoneinfo import ZoneInfo
            now = dt.datetime.now(ZoneInfo(tz))
        except Exception:   # unknown zone : the server clock
            now = dt.datetime.now()
    t = now.time().replace(tzinfo=None)
    return tuple(sorted(s.supplier_id for s in suppliers if s.cutoff is not None and t >= s.cutoff))


def apply_weekly_overrides(ds: Dataset, overrides: list[ParamOverride]) -> list[str]:
    """Put the weekly values of the stock policy on the articles of the dataset.  The article records are shared
    with the cached dataset : an article that receives a value is **replaced by a copy** in this dataset."""
    notes = []
    arts = {a.article_id: a for a in ds.articles}
    own: dict[str, Any] = {}
    for o in overrides:
        if o.scope != "article_week" or o.key1 not in arts or o.field not in ARTICLE_WEEK_FIELDS:
            continue
        try:
            value = ARTICLE_WEEK_FIELDS[o.field](o.value)
        except (TypeError, ValueError) as exc:
            notes.append(f"paramètre {o.key1}/{o.key2}/{o.field}={o.value!r} ignoré : {exc}")
            continue
        if o.key1 not in own:
            own[o.key1] = dataclasses.replace(arts[o.key1], weekly={wk: dict(v) for wk, v in arts[o.key1].weekly.items()})
        own[o.key1].weekly.setdefault(o.key2, {})[o.field] = value
    if own:
        ds.articles = [own.get(a.article_id, a) for a in ds.articles]
    return notes


def global_param_overrides(session: Session) -> dict[str, Any]:
    rows = session.scalars(select(ParamOverride).where(ParamOverride.scope == "global")).all()
    out: dict[str, Any] = {}
    for r in rows:
        if r.field in GLOBAL_FIELDS:
            out[r.field] = _coerce_param(r.field, r.value)
    return out


def _coerce_param(field: str, value: Any) -> Any:
    default = getattr(EngineParams(), field)
    if isinstance(default, bool):
        return str(value).lower() in ("true", "1", "oui", "yes")
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(str(value).replace(",", "."))
    if isinstance(default, tuple):
        if isinstance(value, str):
            return tuple(x.strip() for x in value.split(",") if x.strip())
        return tuple(value)
    if field == "as_of" and value:
        return dt.date.fromisoformat(str(value)) if not isinstance(value, dt.date) else value
    return value if default is None else type(default)(value)


def purge_orphan_overrides(session: Session) -> int:
    """Delete the overrides of rules that no longer exist (an earlier version of the application) ;
    returns the number of rows removed.  Called at start-up."""
    rows = session.scalars(select(ParamOverride)).all()
    n = 0
    for r in rows:
        allowed = GLOBAL_FIELDS if r.scope == "global" else ARTICLE_WEEK_FIELDS if r.scope == "article_week" else {}
        if r.field not in allowed:
            session.delete(r)
            n += 1
    if n:
        session.commit()
    return n


def build_params(ctx: AppContext, session: Session, **requested: Any) -> EngineParams:
    """Defaults < settings < global overrides (DB) < request parameters."""
    s = ctx.settings
    base: dict[str, Any] = {
        "horizon_days": s.horizon_days, "history_weeks": s.history_weeks,
        "working_weekdays": tuple(int(x) for x in s.working_weekdays.split(",") if x.strip()),
    }
    if s.as_of:
        base["as_of"] = s.as_of
    base.update(global_param_overrides(session))
    for k, v in requested.items():
        if v is None or k not in GLOBAL_FIELDS:
            continue
        base[k] = _coerce_param(k, v)
    return EngineParams(**base)


def first_full_monday(init_date: dt.date, this_monday: dt.date | None = None) -> dt.date:
    """First complete ISO week after the point zero : the week of ``init_date`` when it is a Monday, else
    the next one ; never after the current week (a point zero set this week starts the sheet on the
    current week).  The PDP sheet and the past weeks of the effective plan start there."""
    monday = iso_week_monday(init_date)
    first = monday if monday == init_date else monday + dt.timedelta(days=7)
    return min(first, this_monday) if this_monday else first


def plan_versions_by_week(session: Session, mondays: list[dt.date]) -> list[dict[str, Any]]:
    """For each past week, the imported PDP version that stands for « the plan of that week » :

    * ``monday`` : the **latest version imported before the Monday** of the week **that holds a line
      for that week** (what the CBN saw on that Monday) ;
    * ``later`` : no version imported before the Monday holds the week (the application was not yet in
      use, or every earlier version stopped before it) → the **first version imported afterwards** that
      holds the week is taken instead (flagged : it was not known on the Monday) ;
    * ``none`` : no imported version holds the week.
    The versions are matched on their content, never on their active flag : an old version stays
    the plan of its weeks after a newer import."""
    if not mondays:
        return []
    weeks = sorted(set(mondays))
    rows = session.execute(
        select(PdpLine.week_start, PdpVersion.id, PdpVersion.name, PdpVersion.imported_at)
        .join(PdpVersion, PdpVersion.id == PdpLine.version_id)
        .where(PdpLine.week_start >= weeks[0], PdpLine.week_start <= weeks[-1])
        .group_by(PdpLine.week_start, PdpVersion.id, PdpVersion.name, PdpVersion.imported_at)).all()
    by_week: dict[dt.date, list[tuple[dt.datetime, str, str]]] = defaultdict(list)
    for week_start, vid, name, imported_at in rows:
        by_week[week_start].append((imported_at, vid, name))
    out = []
    for monday in weeks:
        cutoff = dt.datetime.combine(monday, dt.time.min)
        cands = sorted(by_week.get(monday, []))
        before = [c for c in cands if c[0] < cutoff]
        after = [c for c in cands if c[0] >= cutoff]
        if before:
            imported_at, vid, name = before[-1]
            origin = "monday"
        elif after:
            imported_at, vid, name = after[0]
            origin = "later"
        else:
            imported_at, vid, name, origin = None, None, None, "none"
        out.append({"week": iso_week_label(monday), "week_start": monday.isoformat(), "version_id": vid, "version_name": name,
                    "imported_at": imported_at.isoformat(timespec="minutes") if imported_at else None, "origin": origin})
    return out


def effective_pdp(session: Session, programs: set[str], as_of: dt.date, init_date: dt.date) -> tuple[list[EnginePdpLine], dict[str, Any]]:
    """The one production plan every screen and the engine use (docs/regles_metier.md § 11 bis) :

    * current week and the weeks after it : the **active version** ;
    * past weeks, from the first complete week after the point zero : the active version when it holds
      the week ; otherwise the version **known at the Monday** of the week (:func:`plan_versions_by_week`),
      else the first version imported afterwards that holds it ; else nothing.
    Returns the lines (programmes with a bill of material only) and a meta dict : the active version and,
    per past week, the version the plan comes from."""
    this_monday = iso_week_monday(as_of)
    active = session.scalars(select(PdpVersion).where(PdpVersion.active.is_(True))).first()
    lines: list[EnginePdpLine] = []
    active_weeks: set[dt.date] = set()
    if active:
        for l in session.scalars(select(PdpLine).where(PdpLine.version_id == active.id)).all():
            if l.program_id in programs:
                lines.append(EnginePdpLine(l.program_id, l.week_start, l.qty, version=f"APP:{active.id}"))
            active_weeks.add(l.week_start)
    first = first_full_monday(init_date, this_monday)
    past = [first + dt.timedelta(days=7 * k) for k in range((this_monday - first).days // 7)] if this_monday > first else []
    week_origin: dict[str, dict[str, Any]] = {}
    missing = [m for m in past if m not in active_weeks]
    fallback = {dt.date.fromisoformat(v["week_start"]): v for v in plan_versions_by_week(session, missing)}
    for m in past:
        if m in active_weeks:
            week_origin[m.isoformat()] = {"origin": "active", "version_id": active.id if active else None, "version_name": active.name if active else None}
            continue
        v = fallback.get(m)
        week_origin[m.isoformat()] = {"origin": v["origin"] if v else "none", "version_id": v["version_id"] if v else None,
                                      "version_name": v["version_name"] if v else None}
        if v and v["version_id"]:
            for l in session.scalars(select(PdpLine).where(PdpLine.version_id == v["version_id"], PdpLine.week_start == m)).all():
                if l.program_id in programs:
                    lines.append(EnginePdpLine(l.program_id, l.week_start, l.qty, version=f"APP:{v['version_id']}"))
    meta = {"pdp_version": {"id": active.id, "name": active.name} if active else None, "pdp_first_week": first.isoformat(),
            "pdp_week_origin": week_origin}
    return lines, meta


def _of_articles(session: Session, model: Any, ids: set[str], *where: Any) -> Iterable[Any]:
    """The rows of a planner table for the articles given : filtered by the database for a perimeter (a portfolio,
    one article), read whole only for the full reference."""
    q = select(model).where(*where).order_by(model.article_id, model.date, model.id)
    if len(ids) > 400:
        return [r for r in session.scalars(q) if r.article_id in ids]
    return session.scalars(q.where(model.article_id.in_(sorted(ids)))).all() if ids else []


def app_entries_into_dataset(ds: Dataset, session: Session, params: EngineParams | None = None) -> None:
    """Merge the planner cells and the effective production plan into the dataset (``params`` gives the
    simulated « today » ; the real date otherwise).  A plan cell dated before today has expired (the engine never
    reads it) : it is not loaded."""
    ids = {a.article_id for a in ds.articles}
    as_of = resolve_as_of(ds, params) if params is not None else dt.date.today()
    for c in _of_articles(session, AppAdjustment, ids):
        ds.adjustments.append(AdjustCell(c.article_id, c.date, c.qty, c.note))
    for c in _of_articles(session, AppPlanCell, ids, AppPlanCell.date >= as_of):
        ds.plan.append(PlanCell(c.article_id, c.supplier_id or None, c.date, c.qty, c.note))
    for f in _of_articles(session, AppCellFlag, ids):
        ds.flags.append(CellFlag(f.article_id, f.supplier_id or None, f.date, f.kind, f.qty))
    programs = {b.program_id for b in ds.bom}
    init_date = resolve_init_date(ds, as_of)
    ds.pdp, meta = effective_pdp(session, programs, as_of, init_date)
    ds.meta.update(meta)
    rates = scrap_rates(session)
    for p in ds.pdp:
        p.scrap_pct = scrap_rate_at(rates, p.program_id, p.week_start)


def scrap_rates(session: Session) -> dict[str, list[tuple[dt.date, float]]]:
    """Dated programme scrap rates, per programme, in week order."""
    out: dict[str, list[tuple[dt.date, float]]] = {}
    for r in session.scalars(select(ProgramScrap).order_by(ProgramScrap.program_id, ProgramScrap.week_start)):
        out.setdefault(r.program_id, []).append((r.week_start, float(r.rate_pct or 0.0)))
    return out


def scrap_rate_at(rates: dict[str, list[tuple[dt.date, float]]], program_id: str, week_start: dt.date) -> float:
    """Rate in force for one week : the latest row dated on or before its Monday ; 0 before the first row."""
    rate = 0.0
    for start, value in rates.get(program_id, ()):
        if start <= week_start:
            rate = value
        else:
            break
    return rate


def _cache_key(version: int, planner: str | None, article_ids: list[str] | None, params: EngineParams) -> str:
    # « today » is part of the result: a result computed yesterday must not survive midnight
    payload = {"v": version, "today": (params.as_of or dt.date.today()).isoformat(), "planner": planner, "articles": sorted(article_ids or []),
               "params": dataclasses.asdict(params)}
    return hashlib.sha1(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()


def _digest(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


def article_keys(ds: Dataset, params: EngineParams) -> dict[str, str]:
    """For each active article of the dataset, the fingerprint of **everything its calculation reads** : the state of
    the reference tables and of the ERP facts (``data_token``), the rules and today, its weekly parameters, its
    adjustments, plan cells and flags, and the production plan of the programmes that consume it.  Same
    fingerprint = same result, whatever the perimeter it was computed in : a write on one article leaves the
    calculation of the others in place."""
    base = _digest(ds.meta.get("data_token"), dataclasses.asdict(params), (params.as_of or dt.date.today()).isoformat(),
                   [d.isoformat() for d in ds.holidays], [d.isoformat() for d in ds.open_days])
    lines: dict[str, list] = defaultdict(list)
    for p in ds.pdp:
        lines[p.program_id].append((p.week_start.isoformat(), p.qty, p.scrap_pct))
    programs = {pid: _digest(sorted(rows)) for pid, rows in lines.items()}
    uses: dict[str, set[str]] = defaultdict(set)
    for b in ds.bom:
        uses[b.article_id].add(b.program_id)
    entries: dict[str, list] = defaultdict(list)
    for kind, rows in (("a", ds.adjustments), ("p", ds.plan), ("f", ds.flags)):
        for r in rows:
            entries[r.article_id].append((kind, *dataclasses.astuple(r)))
    return {a.article_id: _digest(base, a.article_id, a.weekly, sorted(entries.get(a.article_id, ()), key=repr),
                                  sorted((pid, programs.get(pid, "")) for pid in uses.get(a.article_id, ())))
            for a in ds.articles if a.active}


def compute(ctx: AppContext, session: Session, planner: str | None = None, article_ids: list[str] | None = None,
            **param_overrides: Any) -> MrpResult:
    """The MRP of a perimeter.  Two levels of memory : the assembled answer of the perimeter, valid for the current
    data version ; underneath, one result **per article**, kept as long as what that article reads does not change
    (:func:`article_keys`).  After a write, only the articles it touches are computed again."""
    params = build_params(ctx, session, **{k: v for k, v in param_overrides.items() if v is not None})
    if not params.cutoff_passed:
        sups = ctx.table("ref_suppliers")
        if sups.get("cutoff_time") is not None and sups["cutoff_time"].astype(str).str.strip().any():
            passed = cutoff_passed(ctx.dataset().suppliers, tz=ctx.settings.timezone)
            if passed:
                params = params.copy_with(cutoff_passed=passed)
    key = _cache_key(ctx.sync_version(session), planner, article_ids, params)
    cached = ctx.result_get(key)
    if cached is not None:
        return cached
    t0 = time.perf_counter()
    ds = ctx.dataset(planner=planner, article_ids=article_ids, holidays=ctx.settings.holiday_dates)
    app_entries_into_dataset(ds, session, params)
    notes = apply_weekly_overrides(ds, session.scalars(select(ParamOverride).where(ParamOverride.scope == "article_week")).all())
    keys = article_keys(ds, params)
    known = {}
    for aid, k in keys.items():
        hit = ctx.cache_get("article:" + k)
        if hit is not None:
            known[aid] = hit
    result = run_mrp(ds, params, known=known)
    for aid, ar in result.articles.items():
        if aid not in known and aid in keys:
            ctx.cache_set("article:" + keys[aid], ar, size=article_size(ar))
    result.diagnostics.extend(notes)
    result.diagnostics.append(f"calcul {len(result.articles) - len(known)} article(s) sur {len(result.articles)} en "
                              f"{1000 * (time.perf_counter() - t0):.0f} ms")
    ctx.result_set(key, result)
    return result


# =============================================================================
# The two editable rows: adjustment cells and plan cells
# =============================================================================
def set_adjustment(session: Session, user: str, article_id: str, date: dt.date, expression: str | None,
                   note: str | None = None) -> AppAdjustment | None:
    """Create / update / delete the adjustment cell (article, day).

    ``expression`` None keeps the quantity (note-only change) ; blank or 0 deletes the cell.  Any
    date is accepted (a past date corrects the reference stock).  Does not commit."""
    row = session.scalars(select(AppAdjustment).where(AppAdjustment.article_id == article_id,
                                                      AppAdjustment.date == date)).first()
    if expression is None:
        if row is None:
            return None
        row.note, row.updated_by = note or "", user
        audit(session, user, "note", "adjustment", row.id, article_id, {"date": date.isoformat(), "note": row.note})
        return row
    blank = not expression.strip()
    qty = 0.0 if blank else evaluate(expression)
    if blank or abs(qty) < 1e-9:
        if row is not None:
            audit(session, user, "delete", "adjustment", row.id, article_id, {"date": date.isoformat()})
            session.delete(row)
        return None
    if row is None:
        row = AppAdjustment(article_id=article_id, date=date, qty=0.0)
        session.add(row)
    row.expression, row.qty, row.updated_by = expression.strip(), float(qty), user
    if note is not None:
        row.note = note
    audit(session, user, "upsert", "adjustment", row.id, article_id,
          {"date": date.isoformat(), "expression": row.expression, "qty": row.qty, "note": row.note})
    return row


def set_plan_cell(session: Session, user: str, article_id: str, supplier_id: str | None, date: dt.date,
                  expression: str | None, note: str | None = None) -> AppPlanCell | None:
    """Create / update / delete the plan cell (article, supplier, day).

    A typed quantity (0 included) is the planner's decision for that day ; blank removes the cell
    (back to the ERP) ; ``expression`` None keeps the quantity (note-only change).  Does not commit."""
    sid = supplier_id or ""
    row = session.scalars(select(AppPlanCell).where(AppPlanCell.article_id == article_id, AppPlanCell.supplier_id == sid,
                                                    AppPlanCell.date == date)).first()
    if expression is None:
        if row is None:
            return None
        row.note, row.updated_by = note or "", user
        audit(session, user, "note", "plan_cell", row.id, article_id, {"date": date.isoformat(), "supplier_id": sid, "note": row.note})
        return row
    if not expression.strip():
        if row is not None:
            audit(session, user, "delete", "plan_cell", row.id, article_id, {"date": date.isoformat(), "supplier_id": sid})
            session.delete(row)
        return None
    qty = float(evaluate(expression))
    if qty < 0:
        raise ValueError("une quantité planifiée ne peut pas être négative")
    if row is None:
        row = AppPlanCell(article_id=article_id, supplier_id=sid, date=date, qty=0.0)
        session.add(row)
    row.expression, row.qty, row.updated_by = expression.strip(), qty, user
    if note is not None:
        row.note = note
    audit(session, user, "upsert", "plan_cell", row.id, article_id,
          {"date": date.isoformat(), "supplier_id": sid, "expression": row.expression, "qty": qty, "note": row.note})
    return row


def toggle_flag(session: Session, user: str, article_id: str, supplier_id: str | None, date: dt.date, kind: str,
                qty: float = 0.0, note: str | None = None) -> AppCellFlag | None:
    """Set the flag when absent, remove it when present (one click = toggle).  Does not commit."""
    sid = supplier_id or ""
    row = session.scalars(select(AppCellFlag).where(AppCellFlag.kind == kind, AppCellFlag.article_id == article_id,
                                                    AppCellFlag.supplier_id == sid, AppCellFlag.date == date)).first()
    if row is not None:
        audit(session, user, "delete", kind, row.id, article_id, {"date": date.isoformat(), "supplier_id": sid})
        session.delete(row)
        return None
    row = AppCellFlag(kind=kind, article_id=article_id, supplier_id=sid, date=date, qty=float(qty), note=note or "",
                      updated_by=user)
    session.add(row)
    audit(session, user, "upsert", kind, row.id, article_id, {"date": date.isoformat(), "supplier_id": sid, "qty": qty})
    return row
