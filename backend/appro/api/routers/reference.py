"""Reference tables (managed in the application: CRUD, Excel template / import / export), engine
parameters and configuration."""
from __future__ import annotations

import dataclasses
import datetime as dt
import re
from typing import Any
from urllib.parse import quote

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ... import __version__
from ...data import reference
from ...data.schemas import REFERENCE_TABLES, SCHEDULE_DAYS, TABLES, normalise_hour, schedule_of
from ...data.store import REF_MODELS, AppAdjustment, ParamOverride, audit
from ...engine.models import DatasetError, EngineParams
from ...engine.runner import resolve_as_of, resolve_init_date
from ...services import actions, mrp_service, validation
from ...services import transports as T
from ...services.access import ROLES, Access
from ...services.context import AppContext
from .. import schemas as S
from ..deps import access_dep, ctx_dep, current_user, session_dep

router = APIRouter(prefix="/api", tags=["reference"])
WEEKDAYS_FR_SHORT = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

PARAM_DOCS: dict[str, tuple[str, list[str] | None]] = {
    "target_tolerance_pct": ("Tolérance sous la cible (%) : le CBN ne remonte à la cible que si le stock projeté passe sous (100 − n) % de la cible ; la quantité proposée vise 100 %", None),
    "lead_margin_days": ("Marge de délai (jours ouvrés) : la date limite de commande d'une livraison = livraison − (délai − marge) ; une livraison est tenable quand sa date limite est aujourd'hui ou plus tard ; 0 = délai strict", None),
    "stock_drift_pct": ("Seuil de dérive du stock ERP (%) : un écart ERP − projeté est significatif au-delà de n % du stock cible du jour", None),
    "stock_drift_min_packs": ("Écart minimal de dérive (UM) : un écart est significatif à partir de n unités de commande du fournisseur principal ; 0 = pas de minimum", None),
    "stock_drift_persist": ("Persistance de la dérive (snapshots) : un article dérive quand ses n derniers snapshots ERP dépassent le seuil avec le même signe ; 1 = dès la veille", None),
    "otd_weight_qty": ("OTD : poids (%) de la QUANTITÉ (100 si l'attendu du jour est reçu en entier dans le délai d'évaluation, sans excédent au-delà de la tolérance)", None),
    "otd_weight_punctuality": ("OTD : poids (%) de la PONCTUALITÉ (100 le jour exact, puis deux tranches, 0 au-delà)", None),
    "otd_weight_desadv": ("OTD : poids (%) du DESADV (part des BL de la période annoncés par un DESADV traité)", None),
    "otd_band1_days": ("PONCTUALITÉ : 1 à n jours ouvrés d'écart → score de la tranche 1", None),
    "otd_band1_score": ("PONCTUALITÉ : score (sur 100) de la tranche 1", None),
    "otd_band2_days": ("PONCTUALITÉ : jusqu'à n jours ouvrés d'écart → score de la tranche 2 ; au-delà 0 et le jour est non livré", None),
    "otd_band2_score": ("PONCTUALITÉ : score (sur 100) de la tranche 2", None),
    "abc_a_pct": ("Segmentation : classe A = les articles qui font les premiers n % de la valeur annuelle cumulée", None),
    "abc_b_pct": ("Segmentation : classe B jusqu'à n % de la valeur annuelle cumulée ; C au-delà", None),
    "xyz_x_cv": ("Segmentation : classe X = coefficient de variation de la consommation hebdomadaire inférieur à n", None),
    "xyz_y_cv": ("Segmentation : classe Y = coefficient de variation inférieur à n ; Z au-delà (ou sans consommation)", None),
    "segment_coverage_days": ("Segmentation : couverture cible suggérée (jours ouvrés) par segment, « AX:3,AY:5,… »", None),
    "segment_service_pct": ("Segmentation : objectif de service (%) par classe, « A:98,B:95,C:90 » (information)", None),
    "dock_slot_start": ("Camions : premier créneau de livraison de la journée (HH:MM)", None),
    "dock_slot_end": ("Camions : dernier créneau de livraison de la journée (HH:MM, inclus) ; un camion sans place y est posé et marqué « à vérifier »", None),
    "dock_slot_minutes": ("Camions : durée d'un créneau (minutes)", None),
    "dock_slot_capacity": ("Camions : nombre de camions qu'un quai reçoit en même temps sur un créneau", None),
    "horizon_days": ("Horizon de calcul après la date de référence (jours) : 52 semaines, fixé dans l'application", None),
    "history_weeks": ("Affichage : semaines montrées avant la semaine en cours (réglage par utilisateur)", None),
    "focus_weeks": ("Affichage : semaines détaillées jour par jour après la semaine en cours (réglage par utilisateur)", None),
}
#: rules fixed in the application (documented for the screens : the guide of the engine explains each one)
FIXED_RULES: list[tuple[str, str]] = [
    ("Unité de temps", "jours ouvrés pour la couverture, les seuils et le délai"),
    ("Besoin non servi", "perdu : le stock s'arrête à 0, le manque affiché est le cumul des jours sans stock"),
    ("Stock cible", "besoin des n prochains jours ouvrés de couverture ; pas de stock de sécurité ni de cycle de commande"),
    ("Propositions", "sur le jour de livraison standard du fournisseur précédant le besoin, regroupées ; cible pleine dès que la date limite est tenable ; plafonds du lien"),
    ("Hors jour standard ◇", "jour standard non tenable : proposition au premier jour ouvré tenable avant le besoin, sauf fournisseur à jours stricts"),
    ("Plancher !", "aucun jour tenable avant le besoin : proposition urgente du minimum qui évite la rupture, posée le jour du besoin (jour standard si jours stricts)"),
    ("À commander", "statut et carte du tableau de bord : date limite dans les 5 prochains jours ouvrés ; urgente quand elle est dépassée"),
    ("Horizon", "52 semaines, tableau et PDP compris"),
    ("Commandes comptées", "ordres fermes seulement (les prévisionnels EDI sont affichés, jamais comptés)"),
    ("Stock ERP", "snapshot physique de la veille (entrepôts configurés, 400 jours d'historique) comparé au stock projeté du même jour ; un stock projeté à 0 se compare sur le solde net ; le calage crée un ajustement signé daté du snapshot, jamais une modification du point zéro"),
]


@router.get("/config", response_model=S.ConfigOut)
def config(ctx: AppContext = Depends(ctx_dep), session: Session = Depends(session_dep), user: str = Depends(current_user),
           access: Access = Depends(access_dep)):
    params = mrp_service.build_params(ctx, session)
    ds = ctx.dataset()
    planners = sorted({a.planner for a in ds.articles if a.planner})
    mine = next((p for p in planners if access.name and p.upper() == access.name.upper()), None)
    as_of = resolve_as_of(ds, params)
    try:
        init_date = resolve_init_date(ds, as_of)
    except DatasetError as exc:   # the cockpit shows the data problem instead of a blank page
        raise HTTPException(422, str(exc))
    return S.ConfigOut(title=ctx.settings.app_title, data_source=ctx.source.describe(), as_of=as_of, init_date=init_date,
                       horizon_days=params.horizon_days, planners=planners,
                       default_planner=ctx.settings.default_planner or mine or (planners[0] if len(planners) == 1 else None),
                       user=user, version=__version__, reference_empty=not ds.articles, access=access.to_dict())


# ---------------------------------------------------------------- reference tables (CRUD)
def _check_stock_dates(session: Session, rows: list[dict], replace: bool) -> None:
    """``fct_stock`` carries the stock initialisation date, the point zero of the application: one single
    date for every article, never in the future (docs/regles_metier.md § 1)."""
    dates = {pd.Timestamp(r["snapshot_date"]).date() for r in rows if r.get("snapshot_date") not in (None, "")}
    if not replace:
        dates |= {d for d in session.scalars(select(REF_MODELS["fct_stock"].snapshot_date).distinct()).all() if d}
    if len(dates) > 1:
        raise HTTPException(422, "Le stock de référence doit porter une seule date d'initialisation pour tous les articles "
                            f"(trouvé : {', '.join(d.isoformat() for d in sorted(dates))}). Importer la table en mode "
                            "« remplacer » avec une date unique.")
    today = dt.date.today()
    if any(d > today for d in dates):
        raise HTTPException(422, f"La date d'initialisation du stock ne peut pas être postérieure à aujourd'hui ({today.isoformat()}).")


def _rebase_point_zero(session: Session, user: str, previous: dt.date) -> list[str]:
    """**Recalage du point zéro** : the reference stock has just been replaced by a stock counted at a **later** date.
    The adjustments dated up to that date corrected the old reference stock, and the engine adds every adjustment
    dated on or before the point zero to the reference stock : left in place they would be counted a second time
    in a stock that already holds them.  They are archived : deleted, each one written to the audit journal with its
    values.  Returns the lines of the import report."""
    session.flush()
    new = session.scalar(select(func.max(REF_MODELS["fct_stock"].snapshot_date)))
    if new is None or new <= previous:
        return []
    rows = session.scalars(select(AppAdjustment).where(AppAdjustment.date <= new).order_by(AppAdjustment.article_id, AppAdjustment.date)).all()
    for r in rows:
        audit(session, user, "archive", "adjustment", r.id, r.article_id,
              {"date": r.date.isoformat(), "expression": r.expression, "qty": r.qty, "note": r.note,
               "reason": f"recalage du point zéro du {previous.isoformat()} au {new.isoformat()}"})
        session.delete(r)
    return [f"Point zéro recalé du {previous:%d/%m/%Y} au {new:%d/%m/%Y} : {len(rows)} ajustement(s) daté(s) jusqu'au {new:%d/%m/%Y} "
            "archivé(s) dans le journal (le stock chargé les intègre déjà). Le tableau, la fiche article et la feuille PDP repartent de cette date."]


def _check_rows(session: Session, name: str, rows: list[dict], replace: bool) -> None:
    """Business validations beyond the column types (services/validation.py)."""
    try:
        if name == "ref_article_suppliers":
            sups = {r["supplier_id"]: r for r in reference.rows_out(session, "ref_suppliers")}
            for sid, hours in schedule_of(reference.rows_out(session, "ref_delivery_schedule")).items():
                if sid in sups:
                    sups[sid]["delivery_weekdays"] = ",".join(str(d) for d in sorted(hours))
            validation.check_links(rows, sups)
        elif name == "ref_delivery_schedule":
            known = {r["supplier_id"] for r in reference.rows_out(session, "ref_suppliers")}
            for r in rows:
                if r.get("supplier_id") not in known:
                    raise ValueError(f"heures de livraison : fournisseur inconnu « {r.get('supplier_id') or '(vide)'} »")
                for d in SCHEDULE_DAYS:
                    r[d] = normalise_hour(r.get(d))
                if not any(r[d] for d in SCHEDULE_DAYS):
                    raise ValueError(f"{r['supplier_id']} : aucune heure sur la semaine ; supprimez la ligne pour « livre du lundi au vendredi, sans heure »")
        elif name == "ref_consumption_terms":
            validation.check_terms(session, rows, replace=replace)
        elif name == "ref_closed_orders":
            for r in rows:
                ref = str(r.get("purch_id") or "").strip()
                if ref.upper().startswith("CO-"):
                    raise ValueError(f"{ref} : une commande ouverte (CO-…) compte déjà, seule une commande fermée (PO) se déclare")
                if not (len(ref) == 6 and ref.isdigit()):
                    raise ValueError(f"{ref or '(vide)'} : un numéro de PO compte six chiffres (exemple 024596)")
                r["purch_id"] = ref
        elif name == "ref_packaging":
            known = {r["article_id"] for r in reference.rows_out(session, "ref_articles")}
            for r in rows:
                r["article_id"] = str(r.get("article_id") or "").strip()
                r["packaging_code"] = str(r.get("packaging_code") or "").strip()
                r["packaging_name"] = str(r.get("packaging_name") or "").strip()
                if r["article_id"] not in known:
                    raise ValueError(f"emballage {r['packaging_code'] or '(sans code)'} : article inconnu « {r['article_id'] or '(vide)'} »")
                w = r.get("unit_weight_kg")
                if w not in (None, "") and float(w) < 0:
                    raise ValueError(f"emballage {r['packaging_code']} : le poids unitaire ne peut pas être négatif")
        elif name == "ref_carriers":
            for r in rows:
                r["name"] = str(r.get("name") or "").strip()
                bad = [e for e in T.split_emails(str(r.get("contacts") or "")) if "@" not in e]
                if bad:
                    raise ValueError(f"{r['name']} : contact(s) invalide(s) : {', '.join(bad)}")
        elif name == "ref_suppliers":
            carriers = {str(c.get("name") or "").strip().lower(): str(c.get("name") or "").strip() for c in reference.rows_out(session, "ref_carriers") if bool(c.get("active", True))}
            fixed = {m.lower(): m for m in T.FIXED_MODES}
            for r in rows:
                mode = str(r.get("transport_mode") or "").strip()
                if not mode:
                    r["transport_mode"] = T.MODE_SUPPLIER
                elif mode.lower() in fixed:
                    r["transport_mode"] = fixed[mode.lower()]
                elif mode.lower() in carriers:
                    r["transport_mode"] = carriers[mode.lower()]
                else:
                    raise ValueError(f"{r.get('supplier_id')} : mode transport « {mode} » inconnu (Fournisseur, MAF Hambach, Messagerie ou un transporteur actif de la table Transporteurs)")
                lead = r.get("lead_time_days")
                if lead not in (None, "") and float(lead) < 1:
                    raise ValueError(f"{r.get('supplier_id')} : le délai doit être d'au moins 1 jour ouvré")
                cutoff = str(r.get("cutoff_time") or "").strip()
                if cutoff and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", cutoff):
                    raise ValueError(f"{r.get('supplier_id')} : heure limite « {cutoff} » attendue au format HH:MM")
                if cutoff:
                    r["cutoff_time"] = f"{int(cutoff.split(':')[0]):02d}:{cutoff.split(':')[1]}"
        elif name == "ref_calendars":
            validation.check_calendars(rows, {r["supplier_id"] for r in reference.rows_out(session, "ref_suppliers")})
    except ValueError as exc:
        raise HTTPException(422, str(exc))


def _schema(name: str):
    if name not in REFERENCE_TABLES:
        raise HTTPException(404, f"Table inconnue : {name}. Tables : {', '.join(REFERENCE_TABLES)}")
    return TABLES[name]


@router.get("/reference/tables", response_model=list[S.RefTableInfo])
def tables(session: Session = Depends(session_dep)):
    out = []
    for name in REFERENCE_TABLES:
        t = TABLES[name]
        n = int(session.scalar(select(func.count()).select_from(REF_MODELS[name])) or 0)
        out.append(S.RefTableInfo(name=name, label=t.label, description=t.description, key=list(t.key), rows=n,
                                  columns=[S.RefColumn(name=c.name, label=c.label, type=c.type, key=c.name in t.key,
                                                       required=c.required or c.name in t.key, description=c.description)
                                           for c in t.columns]))
    return out


@router.get("/reference/{name}/rows")
def rows(name: str, planner: str | None = None, ctx: AppContext = Depends(ctx_dep), session: Session = Depends(session_dep)):
    """Rows of one reference table ; ``planner`` keeps what concerns that planner's articles (the
    articles themselves, their supplier links, bills of material and stock, the suppliers and the
    programmes they reach) ; planners and delegations are never filtered.  Articles, suppliers and
    programmes carry **query columns** computed from the other tables (never stored, never
    imported) : see :func:`query_columns`."""
    _schema(name)
    out = reference.rows_out(session, name)
    if planner and name not in ("ref_planners", "ref_delegations"):
        want = planner.upper()
        ids = {r["article_id"] for r in reference.rows_out(session, "ref_articles") if str(r.get("planner") or "").upper() == want}
        if name == "ref_articles":
            out = [r for r in out if str(r.get("planner") or "").upper() == want]
        elif name in ("ref_article_suppliers", "ref_bom", "ref_packaging", "fct_stock"):
            out = [r for r in out if r.get("article_id") in ids]
        elif name in ("ref_suppliers", "ref_delivery_schedule"):
            sids = {r["supplier_id"] for r in reference.rows_out(session, "ref_article_suppliers") if r.get("article_id") in ids}
            out = [r for r in out if r.get("supplier_id") in sids]
        elif name == "ref_programs":
            pids = {r["program_id"] for r in reference.rows_out(session, "ref_bom") if r.get("article_id") in ids}
            out = [r for r in out if r.get("program_id") in pids]
    query_columns(ctx, session, name, out)
    return out


def query_columns(ctx: AppContext, session: Session, name: str, out: list[dict]) -> None:
    """Add the computed columns of the Référentiel tables (in place) :

    * articles : ``programs`` (names of the programmes whose bill of material uses the article),
      ``program_count``, ``supplier_count`` (active article ↔ supplier rules) ;
    * suppliers : ``articles`` (ids of the articles with an active rule for the supplier), ``article_count``,
      ``planners`` (the planners of those articles, comma separated), ``has_schedule`` / ``schedule`` (a row in the
      Heures de livraison table and its hours in words, « Lun 08:00 · Mer 13:30 ») ;
    * programmes : ``article_count`` (components of the bill of material), ``has_plan`` (a quantity
      planned from the current week on, PDP ERP or active version) ;
    * closed orders (PO) : ``receipt_count``, ``receipt_qty``, ``last_receipt``, ``receipt_suppliers``,
      ``receipt_articles`` (the ERP receipts carrying that PO number, journals in transit excluded)."""
    if name == "ref_articles":
        names = {p["program_id"]: str(p.get("name") or p["program_id"]) for p in reference.rows_out(session, "ref_programs")}
        progs: dict[str, set[str]] = {}
        for b in reference.rows_out(session, "ref_bom"):
            progs.setdefault(b["article_id"], set()).add(names.get(b["program_id"], str(b["program_id"])))
        sups: dict[str, int] = {}
        for lk in reference.rows_out(session, "ref_article_suppliers"):
            if lk.get("active", True):
                sups[lk["article_id"]] = sups.get(lk["article_id"], 0) + 1
        for r in out:
            found = sorted(progs.get(r["article_id"], ()), key=str.lower)
            r["programs"], r["program_count"], r["supplier_count"] = ", ".join(found), len(found), sups.get(r["article_id"], 0)
    elif name == "ref_suppliers":
        arts: dict[str, set[str]] = {}
        for lk in reference.rows_out(session, "ref_article_suppliers"):
            if lk.get("active", True):
                arts.setdefault(lk["supplier_id"], set()).add(str(lk["article_id"]))
        owner = {str(a["article_id"]): str(a.get("planner") or "").strip().upper() for a in reference.rows_out(session, "ref_articles")}
        schedule = schedule_of(reference.rows_out(session, "ref_delivery_schedule"))
        for r in out:
            found = sorted(arts.get(r["supplier_id"], ()))
            r["articles"], r["article_count"] = ", ".join(found), len(found)
            r["planners"] = ", ".join(sorted({owner[a] for a in found if owner.get(a)}))
            hours = schedule.get(r["supplier_id"])
            r["has_schedule"], r["schedule"] = hours is not None, " · ".join(f"{WEEKDAYS_FR_SHORT[d - 1]} {h}" for d, h in sorted((hours or {}).items()))
    elif name == "ref_closed_orders":
        # receipts of the ERP carrying that PO number : count, quantity, last date, suppliers and articles
        rec = ctx.table("fct_receipts")
        rec = rec[rec["purch_id"].astype(str).str.strip().isin({str(r["purch_id"]).strip() for r in out})] if len(rec) else rec
        by_po: dict[str, dict] = {}
        for x in rec.to_dict("records"):
            key = str(x["purch_id"]).strip()
            d = by_po.setdefault(key, {"n": 0, "qty": 0.0, "last": None, "sup": set(), "art": set()})
            if "transit" in str(x.get("status") or "").lower():
                continue
            d["n"] += 1
            d["qty"] += float(x["qty"] or 0.0)
            day = x.get("receipt_date")
            d["last"] = max(d["last"], day) if d["last"] and day else (day or d["last"])
            if x.get("supplier_id"):
                d["sup"].add(str(x["supplier_id"]))
            d["art"].add(str(x["article_id"]))
        for r in out:
            d = by_po.get(str(r["purch_id"]).strip())
            r["receipt_count"] = d["n"] if d else 0
            r["receipt_qty"] = d["qty"] if d else 0.0
            r["last_receipt"] = (d["last"].isoformat() if hasattr(d["last"], "isoformat") else str(d["last"])) if d and d["last"] else None
            r["receipt_suppliers"] = ", ".join(sorted(d["sup"])) if d else ""
            r["receipt_articles"] = ", ".join(sorted(d["art"])) if d else ""
    elif name == "ref_programs":
        from .pdp import _sheet_frame
        counts: dict[str, int] = {}
        for b in reference.rows_out(session, "ref_bom"):
            counts[b["program_id"]] = counts.get(b["program_id"], 0) + 1
        ds, _as_of, monday = _sheet_frame(ctx, session)
        planned = {p.program_id for p in ds.pdp if p.qty > 0 and p.week_start >= monday}
        for r in out:
            r["article_count"], r["has_plan"] = counts.get(r["program_id"], 0), r["program_id"] in planned


@router.put("/reference/{name}/rows")
def upsert_row(name: str, body: S.RefRowIn, request: Request, response: Response, ctx: AppContext = Depends(ctx_dep),
               session: Session = Depends(session_dep), user: str = Depends(current_user), access: Access = Depends(access_dep)):
    t = _schema(name)
    access.require_row(name, body.values)
    if name == "ref_planners" and str(body.values.get("role", "")).lower() not in ROLES:
        raise HTTPException(422, f"Rôle inconnu : {body.values.get('role')} (attendu : {', '.join(ROLES)})")
    if name == "fct_stock":
        _check_stock_dates(session, [body.values], replace=False)
    _check_rows(session, name, [body.values], replace=False)
    rec = actions.Recorder(session, user, actions.group_of(request))
    try:
        out = reference.upsert_row(session, name, body.values, user, rec, expected_updated_at=body.expected_updated_at)
    except reference.StaleRowError as exc:
        raise HTTPException(409, str(exc))
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, f"Ligne invalide : {exc}")
    rec.done("reference", f"{t.label} : {' | '.join(str(out[k]) for k in t.key)}", out.get("article_id") if "article_id" in out else None,
             response, group_label=f"{t.label} : {{n}} lignes")
    ctx.commit(session)
    return out


@router.post("/reference/{name}/delete", status_code=204)
def delete_row(name: str, body: S.RefKeyIn, request: Request, response: Response, ctx: AppContext = Depends(ctx_dep),
               session: Session = Depends(session_dep), user: str = Depends(current_user), access: Access = Depends(access_dep)):
    t = _schema(name)
    access.require_row(name, body.key)
    rec = actions.Recorder(session, user, actions.group_of(request))
    try:
        found = reference.delete_row(session, name, body.key, user, rec)
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, f"Clé invalide : {exc}")
    if not found:
        raise HTTPException(404, "Ligne inconnue")
    rec.done("reference", f"{t.label} : suppression de {' | '.join(str(body.key.get(k, '')) for k in t.key)}",
             str(body.key["article_id"]) if body.key.get("article_id") else None, response, group_label=f"{t.label} : {{n}} lignes supprimées")
    ctx.commit(session)


@router.get("/reference/{name}/template.xlsx")
def template(name: str, filled: bool = False, session: Session = Depends(session_dep)):
    """Minimal Excel template of the table (``filled=true``: with the current content, for an export)."""
    t = _schema(name)
    content = reference.template_workbook(name, reference.rows_out(session, name) if filled else None)
    fn = f"{'export' if filled else 'modele'}_{name}_{dt.date.today().isoformat()}.xlsx"
    return Response(content, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{fn}"',
                                                       "X-Table-Label": quote(t.label)})     # header values are ASCII


@router.post("/reference/{name}/import", response_model=S.ImportReport, status_code=201)
async def import_table(name: str, response: Response, file: UploadFile = File(...), mode: str = Form("replace"),
                       ctx: AppContext = Depends(ctx_dep), session: Session = Depends(session_dep),
                       user: str = Depends(current_user), access: Access = Depends(access_dep)):
    """Load an Excel file built on the template.  ``mode`` = ``replace`` (the table is replaced, **not
    undoable**) or ``merge`` (rows are created / updated by key, one undoable action)."""
    t = _schema(name)
    access.require_table(name)
    content = await file.read()
    if not content:
        raise HTTPException(422, "Fichier vide")
    try:
        df, notes = reference.parse_workbook(name, content)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(422, f"Classeur illisible : {exc}")
    if mode not in ("replace", "merge"):
        raise HTTPException(422, "mode : replace ou merge")
    if df.empty and mode == "replace":
        raise HTTPException(422, "Aucune ligne dans le fichier : la table n'a pas été vidée")
    if name == "fct_stock":
        _check_stock_dates(session, df.to_dict("records"), replace=(mode == "replace"))
    _check_rows(session, name, df.to_dict("records"), replace=(mode == "replace"))
    rec = actions.Recorder(session, user)
    ignored = len(notes)
    previous_zero = session.scalar(select(func.max(REF_MODELS["fct_stock"].snapshot_date))) if name == "fct_stock" and mode == "replace" else None
    try:
        n = reference.replace_all(session, name, df, user) if mode == "replace" else reference.merge_all(session, name, df, user, rec)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, f"Ligne invalide : {exc}")
    if previous_zero is not None:
        notes = _rebase_point_zero(session, user, previous_zero) + notes      # first : the screen shows the first notes
    audit(session, user, "import", name, file.filename or "", None, {"rows": n, "mode": mode})
    if mode == "replace":
        actions.record_fixed(session, user, "import", f"{t.label} : table remplacée par un fichier ({n} lignes)", response=response)
    else:
        rec.done("import", f"{t.label} : import par fusion ({n} lignes)", None, response)
    ctx.commit(session)
    return S.ImportReport(created=n, ignored=ignored, notes=notes)


# --- typed views used by the screens
@router.get("/reference/articles", response_model=list[S.ArticleRef])
def articles(planner: str | None = None, ctx: AppContext = Depends(ctx_dep)):
    ds = ctx.dataset(planner=planner)
    return [S.ArticleRef(**{k: getattr(a, k) for k in S.ArticleRef.model_fields}) for a in ds.articles]


@router.get("/reference/links", response_model=list[S.LinkRef])
def links(article_id: str | None = None, supplier_id: str | None = None, ctx: AppContext = Depends(ctx_dep)):
    ds = ctx.dataset(article_ids=[article_id] if article_id else None)
    names = {s.supplier_id: s.name for s in ds.suppliers}
    sups = {s.supplier_id: s for s in ds.suppliers}
    out = [S.LinkRef(article_id=l.article_id, supplier_id=l.supplier_id, supplier_name=names.get(l.supplier_id, ""),
                     moq=l.moq, pack_qty=l.pack_qty, lead_time_days=l.lead_time(sups), lead_time_override=l.lead_time_days,
                     quota_pct=l.quota_pct, priority=l.priority, active=l.active, max_qty_per_delivery=l.max_qty_per_delivery,
                     max_qty_per_week=l.max_qty_per_week) for l in ds.links]
    return [l for l in out if not supplier_id or l.supplier_id == supplier_id]


@router.get("/reference/consumption-sources")
def consumption_sources(article_id: str, session: Session = Depends(session_dep)):
    """Articles eligible as consumption sources of ``article_id`` (derived consumption)."""
    return validation.eligible_sources(session, article_id)


@router.get("/reference/suppliers", response_model=list[S.SupplierRef])
def suppliers_list(ctx: AppContext = Depends(ctx_dep)):
    df = ctx.table("ref_suppliers")
    schedule = schedule_of(ctx.table("ref_delivery_schedule").to_dict("records"))
    return [S.SupplierRef(supplier_id=r["supplier_id"], name=r["name"], address=str(r.get("address") or ""), contact=r["contact"],
                          delivery_weekdays=",".join(str(d) for d in sorted(schedule[r["supplier_id"]])) if r["supplier_id"] in schedule else "1,2,3,4,5",
                          delivery_hours=[schedule.get(r["supplier_id"], {}).get(i, "") for i in range(1, 6)],
                          lead_time_days=int(r["lead_time_days"]) if int(r["lead_time_days"] or 0) > 0 else 5,
                          active=bool(r["active"])) for r in df.to_dict("records")]


@router.get("/reference/programs", response_model=list[S.ProgramRef])
def programs(ctx: AppContext = Depends(ctx_dep)):
    df = ctx.table("ref_programs")
    counts = ctx.table("ref_bom").groupby("program_id").size().to_dict()
    return [S.ProgramRef(program_id=r["program_id"], name=r["name"], family=r["family"], active=bool(r["active"]),
                         components=int(counts.get(r["program_id"], 0))) for r in df.to_dict("records")]


@router.get("/reference/perimeter", response_model=S.PerimeterOut)
def perimeter(planner: str | None = None, ctx: AppContext = Depends(ctx_dep)):
    """The programmes and suppliers of the articles of one planner (all articles without planner):
    the choices offered by the filters of the supply table."""
    arts = ctx.table("ref_articles")
    if planner:
        arts = arts[arts["planner"].astype(str).str.upper() == planner.upper()]
    ids = set(arts["article_id"])
    bom = ctx.table("ref_bom")
    prog_ids = set(bom[bom["article_id"].isin(ids)]["program_id"])
    programs = ctx.table("ref_programs")
    programs = programs[programs["program_id"].isin(prog_ids)].sort_values("name")
    links = ctx.table("ref_article_suppliers")
    sup_ids = set(links[links["article_id"].isin(ids)]["supplier_id"])
    suppliers = ctx.table("ref_suppliers")
    suppliers = suppliers[suppliers["supplier_id"].isin(sup_ids)].sort_values("name")
    return S.PerimeterOut(
        planner=planner, articles=len(ids),
        programs=[S.PerimeterItem(id=str(r["program_id"]), name=str(r["name"] or "")) for r in programs.to_dict("records")],
        suppliers=[S.PerimeterItem(id=str(r["supplier_id"]), name=str(r["name"] or "")) for r in suppliers.to_dict("records")])


@router.post("/reference/refresh")
def refresh(ctx: AppContext = Depends(ctx_dep), access: Access = Depends(access_dep)):
    access.require_write()
    ctx.source.refresh()
    ctx.bump()
    return {"status": "ok", "source": ctx.source.describe()}


# ---------------------------------------------------------------- parameters
@router.get("/params/fixed")
def params_fixed():
    """The rules fixed in the application, for the Paramètres screen."""
    return [{"label": k, "value": v} for k, v in FIXED_RULES]


@router.get("/params/schema", response_model=list[S.ParamDoc])
def params_schema():
    defaults = EngineParams()
    out = []
    for f in dataclasses.fields(EngineParams):
        if f.name not in mrp_service.EDITABLE_GLOBAL_FIELDS:
            continue
        doc, options = PARAM_DOCS.get(f.name, (f.name, None))
        val = getattr(defaults, f.name)
        typ = "bool" if isinstance(val, bool) else "int" if isinstance(val, int) else "float" if isinstance(val, float) else "list" if isinstance(val, tuple) else "str"
        if val is None:
            typ = "int?"
        out.append(S.ParamDoc(field=f.name, default=list(val) if isinstance(val, tuple) else val, type=typ,
                              description=doc, options=options))
    return out


@router.get("/params/effective")
def params_effective(ctx: AppContext = Depends(ctx_dep), session: Session = Depends(session_dep)):
    p = mrp_service.build_params(ctx, session)
    return {k: (v.isoformat() if isinstance(v, dt.date) else list(v) if isinstance(v, tuple) else v)
            for k, v in dataclasses.asdict(p).items()}


@router.get("/params/overrides", response_model=list[S.ParamOverrideOut])
def list_overrides(scope: str | None = None, key1: str | None = None, session: Session = Depends(session_dep)):
    q = select(ParamOverride).order_by(ParamOverride.scope, ParamOverride.key1, ParamOverride.field)
    if scope:
        q = q.where(ParamOverride.scope == scope)
    if key1:
        q = q.where(ParamOverride.key1 == key1)
    return session.scalars(q).all()


def _check_override(scope: str, key2: str, field: str, value: Any) -> None:
    allowed = {"global": set(mrp_service.EDITABLE_GLOBAL_FIELDS), "article_week": set(mrp_service.ARTICLE_WEEK_FIELDS)}[scope]
    if scope == "article_week" and not re.fullmatch(r"\d{4}-W\d{2}", key2 or ""):
        raise HTTPException(422, "key2 doit être une semaine ISO, ex. 2026-W40")
    if field not in allowed:
        raise HTTPException(422, f"Champ non paramétrable pour {scope} : {field}. Autorisés : {sorted(allowed)}")
    if scope == "global":
        try:
            mrp_service._coerce_param(field, value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, f"Valeur invalide : {exc}")
    elif value is not None and value != "":
        try:
            mrp_service.ARTICLE_WEEK_FIELDS[field](value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, f"Valeur invalide pour {field} : {exc}")


def _write_override(session: Session, user: str, scope: str, key1: str, key2: str, field: str,
                    value: Any, rec: actions.Recorder | None = None) -> ParamOverride | None:
    """Upsert one override ; ``None`` / empty value for an article week deletes it (back to the article value)."""
    if rec is not None:
        rec.before("param_override", {"scope": scope, "key1": key1, "key2": key2, "field": field})
    row = session.scalars(select(ParamOverride).where(ParamOverride.scope == scope, ParamOverride.key1 == key1,
                                                      ParamOverride.key2 == key2, ParamOverride.field == field)).first()
    if scope == "article_week" and (value is None or value == ""):
        if row is not None:
            audit(session, user, "delete_param", "param_override", row.id, key1, {"field": field, "week": key2})
            session.delete(row)
        return None
    text = "" if value is None else str(value)
    if row is None:
        row = ParamOverride(scope=scope, key1=key1, key2=key2, field=field, value=text, updated_by=user)
        session.add(row)
    else:
        row.value, row.updated_by = text, user
    audit(session, user, "set_param", "param_override", f"{scope}/{key1}/{key2}/{field}",
          key1 if scope == "article_week" else None, {"value": text})
    return row


def _authorize_override(access: Access, scope: str, key1: str) -> None:
    if scope == "global":
        access.require_params()
    else:
        access.require_article_params(key1)


@router.put("/params/overrides", response_model=S.ParamOverrideOut | None)
def upsert_override(body: S.ParamOverrideIn, request: Request, response: Response, ctx: AppContext = Depends(ctx_dep),
                    session: Session = Depends(session_dep), user: str = Depends(current_user), access: Access = Depends(access_dep)):
    _authorize_override(access, body.scope, body.key1)
    _check_override(body.scope, body.key2, body.field, body.value)
    rec = actions.Recorder(session, user, actions.group_of(request))
    row = _write_override(session, user, body.scope, body.key1, body.key2, body.field, body.value, rec)
    shown = "vide" if body.value in (None, "") else str(body.value)
    rec.done("param", f"Règle {body.field} : {shown}" if body.scope == "global" else f"Paramètre {body.field} {body.key1} · {body.key2} : {shown}",
             body.key1 if body.scope == "article_week" else None, response, group_label="Paramètres : {n} valeurs")
    ctx.commit(session)
    return row


@router.put("/params/overrides/batch", response_model=list[S.ParamOverrideOut])
def upsert_overrides(body: S.ParamOverrideBatchIn, request: Request, response: Response, ctx: AppContext = Depends(ctx_dep),
                     session: Session = Depends(session_dep), user: str = Depends(current_user), access: Access = Depends(access_dep)):
    """Several weekly values of one article in one transaction (paste / fill of the weekly grid) ;
    an empty value restores the article value for that week."""
    _authorize_override(access, body.scope, body.key1)
    for it in body.items:
        _check_override(body.scope, it.key2, it.field, it.value)
    from sqlalchemy.exc import IntegrityError
    for attempt in range(2):     # two clients writing the same week at once: the second pass finds the rows
        out = []
        rec = actions.Recorder(session, user, actions.group_of(request))
        try:
            for it in body.items:
                row = _write_override(session, user, body.scope, body.key1, it.key2, it.field, it.value, rec)
                if row is not None:
                    out.append(row)
            rec.done("param", f"Paramètres {body.key1} : {len(body.items)} valeurs" if body.scope == "article_week"
                     else f"Règles : {len(body.items)} valeurs", body.key1 if body.scope == "article_week" else None, response,
                     group_label="Paramètres : {n} valeurs")
            ctx.commit(session)
            break
        except IntegrityError:
            session.rollback()
            if attempt:
                raise
    return out


@router.delete("/params/overrides", status_code=204)
def reset_overrides(scope: str, response: Response, key1: str = "", ctx: AppContext = Depends(ctx_dep),
                    session: Session = Depends(session_dep), user: str = Depends(current_user), access: Access = Depends(access_dep)):
    """Remove every override of a scope / key (all the weekly values of an article, or all the global rules)."""
    if scope not in ("global", "article_week"):
        raise HTTPException(422, "scope : global ou article_week")
    _authorize_override(access, scope, key1)
    rows = session.scalars(select(ParamOverride).where(ParamOverride.scope == scope, ParamOverride.key1 == key1)).all()
    rec = actions.Recorder(session, user)
    for row in rows:
        rec.before("param_override", {"scope": row.scope, "key1": row.key1, "key2": row.key2, "field": row.field})
        session.delete(row)
    audit(session, user, "reset_params", "param_override", f"{scope}/{key1}", key1 or None, {"rows": len(rows)})
    rec.done("param", f"Paramètres {key1} : retour aux valeurs de l'article ({len(rows)} valeurs)" if scope == "article_week"
             else f"Règles : retour aux valeurs par défaut ({len(rows)} valeurs)", key1 or None, response)
    ctx.commit(session)


@router.delete("/params/overrides/{override_id}", status_code=204)
def delete_override(override_id: str, response: Response, ctx: AppContext = Depends(ctx_dep), session: Session = Depends(session_dep),
                    user: str = Depends(current_user), access: Access = Depends(access_dep)):
    row = session.get(ParamOverride, override_id)
    if row is None:
        raise HTTPException(404, "Paramètre inconnu")
    _authorize_override(access, row.scope, row.key1)     # never more rights than the PUT of the same value
    rec = actions.Recorder(session, user)
    rec.before("param_override", {"scope": row.scope, "key1": row.key1, "key2": row.key2, "field": row.field})
    audit(session, user, "delete_param", "param_override", row.id, None, {"field": row.field})
    session.delete(row)
    rec.done("param", f"Paramètre {row.field}" + (f" {row.key1} · {row.key2}" if row.scope == "article_week" else "") + " : retiré",
             row.key1 if row.scope == "article_week" else None, response)
    ctx.commit(session)
