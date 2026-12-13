"""Pydantic models exchanged with the frontend."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ------------------------------------------------------------------ reference
class ArticleRef(ORM):
    article_id: str
    designation: str
    unit: str
    family: str = ""
    planner: str = ""
    coverage_target_days: int
    alert_red_days: int
    alert_yellow_days: int
    overstock_days: int
    demand_days: int = 5
    sourcing_policy: str = "quota"
    consumption_source: str = "erp"
    derived_terms: list[dict[str, Any]] = Field(default_factory=list)
    active: bool = True


class LinkRef(ORM):
    article_id: str
    supplier_id: str
    supplier_name: str = ""
    moq: float
    pack_qty: float
    lead_time_days: int                    # effective lead time (link value, else the supplier's)
    lead_time_override: int | None = None  # the link's own value, None = inherited
    quota_pct: float
    priority: int
    active: bool = True
    max_qty_per_delivery: float | None = None
    max_qty_per_week: float | None = None
    delivery_weekdays: str = "1,2,3,4,5"   # delivery weekdays of the supplier (ISO, comma separated ; the protocol's days)


class SupplierRef(ORM):
    supplier_id: str
    name: str = ""
    address: str = ""
    contact: str = ""
    delivery_weekdays: str = "1,2,3,4,5"          # the days with an hour in the Heures de livraison table (every weekday without a row)
    delivery_hours: list[str] = Field(default_factory=lambda: ["", "", "", "", ""])   # Monday → Friday, « HH:MM » or ""
    lead_time_days: int = 5
    active: bool = True
    transport_contact: str = ""
    docks: str = "B15"


class SupplierArticleRow(BaseModel):
    """One article supplied by a supplier (supplier page) : rule of the link and current situation."""

    article_id: str
    designation: str = ""
    unit: str = ""
    planner: str = ""
    active: bool = True
    moq: float
    pack_qty: float
    lead_time_days: int
    lead_time_override: int | None = None
    quota_pct: float
    priority: int
    max_qty_per_delivery: float | None = None
    max_qty_per_week: float | None = None
    supplier_count: int = 1
    coverage_plan_days: float | None = None
    stock_at_date: float | None = None
    severity: str | None = None
    first_stockout_plan: str | None = None
    backlog_qty: float = 0.0
    open_firm_qty: float = 0.0
    planned_qty: float = 0.0
    proposal_count: int = 0
    urgent_count: int = 0


class SupplierDetail(BaseModel):
    supplier: SupplierRef
    as_of: dt.date
    kpis: dict[str, Any]
    articles: list[SupplierArticleRow]
    late: list["BacklogRow"]
    in_transit: list["DesadvRow"]
    to_process: list["DesadvRow"]
    to_validate: list["PendingRow"]
    to_order: list["ProposalOut"]
    upcoming: list["OrderRow"]


class ProgramRef(ORM):
    program_id: str
    name: str
    family: str = ""
    active: bool = True
    components: int = 0


class RefColumn(BaseModel):
    name: str
    label: str
    type: str
    key: bool
    required: bool
    description: str = ""


class RefTableInfo(BaseModel):
    name: str
    label: str
    description: str
    key: list[str]
    columns: list[RefColumn]
    rows: int


class RefRowIn(BaseModel):
    values: dict[str, Any]
    #: ``updated_at`` of the row as the screen loaded it : the write is refused (409) when someone else saved the
    #: row since (optimistic lock) ; omitted = no check (imports, scripts)
    expected_updated_at: dt.datetime | None = None


class RefKeyIn(BaseModel):
    key: dict[str, Any]


# ------------------------------------------------------------------ engine outputs
class AlertOut(BaseModel):
    article_id: str
    designation: str = ""
    alert_type: str
    severity: Literal["critical", "warning", "info"]
    scope: str
    message: str
    date: dt.date | None = None
    value: float | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ProposalOut(BaseModel):
    proposal_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    supplier_id: str | None
    supplier_name: str = ""
    delivery_date: dt.date
    order_date: dt.date
    qty: float
    net_requirement: float
    reason: str
    urgent: bool
    lead_time_days: int
    moq: float
    pack_qty: float
    projected_stock_before: float
    projected_stock_after: float
    ignored: bool = False          # refused by a click : listed in the ordering flow, out of the calculations
    floor: bool = False            # urgent proposal limited to the quantity that avoids a shortage
    capped: bool = False           # truncated by a delivery / weekly cap of the supplier link
    off_standard: bool = False     # « hors jour standard » (◇) : a tenable working day instead of the standard delivery day


class OrderInfoOut(BaseModel):
    order_id: str
    supplier_id: str | None
    order_type: str
    expected_date: dt.date
    qty_ordered: float
    qty_open: float
    ref: str = ""
    ignored: bool = False
    transports: list[str] = Field(default_factory=list)
    expected_time: str = ""      # ERP delivery hour (« HH:MM », empty when the extraction has none)


class DesadvInfoOut(BaseModel):
    """One despatch advice line of the supplier: shown in the Reçu row while not received."""

    desadv_id: str
    packing_slip: str
    issue_date: dt.date
    qty: float
    state: str
    final_processing: str
    processed: bool
    received: bool
    hidden: bool
    purch_id: str = ""
    journaled: bool = False
    source: str = "desadv"   # desadv | journal (arrival journal not validated : « En transit »)


class SeriesOut(BaseModel):
    key: str
    label: str
    values: list[float]


class ReceiptInfoOut(BaseModel):
    """One ERP receipt line: delivery note (BL) for the tooltips of the Reçu row ; empty = manual receipt."""

    receipt_id: str
    receipt_date: dt.date
    qty: float
    packing_slip: str
    purch_id: str
    processed: bool
    status: str = ""
    booked: bool = False
    order_kind: str = "co"     # co / po


class LaneOut(BaseModel):
    """One supplier of the article: its own Ferme / Prévisionnel / Reçu / Plan rows."""

    supplier_id: str | None
    name: str
    linked: bool = True          # False : no active link, the lane only carries typed plan cells
    series: list[SeriesOut]
    plan_typed: list[bool]
    orders_ignored: list[bool] = Field(default_factory=list)
    desadv_ko: list[bool] = Field(default_factory=list)
    receipts_ko: list[bool] = Field(default_factory=list)
    receipts_booked: list[bool] = Field(default_factory=list)
    backlog_ordered: float
    backlog_received: float
    backlog_qty: float
    orders: list[OrderInfoOut] = Field(default_factory=list)
    desadv: list[DesadvInfoOut] = Field(default_factory=list)
    receipt_lines: list[ReceiptInfoOut] = Field(default_factory=list)


class ArticleSummary(BaseModel):
    article_id: str
    designation: str
    unit: str
    planner: str
    suppliers: list[str]
    severity: str | None
    kpis: dict[str, Any]
    alert_types: list[str]
    sparkline: list[float]  # plan stock, weekly samples over the horizon


class BacklogRow(BaseModel):
    """One late firm order : delivery date passed, ERP remaining quantity still open."""

    article_id: str
    designation: str
    unit: str
    planner: str = ""
    supplier_id: str | None
    supplier_name: str
    order_id: str = ""
    purch_id: str = ""
    expected_date: dt.date | None = None
    ordered: float
    received: float            # ordered − remaining (received so far according to the ERP)
    backlog: float             # ERP remaining quantity
    ignored: bool = False      # ignored by the planner (out of the projection, still late)


class CockpitKpis(BaseModel):
    articles: int
    critical: int
    warning: int                 # « à commander » (status to_order)
    to_order: int = 0
    ok: int = 0
    data_issues: int = 0         # articles with a data issue (no reference stock, no active link, unlinked firm orders)
    stock_drift: int = 0         # articles whose ERP stock snapshot drifts from the projected stock
    stock_drift_low: int = 0     # … ERP below the projection (overestimated stock)
    stock_drift_high: int = 0    # … ERP above the projection
    stockouts: int
    stockouts_7d: int
    low_coverage: int
    overstock: int
    backlog_articles: int        # articles with a supplier backlog
    backlog_qty: float
    proposals: int
    urgent_proposals: int
    proposals_qty: float
    plan_articles: int           # articles with at least one typed plan cell
    plan_qty: float
    open_firm_qty: float
    open_forecast_qty: float
    avg_coverage_days: float | None
    median_coverage_days: float | None = None     # the median reads better : the mean is pulled by a few extreme articles
    demand_next_20wd: float          # requirement of the next 20 working days
    stock_value: float | None = None              # Σ price × stock at date (yesterday's closing stock), euros
    target_value: float | None = None             # Σ price × target stock of the day
    priced_articles: int = 0
    unpriced_articles: int = 0


class WeeklyStockValue(BaseModel):
    week: str
    week_start: dt.date
    value_plan: float          # Σ price × Projeté Appro. stock at the end of the week
    value_target: float        # Σ price × target stock at the end of the week


class CockpitResponse(BaseModel):
    as_of: dt.date
    init_date: dt.date
    horizon_days: int
    planner: str | None
    data_source: str
    pdp_version: dict[str, Any] | None
    kpis: CockpitKpis
    erp_stock_enabled: bool = False       # an ERP stock snapshot source is configured
    erp_stock_date: dt.date | None = None  # latest snapshot compared (the day before today when the copy is fresh)
    articles: list[ArticleSummary]
    alerts: list[AlertOut]
    proposals: list[ProposalOut]
    backlog: list[BacklogRow]
    diagnostics: list[str]
    weekly_supply_demand: list[dict[str, Any]]
    weekly_stock_value: list[WeeklyStockValue] = Field(default_factory=list)


# ------------------------------------------------------------------ supply flows (cockpit tab 2) and search
class OrderRow(BaseModel):
    order_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    planner: str = ""
    supplier_id: str | None
    supplier_name: str = ""
    order_type: str
    expected_date: dt.date
    qty_ordered: float
    qty_open: float
    purch_id: str = ""
    ignored: bool = False      # the planner ignored the firm orders of that day (Ferme row click)
    first_seen: dt.date | None = None


class ReceiptRow(BaseModel):
    receipt_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    planner: str = ""
    supplier_id: str | None
    supplier_name: str = ""
    receipt_date: dt.date
    qty: float
    purch_id: str = ""
    packing_slip: str = ""
    status: str = ""
    order_kind: str = "co"     # co (open order) / po (closed order) / other
    counted: bool = True       # counted in the Reçu row and the stock (open order, declared closed order)


class DesadvRow(BaseModel):
    desadv_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    planner: str = ""
    supplier_id: str | None
    supplier_name: str = ""
    packing_slip: str = ""
    purch_id: str = ""
    issue_date: dt.date
    qty: float
    state: str = ""
    final_processing: str = ""
    received: bool = False
    journal: bool = True        # False : processed message without any stock transaction (entry journal missing)
    issue: str = ""             # why it is listed in « à traiter »


class PendingRow(BaseModel):
    pending_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    planner: str = ""
    supplier_id: str | None
    supplier_name: str = ""
    purch_id: str = ""
    packing_slip: str = ""
    qty: float
    registered_date: dt.date
    days_pending: int = 0


class FlowsKpis(BaseModel):
    to_order: int
    ordered: int
    in_transit: int
    to_process: int
    to_receive: int
    received: int
    late: int
    to_validate: int


class FlowsResponse(BaseModel):
    """The « Flux d'approvisionnement » tab of the cockpit : one counter and one table per flow.

    ``to_order`` holds every proposal whose order deadline falls within the next five working days (the
    urgent ones first), refused ones included and flagged ``ignored`` (the screen hides them by default) ;
    ``in_transit`` keeps the lines of the last five working days only ; ``to_process`` and ``late`` are
    complete, newest first, with ``recent_since`` (today − 5 working days) for the screen's default view.
    The counters count what the screen shows by default."""

    as_of: dt.date
    planner: str | None
    first_seen_available: bool          # False until the synchronisation job has stamped the orders
    recent_since: dt.date               # today − 5 working days : the default window of en transit / à traiter / en retard
    kpis: FlowsKpis
    to_order: list[ProposalOut]
    ordered: list[OrderRow]
    in_transit: list[DesadvRow]
    to_process: list[DesadvRow]
    to_receive: list[OrderRow]
    received: list[ReceiptRow]
    late: list[BacklogRow]
    to_validate: list[PendingRow]


class SearchResponse(BaseModel):
    kind: Literal["receipts", "orders", "desadv"]
    total: int
    truncated: bool
    rows: list[dict[str, Any]]


class ProjectionResponse(BaseModel):
    article: ArticleRef
    as_of: dt.date
    init_date: dt.date
    granularity: Literal["default", "day", "week"]
    periods: list[str]              # ISO date (day column) or ISO week label (week column)
    period_start: list[dt.date]
    period_end: list[dt.date]
    series: list[SeriesOut]
    lanes: list[LaneOut]
    proposals: list[ProposalOut]
    alerts: list[AlertOut]
    kpis: dict[str, Any]
    suppliers: list[LinkRef]
    programs: list[dict[str, Any]]
    diagnostics: list[str]


class GridArticle(BaseModel):
    """One article of the multi-article supply table (same series as the article projection)."""

    article: ArticleRef
    series: list[SeriesOut]
    lanes: list[LaneOut]
    kpis: dict[str, Any]
    suppliers: list[LinkRef]
    proposals: list[ProposalOut] = Field(default_factory=list)
    erp_snapshots: list[dict[str, Any]] = Field(default_factory=list)
    programs: list[str]


class GridResponse(BaseModel):
    """One page of the supply table (``total`` articles in the perimeter after filters)."""

    as_of: dt.date
    init_date: dt.date
    granularity: Literal["default", "day", "week"]
    periods: list[str]
    period_start: list[dt.date]
    period_end: list[dt.date]
    articles: list[GridArticle]
    diagnostics: list[str]
    total: int = 0
    page: int = 1
    page_size: int = 0


class DeliveryRow(BaseModel):
    """One ISO week of the Plan row for one supplier: ``date`` = Monday, ``end_date`` = Sunday."""

    supplier_id: str | None
    supplier_name: str
    week: str
    date: dt.date
    end_date: dt.date
    qty: float
    typed_qty: float
    erp_qty: float
    cbn_qty: float
    typed: bool


class DeliveryPlanResponse(BaseModel):
    """The *Plan* row as an ERP delivery schedule (one line per supplier and ISO week with a quantity)."""

    article_id: str
    designation: str
    unit: str
    as_of: dt.date
    suppliers: list[dict[str, Any]]
    rows: list[DeliveryRow]


class ProgramImpactResponse(BaseModel):
    as_of: dt.date
    weeks: list[str]
    programs: list[dict[str, Any]]
    diagnostics: list[str]


# ------------------------------------------------------------------ the two editable rows
class AdjustmentIn(BaseModel):
    """An adjustment cell: signed quantity or arithmetic expression (blank or 0 = clear) ; any date
    (on/before the reference day it corrects the reference stock).  ``expression`` omitted = note only."""

    article_id: str
    date: dt.date
    expression: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=500)


class AdjustmentOut(ORM):
    id: str
    article_id: str
    date: dt.date
    expression: str
    qty: float
    note: str
    updated_by: str
    updated_at: dt.datetime


class PlanCellIn(BaseModel):
    """A plan cell: the quantity expected from ``supplier_id`` that day (0 = nothing) ; blank = back
    to the ERP.  ``expression`` omitted = note only."""

    article_id: str
    supplier_id: str | None = None
    date: dt.date
    expression: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=500)


class PlanCellOut(ORM):
    id: str
    article_id: str
    supplier_id: str
    date: dt.date
    expression: str
    qty: float
    note: str
    updated_by: str
    updated_at: dt.datetime


class PlanCellBatchIn(BaseModel):
    """Several plan cells at once (fill handle of the grid): one transaction, one recalculation."""

    cells: list[PlanCellIn] = Field(max_length=2000)


class AdjustmentBatchIn(BaseModel):
    cells: list[AdjustmentIn] = Field(max_length=2000)


class CalibrateIn(BaseModel):
    """« Caler sur l'ERP » : the articles to align on their last ERP stock snapshot (one signed adjustment each)."""

    article_ids: list[str] = Field(min_length=1, max_length=500)
    note: str | None = Field(None, max_length=200)


class CalibrateOut(BaseModel):
    created: list[AdjustmentOut]
    skipped: list[dict[str, str]]


class FlagIn(BaseModel):
    """A click on a read-only cell: ``order_ignored`` (Ferme row: supplier × day, the firm orders of
    the day leave the ERP scenario and the plan) or ``proposal_refused`` (Proposition CBN row: no
    proposal from that day to the end of its ISO week).  ``qty`` keeps the refused quantity shown."""

    article_id: str
    supplier_id: str | None = None
    date: dt.date
    kind: Literal["order_ignored", "proposal_refused", "desadv_hidden"]
    qty: float = 0.0
    note: str | None = Field(None, max_length=500)


class FlagBatchIn(BaseModel):
    """Several clicks in one gesture (the days of a week column) : one write, one action of the undo journal."""

    flags: list[FlagIn] = Field(default_factory=list, max_length=120)


class FlagOut(ORM):
    id: str
    article_id: str
    supplier_id: str
    date: dt.date
    kind: str
    qty: float
    note: str
    updated_by: str
    updated_at: dt.datetime


class WeeklyParamRow(BaseModel):
    week: str
    week_start: dt.date
    values: dict[str, float]
    overridden: list[str]


class WeeklyParamsResponse(BaseModel):
    article_id: str
    fields: list[str]
    defaults: dict[str, float]
    weeks: list[WeeklyParamRow]


# ------------------------------------------------------------------ params / pdp / audit
class ParamOverrideIn(BaseModel):
    scope: Literal["global", "article_week"]
    key1: str = ""
    key2: str = ""
    field: str
    value: str | int | float | bool | None


class ParamOverrideItemIn(BaseModel):
    key2: str = ""
    field: str
    value: str | int | float | bool | None


class ParamOverrideBatchIn(BaseModel):
    scope: Literal["global", "article_week"]
    key1: str = ""
    items: list[ParamOverrideItemIn]


class ParamOverrideOut(ORM):
    id: str
    scope: str
    key1: str
    key2: str
    field: str
    value: str
    updated_by: str
    updated_at: dt.datetime


class ParamDoc(BaseModel):
    field: str
    default: Any
    type: str
    description: str
    options: list[str] | None = None


class PdpVersionOut(ORM):
    id: str
    name: str
    source_file: str
    note: str
    active: bool
    imported_by: str
    imported_at: dt.datetime
    line_count: int = 0
    programs: int = 0
    first_week: dt.date | None = None
    last_week: dt.date | None = None


class PerimeterItem(BaseModel):
    id: str
    name: str = ""


class PerimeterOut(BaseModel):
    """Programmes and suppliers reachable from the articles of a planner (filters of the supply table)."""

    planner: str | None = None
    articles: int = 0
    programs: list[PerimeterItem] = Field(default_factory=list)
    suppliers: list[PerimeterItem] = Field(default_factory=list)


class PdpSheetWeek(BaseModel):
    week: str
    week_start: dt.date
    editable: bool          # current and future weeks for managers and administrators ; past weeks for administrators only
    past: bool = False      # before the current week (greyed)
    origin: str | None = None        # past weeks : "active", "monday", "later" or "none" (where the values come from)
    origin_version: str | None = None   # name of the version the past week comes from


class PdpSheetProgram(BaseModel):
    program_id: str
    name: str
    active: bool = True
    source: Literal["app", "none"]   # a quantity planned (any week) or nothing at all
    has_bom: bool = True                    # without a bill of material the plan explodes into nothing
    scrap_pct: float = 0.0                  # programme scrap rate in force from the current week (need = PDP × (1 + rate / 100))
    values: list[float]


class PdpSheetOut(BaseModel):
    """The effective weekly PDP as one sheet: programmes in rows, ISO weeks in columns."""

    as_of: dt.date
    current_week: str
    active_version: PdpVersionOut | None = None
    first_week: str = ""             # first complete ISO week after the point zero (start of the sheet)
    init_date: dt.date | None = None
    weeks: list[PdpSheetWeek]
    programs: list[PdpSheetProgram]


class PdpCellIn(BaseModel):
    program_id: str
    week_start: dt.date
    qty: float = Field(ge=0)


class PdpOrderIn(BaseModel):
    program_ids: list[str] = Field(default_factory=list)


class PdpScrapIn(BaseModel):
    """Programme scrap rate (%) ; applies from the current week on, the past keeps its rate."""

    program_id: str
    rate_pct: float = Field(0.0, ge=0, le=1000)


class PdpSheetIn(BaseModel):
    """Direct entry of the PDP: the changed cells only ; saved as a new active version."""

    name: str = ""
    note: str = ""
    cells: list[PdpCellIn] = Field(min_length=1)
    #: the active version the sheet was loaded on (``None`` = no active version) ; the save is refused (409) when
    #: another version became active since, so that nobody overwrites a colleague's entry without seeing it
    base_version_id: str | None = None
    #: ``True`` when the client sends ``base_version_id`` on purpose (a missing field keeps the old behaviour : no check)
    check_version: bool = False


class ImportReport(BaseModel):
    created: int
    ignored: int
    notes: list[str]
    version: PdpVersionOut | None = None


class ActionOut(BaseModel):
    """One gesture of a user in the undo journal (services/actions.py)."""
    id: str
    ts: dt.datetime
    user: str
    kind: str
    label: str
    article_id: str | None
    group_id: str
    items: int
    state: Literal["applied", "undone", "discarded"]
    undoable: bool
    changed_at: dt.datetime | None
    changed_by: str
    mine: bool
    can_act: bool
    conflict: str | None


class TouchedCell(BaseModel):
    entity: Literal["plan_cell", "adjustment", "flag"]
    article_id: str | None
    supplier_id: str | None
    date: str | None


class ActionResultOut(BaseModel):
    kind: Literal["undo", "redo"]
    actions: list[ActionOut]
    cells: list[TouchedCell] = []


class HelpPageSummary(BaseModel):
    """One page of the in-app pense-bête (services/help_pages.py)."""
    slug: str
    part: str = ""
    part_title: str = ""
    title: str
    edited: bool = False               # an administrator saved another text than the one shipped
    updated_by: str = ""
    updated_at: dt.datetime | None = None


class HelpPageOut(HelpPageSummary):
    html: str


class HelpPageIn(BaseModel):
    html: str = Field(max_length=500_000)
    title: str | None = Field(None, max_length=200)


class AuditOut(BaseModel):
    id: int
    ts: dt.datetime
    user: str
    action: str
    entity_type: str
    entity_id: str
    article_id: str | None
    payload: dict[str, Any]


class ConfigOut(BaseModel):
    title: str
    data_source: dict[str, Any]
    as_of: dt.date
    init_date: dt.date
    horizon_days: int
    planners: list[str]
    default_planner: str | None
    user: str
    version: str
    reference_empty: bool
    access: dict[str, Any]


# ---------------------------------------------------------------- transports (planning de livraisons)
TIME_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"


class TransportOrderOut(BaseModel):
    order_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    supplier_id: str = ""
    supplier_name: str = ""
    ref: str = ""
    expected_date: dt.date | None = None
    qty: float = 0.0


class TransportLineOut(BaseModel):
    """A typed line of a MAF shuttle (outside the ERP orders, outward or return leg) or a packaging line of an EV return."""

    id: int | None = None
    leg: str = "aller"                     # aller | retour | ev
    article: str = ""
    code: str = ""                         # packaging code (EV return)
    designation: str = ""
    qty: str = ""                          # as typed : « 6 U », « 18 PAL » ; planned quantity of an EV return


class TransportLineIn(BaseModel):
    article: str = Field("", max_length=120)
    code: str = Field("", max_length=60)
    designation: str = Field("", max_length=200)
    qty: str = Field("", max_length=40)


class PackagingLineOut(BaseModel):
    """A packaging a supplier may take back (``ref_packaging`` of the articles he supplies)."""

    article_id: str
    designation: str = ""
    packaging_code: str
    packaging_name: str = ""
    unit_weight_kg: float | None = None


class TransportOut(BaseModel):
    transport_id: str
    supplier_id: str
    supplier_name: str = ""
    date: dt.date
    time: str
    docks: list[str] = Field(default_factory=list)
    carrier: str = ""
    note: str = ""
    mode: str = "fournisseur"
    status: str = "planned"
    created_by: str = ""
    created_at: dt.datetime | None = None
    pinned: bool = False                   # placed by a planner : keeps its orders when the ERP moves their date
    check_reason: str = ""                 # « à vérifier » : why
    mine: bool = False                     # a truck of the portfolio shown (the one chosen at the top of the screen), or a shuttle : blue
    editable: bool = False                 # the signed-in user may act on it (his own portfolio, a manager : all, every shuttle)
    return_trip: bool = False              # shuttle : goes back loaded to the MAF (no slot of its own)
    return_docks: list[str] = Field(default_factory=list)
    cancelled_by: str = ""
    cancelled_at: dt.datetime | None = None
    orders: list[TransportOrderOut] = Field(default_factory=list)
    lines: list[TransportLineOut] = Field(default_factory=list)


class PlanningOrder(BaseModel):
    order_id: str
    article_id: str
    designation: str = ""
    unit: str = ""
    ref: str = ""
    expected_date: dt.date
    qty_ordered: float
    qty_open: float
    ignored: bool = False
    transports: list[str] = Field(default_factory=list)


class PlanningSupplier(BaseModel):
    supplier_id: str
    name: str = ""
    transport_contact: str = ""
    emails: list[str] = Field(default_factory=list)
    docks: list[str] = Field(default_factory=list)
    mode: str = "Fournisseur"
    carrier: str = ""
    hours: list[str] = Field(default_factory=list)   # protocol hours Monday → Friday (« HH:MM » or "")
    orders: list[PlanningOrder]


class PlanningResponse(BaseModel):
    as_of: dt.date
    start: dt.date
    end: dt.date
    days: list[dt.date]
    docks: list[str]
    scope: str = "main"
    slots: list[str] = Field(default_factory=list)   # the automatic grid of a day (HH:MM)
    capacity: int = 2                      # trucks per dock and slot
    closed_docks: dict[str, list[str]] = Field(default_factory=dict)   # date → docks closed that day (calendar « quai »)
    suppliers: list[PlanningSupplier]
    transports: list[TransportOut]


class BoardResponse(BaseModel):
    """The single screen of the planning : every truck of the window, every supplier, who it belongs to."""

    as_of: dt.date
    start: dt.date
    end: dt.date
    days: list[dt.date]
    docks: list[str]
    slots: list[str]                       # the automatic grid (07:00 → 15:30) : the rows of the agenda
    day_slots: list[str]                   # every half hour a planner may pick (06:00 → 21:00)
    capacity: int
    hard_max: int                          # trucks per dock and slot when forcing
    closed_docks: dict[str, list[str]] = Field(default_factory=dict)
    maf_day: dt.date | None = None         # the next working day
    maf_pending: int = 0                   # its MAF orders without a shuttle yet
    user_label: str = ""
    planner: str | None = None             # the portfolio the colours follow (None : the signed-in user's own)
    people: dict[str, str] = Field(default_factory=dict)   # e-mail → first name of the declared planners (authors)
    transports: list[TransportOut]         # planned, plus the trucks a person cancelled (struck in the agenda)


class SlotCheckOut(BaseModel):
    """An occupied slot : what is there, the nearest free one, whether forcing is possible."""

    date: dt.date
    time: str
    slot: str | None = None
    docks: list[str]
    count: int
    capacity: int
    hard_max: int
    proposed: str | None = None
    others: list[str] = Field(default_factory=list)
    free: bool
    forceable: bool


class TransportMoveIn(BaseModel):
    date: dt.date | None = None
    time: str | None = Field(None, pattern=TIME_PATTERN)
    docks: list[str] | None = None
    force: bool = False                    # take an occupied slot anyway (never beyond the hard maximum)


class SplitItem(BaseModel):
    order_id: str
    qty: float | None = None               # None = the whole order moves ; a smaller quantity splits it


class TransportSplitIn(BaseModel):
    """What leaves for the second truck : ``items`` (order and quantity), or ``order_ids`` (whole orders)."""

    items: list[SplitItem] = Field(default_factory=list)
    order_ids: list[str] = Field(default_factory=list)
    time: str | None = Field(None, pattern=TIME_PATTERN)
    docks: list[str] | None = None
    force: bool = False

    def moves(self) -> list[dict]:
        out = [i.model_dump() for i in self.items]
        out += [{"order_id": oid, "qty": None} for oid in self.order_ids if oid not in {i.order_id for i in self.items}]
        return out


class TransportNoteIn(BaseModel):
    note: str = Field("", max_length=500)


class ForceIn(BaseModel):
    force: bool = False


class DockSlotTruck(BaseModel):
    transport_id: str
    supplier_id: str
    supplier_name: str = ""
    mode: str = "fournisseur"
    time: str = ""
    check_reason: str = ""
    docks: list[str] = Field(default_factory=list)


class DockDayOut(BaseModel):
    """Docks × half-hour slots of one day : who comes when, the closed docks, the trucks to check."""

    date: dt.date
    slots: list[str]
    auto_slots: list[str] = Field(default_factory=list)
    capacity: int
    hard_max: int = 4
    docks: list[dict[str, Any]]            # {dock, closed, slots: {time: [DockSlotTruck]}}
    off_grid: list[DockSlotTruck] = Field(default_factory=list)   # trucks whose time is outside 06:00 → 21:00


class ShuttleIn(BaseModel):
    """A MAF shuttle : the MAF orders ticked and the typed lines of the outward leg, an optional return leg."""

    date: dt.date
    time: str = Field(..., pattern=TIME_PATTERN)
    docks: list[str] = Field(..., min_length=1)
    order_ids: list[str] = Field(default_factory=list)
    lines: list[TransportLineIn] = Field(default_factory=list)
    return_trip: bool = False
    return_docks: list[str] = Field(default_factory=list)
    return_lines: list[TransportLineIn] = Field(default_factory=list)
    carrier: str = Field("", max_length=120)
    note: str = Field("", max_length=500)
    force: bool = False


class TransportLinesIn(BaseModel):
    """The typed lines of a shuttle, replaced as a whole (both legs)."""

    lines: list[TransportLineIn] = Field(default_factory=list)
    return_trip: bool | None = None
    return_docks: list[str] | None = None
    return_lines: list[TransportLineIn] = Field(default_factory=list)


class TransportSpecialIn(BaseModel):
    """A truck without order : ``ev`` (EV return : the supplier takes his empty packaging back, ``EM0001EV``) or
    ``ponctuel`` (one-off truck : anything else, a new ``EM…A``)."""

    kind: str = Field(..., pattern="^(ev|ponctuel)$")
    supplier_id: str
    date: dt.date
    time: str = Field(..., pattern=TIME_PATTERN)
    docks: list[str] = Field(..., min_length=1)
    carrier: str = ""
    note: str = Field("", max_length=500)
    lines: list[TransportLineIn] = Field(default_factory=list)   # EV return : packaging and planned quantities
    force: bool = False


class TransportIdsIn(BaseModel):
    transport_ids: list[str] = Field(..., min_length=1, max_length=500)


class PortalKpis(BaseModel):
    open_orders: int = 0
    open_qty_lines: int = 0
    late_orders: int = 0
    today_orders: int = 0
    next_delivery: dt.date | None = None
    transports: int = 0
    next_transport: str | None = None
    forecast_lines: int = 0
    forecast_weeks: int = 0
    desadv_open: int = 0
    desadv_ko: int = 0
    receipts_30d: int = 0


class PortalResponse(BaseModel):
    """« Espace fournisseur » : what a supplier's transport contact sees once signed in (nothing else)."""

    suppliers: list[SupplierRef]
    as_of: dt.date
    kpis: PortalKpis
    orders: list[dict[str, Any]]        # firm orders still open (late, today, to come) with their transports
    backlog: list[dict[str, Any]]       # firm orders past with an ERP remaining quantity
    forecasts: list[dict[str, Any]]     # EDI forecast lines (DELFOR) from today on
    transports: list[TransportOut]
    desadv: list[dict[str, Any]]
    receipts: list[dict[str, Any]]


class TransportPackOut(BaseModel):
    """What the planner gets after creating transports : the rows and the CSV for the transport tool."""

    transports: list[TransportOut]
    csv: str
    csv_filename: str
