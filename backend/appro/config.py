"""Application settings (environment variables, ``.env`` locally, ``app.yaml`` on Databricks).

An empty variable is treated as **absent** (Databricks manifests cannot omit a value), never as an
invalid value that would stop the application at start-up.
"""
from __future__ import annotations

import datetime as dt
import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APPRO_", env_file=str(REPO_ROOT / ".env"), extra="ignore")

    # --- ERP facts ---------------------------------------------------------------------
    data_source: str = Field("local", description="'local' (seed CSV), 'uc' (SQL warehouse) or 'lakebase' (mirror tables)")
    seed_dir: Path = Field(REPO_ROOT / "data" / "seed")
    seed_reference: bool | None = Field(None, description="load the seed reference tables when the database is empty (default: local only)")
    uc_catalog: str = Field("emotors_data_champions")
    uc_schema: str = Field("silver_erp_ye")
    erp_orders_table: str = Field("commandes_edi")
    erp_receipts_table: str = Field("recep_edi")
    erp_consumption_table: str | None = Field("conso_composants", description="daily actual consumption table per component (article_id, date, qty) ; empty = none")
    erp_desadv_table: str | None = Field("desadv_edi", description="despatch advices (DESADV) table ; empty = none")
    erp_prices_table: str | None = Field("silver_base_article", description="item master with std_cost_price (euros) ; empty = no stock valuation")
    erp_stock_table: str | None = Field("stock_snapshot", description="daily physical stock snapshot per article and warehouse (item_id, snapshot_date, entrepot, stock_physique) ; empty = no comparison with the ERP stock")
    stock_warehouses: str = Field("B06,B06VRAC", description="warehouses (column entrepot) summed in the ERP stock, comma separated")
    stock_history_days: int = Field(400, description="days of ERP stock snapshots kept (drift history, curve of the article page)")
    cache_ttl_seconds: float = Field(300.0)

    # --- application database ----------------------------------------------------------
    db_url: str | None = Field(None, description="SQLAlchemy URL; default SQLite file, or Lakebase when PGHOST is set")
    db_schema: str = Field("appro", description="PostgreSQL schema owned by the app (created at start-up) ; ignored by SQLite")
    lakebase_branch: str | None = Field(None, description="projects/<p>/branches/<b> : lets the app find its endpoint when LAKEBASE_ENDPOINT is absent")
    sync_role: str | None = Field(None, description="Postgres role of the synchronisation job, granted write access on the ERP mirror")

    # --- business defaults ---------------------------------------------------------------
    as_of: dt.date | None = Field(None, description="Simulated « today » (demo, tests). Default: the real date of the day")
    default_planner: str | None = Field(None)
    admins: str = Field("", description="Comma separated e-mails that are always administrators, whatever the planners table (the bundle deployer by default): no lock-out possible")
    transport_users: str = Field("", description="Comma separated e-mails of the only users who see the « Planning transport » and the trucks (API /api/transports) while the automatic trucks are tried out ; empty = everybody")
    horizon_days: int = Field(364, description="Projection horizon after today : 52 weeks (fixed in the application)")
    history_weeks: int = Field(2, description="Weeks shown before the current week in the supply table")
    working_weekdays: str = Field("1,2,3,4,5")
    holidays: str = Field("", description="Comma separated ISO dates of plant closures (the Calendriers table adds to them)")
    timezone: str = Field("Europe/Paris", description="Local time zone of the plant (order cut-off hours of the suppliers)")
    company_header: str = Field("Nidec PSA emotors SAS | Building 8 – Courrier CI47 | 212 Boulevard Pelletier | 78955 CARRIERES SOUS POISSY | France",
                                description="Letterhead of the empty packaging return note (lines separated by | or newlines)")
    ship_from: str = Field("NIDEC PSA EMOTORS | Site de Trémery | 57301 HAGONDANGE | France", description="SHIP FROM block of the empty packaging return note (lines separated by | or newlines)")
    ev_return_contacts: str = Field("appro.tremery@emotors.com; emolog@transalliance.eu", description="Contacts printed at the foot of the empty packaging return note")
    cache_budget_mb: int = Field(256, description="Memory budget of the in-process cache of engine results (least recently used results evicted beyond it)")

    # --- web -------------------------------------------------------------------------------
    static_dir: Path = Field(REPO_ROOT / "client" / "dist")
    app_title: str = Field("Ma Routine Appro – Cockpit approvisionnement")
    log_level: str = Field("INFO")
    slow_request_ms: int = Field(2000, description="An API call longer than this is logged with its route and its number of SQL statements")
    audit_retention_days: int = Field(400, description="Rows of the audit journal older than this are deleted at start-up (0 = keep everything)")
    prewarm: bool = Field(True, description="After a change of the data, rebuild the dataset in the background instead of at the first request")

    @property
    def stock_warehouse_list(self) -> tuple[str, ...]:
        return tuple(w.strip() for w in self.stock_warehouses.split(",") if w.strip())

    @field_validator("seed_reference", "erp_consumption_table", "erp_desadv_table", "erp_prices_table", "erp_stock_table", "db_url", "lakebase_branch", "sync_role",
                     "as_of", "default_planner", mode="before")
    @classmethod
    def _empty_is_none(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @property
    def warehouse_id(self) -> str | None:
        return os.environ.get("DATABRICKS_WAREHOUSE_ID") or None

    @property
    def lakebase_endpoint(self) -> str | None:
        return os.environ.get("LAKEBASE_ENDPOINT") or None

    @property
    def uses_lakebase(self) -> bool:
        return bool(os.environ.get("PGHOST")) and not self.db_url

    @property
    def resolved_db_url(self) -> str:
        if self.db_url:
            return self.db_url
        if self.uses_lakebase:
            return "lakebase"
        local = REPO_ROOT / "data" / "local"
        local.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{local / 'appro.db'}"

    @property
    def seed_reference_enabled(self) -> bool:
        return self.data_source.lower() == "local" if self.seed_reference is None else self.seed_reference

    @property
    def admin_emails(self) -> set[str]:
        return {x.strip().lower() for x in self.admins.split(",") if x.strip()}

    @property
    def transport_user_emails(self) -> set[str] | None:
        """``None`` = no restriction (the variable is empty)."""
        emails = {x.strip().lower() for x in self.transport_users.split(",") if x.strip()}
        return emails or None

    @property
    def holiday_dates(self) -> list[dt.date]:
        return [dt.date.fromisoformat(x.strip()) for x in self.holidays.split(",") if x.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
