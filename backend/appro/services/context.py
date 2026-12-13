"""Process-wide application context: settings, fact source, session factory, reference frames, cache."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings, get_settings
from ..data import reference
from ..data.assembler import ArticleIndex, erp_dataset, perimeter_view, working_copy
from ..data.erp_sql import ErpTables
from ..data.schemas import REFERENCE_TABLES, TABLES, coerce
from ..data.sources import FactSource, LakebaseSource, LocalCsvSource, UnityCatalogSource
from ..data.store import (
    REF_MODELS,
    LakebaseCredentials,
    PdpLine,
    PdpVersion,
    bump_data_version,
    grant_sync_role,
    init_store,
    make_engine,
    read_data_version,
)
from ..engine.models import Dataset

log = logging.getLogger(__name__)


def erp_tables(settings: Settings) -> ErpTables:
    return ErpTables(catalog=settings.uc_catalog, schema=settings.uc_schema, orders=settings.erp_orders_table,
                     receipts=settings.erp_receipts_table, consumption=settings.erp_consumption_table or "",
                     desadv=settings.erp_desadv_table or "",
                     prices=settings.erp_prices_table or "", stock=settings.erp_stock_table or "",
                     stock_warehouses=settings.stock_warehouse_list, stock_history_days=settings.stock_history_days)


def build_source(settings: Settings, engine) -> FactSource:
    kind = settings.data_source.lower()
    if kind == "uc":
        if not settings.warehouse_id:
            raise RuntimeError("DATABRICKS_WAREHOUSE_ID is required when APPRO_DATA_SOURCE=uc")
        return UnityCatalogSource(erp_tables(settings), settings.warehouse_id, settings.cache_ttl_seconds)
    if kind == "lakebase":
        return LakebaseSource(engine, settings.cache_ttl_seconds)
    return LocalCsvSource(settings.seed_dir, settings.cache_ttl_seconds)


def frame_digest(df: pd.DataFrame) -> str:
    """Fingerprint of the content of a (small) reference frame : two reads of an unchanged table give the same."""
    body = df.to_json(orient="split", date_format="iso", default_handler=str)
    return hashlib.sha1(body.encode()).hexdigest()


@dataclass
class _RefFrame:
    frame: pd.DataFrame
    digest: str
    version: int          # data version at which the frame was last checked against the database


@dataclass
class AppContext:
    """What stays in memory, and what makes it leave :

    * ``_results`` – answers valid for **one data version** (the assembled calculation of a perimeter) : dropped at
      every write, by any process ;
    * ``_cache`` – results addressed by **their inputs** (the calculation of one article, the OTD lines), under a
      memory budget : a write that does not touch those inputs leaves them in place ;
    * reference frames – read again after a write, kept (same object, same fingerprint) when the table did not move ;
    * the engine dataset – built once per state of the reference tables and of the ERP facts (:meth:`dataset`)."""

    settings: Settings
    source: FactSource
    session_factory: sessionmaker[Session]
    _version: int = 0
    _cache: "OrderedDict[str, tuple[Any, int]]" = field(default_factory=OrderedDict)   # key → (value, bytes), least recently used first
    _cache_bytes: int = 0
    _results: dict[str, Any] = field(default_factory=dict)
    _ref_cache: dict[str, _RefFrame] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _checked_at: float = 0.0
    _ds_lock: threading.Lock = field(default_factory=threading.Lock)
    _ds_token: tuple | None = None
    _ds_full: dict[tuple, Dataset] = field(default_factory=dict)             # holidays → full dataset
    _ds_index: dict[tuple, ArticleIndex] = field(default_factory=dict)
    _ds_views: "OrderedDict[tuple, Dataset]" = field(default_factory=OrderedDict)
    stats: dict[str, int] = field(default_factory=lambda: {"dataset_builds": 0, "ref_reloads": 0, "ref_changes": 0})

    # ---- data version: bumped on every write.  The counter lives in the database (``app_meta``): the app runs
    # several worker processes, each with its own memory cache, and a write served by one process must be seen by
    # the others.  A new version drops the answers valid for one version and makes everything else check itself
    # again (reference frames against the database, mirror tables against the synchronisation journal).
    def sync_version(self, session: Session | None = None) -> int:
        """Read the shared counter (with the request session when there is one).  Without a session the check is
        throttled."""
        if session is None:
            if time.monotonic() - self._checked_at < 1.0:
                return self._version
            with self.session() as own:
                v = read_data_version(own)
        else:
            v = read_data_version(session)
        moved = False
        with self._lock:
            self._checked_at = time.monotonic()
            if v != self._version:
                self._version = v
                self._results.clear()
                moved = True
        if moved:
            self._source_invalidate()
        return v

    def _source_invalidate(self) -> None:
        invalidate = getattr(self.source, "invalidate", None)
        if invalidate is not None:
            invalidate()

    @property
    def data_version(self) -> int:
        return self.sync_version()

    def bump(self) -> None:
        """Invalidate every cache after a change made outside a request transaction (ERP refresh)."""
        with self.session() as session:
            v = bump_data_version(session)
        self._set_version(v)

    def commit(self, session: Session, on_version: Any = None) -> int:
        """Validate the writes of a request **and** the version bump in the same transaction : a failure
        between the two can no longer leave new data with an old version (the other processes would keep
        serving their stale cache).  ``on_version(v)`` may write the new number in the same transaction
        (the transport reconciliation records the version it processed).  Returns the new version."""
        v = bump_data_version(session, commit=False)
        if on_version is not None:
            on_version(v)
        session.commit()
        self._set_version(v)
        return v

    def _set_version(self, v: int) -> None:
        with self._lock:
            self._version, self._checked_at = v, time.monotonic()
            self._results.clear()
        self._source_invalidate()

    def result_get(self, key: str):
        """An answer computed for the current data version (dropped at the next write)."""
        with self._lock:
            return self._results.get(key)

    def result_set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._results) >= 512:      # many perimeters between two writes : start again rather than grow
                self._results.clear()
            self._results[key] = value

    def cache_get(self, key: str):
        with self._lock:
            hit = self._cache.get(key)
            if hit is None:
                return None
            self._cache.move_to_end(key)
            return hit[0]

    @property
    def cache_budget(self) -> int:
        return max(int(getattr(self.settings, "cache_budget_mb", 256)), 1) * 1024 * 1024

    def cache_set(self, key: str, value: Any, size: int | None = None) -> None:
        """Keep the result under a **memory budget** (``APPRO_CACHE_BUDGET_MB``) : the least recently used results
        leave first ; a single result larger than the budget is served but not kept."""
        size = int(size if size is not None else estimate_size(value))
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._cache_bytes -= old[1]
            if size > self.cache_budget:
                return
            while self._cache and self._cache_bytes + size > self.cache_budget:
                _k, (_v, b) = self._cache.popitem(last=False)
                self._cache_bytes -= b
            self._cache[key] = (value, size)
            self._cache_bytes += size

    def cache_stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._cache), "bytes": self._cache_bytes, "budget": self.cache_budget,
                    "results": len(self._results), "dataset_views": len(self._ds_views), **self.stats}

    def session(self) -> Session:
        return self.session_factory()

    # ---- canonical frames: reference tables from the store, facts from the source
    def table(self, name: str) -> pd.DataFrame:
        if name not in REFERENCE_TABLES:
            return self.source.table(name)
        return self._ref(name).frame

    def _ref(self, name: str) -> _RefFrame:
        """The reference frame, checked once per data version : after a write (other processes may have written the
        reference tables) the table is read again ; when its content did not move the frame in memory **stays the
        same object**, so everything built from it stays valid."""
        v = self.sync_version()
        with self._lock:
            hit = self._ref_cache.get(name)
        if hit is not None and hit.version == v:
            return hit
        with self.session() as session:
            df = reference.frame(session, name)
        digest = frame_digest(df)
        with self._lock:
            self.stats["ref_reloads"] += 1
            hit = self._ref_cache.get(name)
            if hit is not None and hit.digest == digest:
                hit.version = v
                return hit
            self.stats["ref_changes"] += 1
            self._ref_cache[name] = hit = _RefFrame(df, digest, v)
            return hit

    def snapshot(self, *names: str) -> tuple[tuple, dict[str, pd.DataFrame]]:
        """The frames of the tables named and their **token** (the fingerprint of a reference table, the load number
        of a fact table), read together.  Two equal tokens = the same frames : what was built from them can be
        served again ; what is built from this snapshot belongs to this token, whatever is written meanwhile."""
        token: list[Any] = []
        frames: dict[str, pd.DataFrame] = {}
        for n in names:
            if n in REFERENCE_TABLES:
                ref = self._ref(n)
                frames[n] = ref.frame
                token.append(ref.digest)
            else:
                frames[n], gen = self.source.frame_gen(n)
                token.append(gen)
        return tuple(token), frames

    def token(self, *names: str) -> tuple:
        return self.snapshot(*names)[0]

    # ---- the engine dataset : every row of every fact table turned into records, **once** per state of the data
    def dataset(self, planner: str | None = None, article_ids: list[str] | None = None,
                holidays: list[dt.date] | None = None) -> Dataset:
        """The dataset of a perimeter (reference + ERP facts ; the planner cells and the production plan are added
        by the caller).  The full dataset is built once per state of the tables it reads and kept ; a perimeter is a
        view of it.  The object returned belongs to the caller ; the records inside are shared : read them only."""
        token, frames = self.snapshot(*DATASET_TABLES)
        hkey = tuple(holidays or ())
        with self._ds_lock:               # one build at a time : the other requests wait for it instead of starting theirs
            if token != self._ds_token:
                self._ds_token = token
                self._ds_full.clear()
                self._ds_index.clear()
                self._ds_views.clear()
            full = self._ds_full.get(hkey)
            if full is None:
                t0 = time.perf_counter()
                full = self._ds_full[hkey] = erp_dataset(frames.__getitem__, holidays=list(hkey))
                self.stats["dataset_builds"] += 1
                log.info("Jeu de données construit en %.0f ms (%d articles, %d commandes, %d réceptions)",
                         1000 * (time.perf_counter() - t0), len(full.articles), len(full.orders), len(full.receipts))
            if not planner and not article_ids:
                return working_copy(full, token)
            key = (hkey, (planner or "").upper(), tuple(article_ids or ()))
            view = self._ds_views.get(key)
            if view is None:
                index = None
                if article_ids and len(article_ids) == 1:
                    index = self._ds_index.get(hkey)
                    if index is None:
                        index = self._ds_index[hkey] = ArticleIndex(full)
                view = perimeter_view(full, planner=planner, article_ids=article_ids, index=index)
                self._ds_views[key] = view
                while len(self._ds_views) > 2000:
                    self._ds_views.popitem(last=False)
            else:
                self._ds_views.move_to_end(key)
            return working_copy(view, token)


    # ---- background warm-up : the first request after a change of the data should not pay for the reload
    def warm(self) -> None:
        """Bring the frames and the full dataset up to date (the holidays of the configuration : the variant the
        calculation uses)."""
        self.dataset(holidays=self.settings.holiday_dates)

    def start_warmer(self, period: float = 20.0) -> threading.Thread:
        """A daemon thread that keeps the dataset ready : once at start-up, then whenever the data version moves
        (a write, a synchronisation of the ERP mirror).  The users then find the dataset built ; a request that
        arrives during a rebuild waits for it (one build at a time) instead of starting its own."""
        def loop() -> None:
            seen: int | None = None
            while True:
                try:
                    v = self.sync_version()
                    if v != seen:
                        self.warm()
                        seen = v
                except Exception as exc:      # the database is away : try again at the next round
                    log.warning("Préchauffage différé : %s: %s", type(exc).__name__, exc)
                time.sleep(period)

        thread = threading.Thread(target=loop, name="appro-warmer", daemon=True)
        thread.start()
        return thread


#: every table :func:`appro.data.assembler.erp_dataset` reads : the dataset stands as long as none of them moved
DATASET_TABLES = ("ref_articles", "ref_consumption_terms", "ref_delivery_schedule", "ref_suppliers", "ref_calendars",
                  "ref_article_suppliers", "ref_programs", "ref_bom", "ref_closed_orders", "fct_stock",
                  "fct_consumption_actual", "fct_purchase_orders", "fct_receipts", "fct_desadv", "fct_prices", "fct_stock_snapshot")


def article_size(ar: Any) -> int:
    """Rough memory footprint of the result of one article (same rule as :func:`estimate_size`)."""
    import numpy as np
    total = 16_384
    for v in ar.__dict__.values():
        if isinstance(v, np.ndarray):
            total += int(v.nbytes)
        elif isinstance(v, list):
            for x in v:
                for w in getattr(x, "__dict__", {}).values():
                    if isinstance(w, np.ndarray):
                        total += int(w.nbytes)
                total += 256
    return total


def estimate_size(value: Any) -> int:
    """Rough memory footprint of a cached engine result : the NumPy arrays of every article (the bulk), plus a fixed
    allowance per article for the Python objects (lanes, orders, alerts, proposals)."""
    import numpy as np
    total = 4096
    arts = getattr(value, "articles", None)
    if isinstance(arts, dict):
        for ar in arts.values():
            total += 16_384
            for v in ar.__dict__.values():
                if isinstance(v, np.ndarray):
                    total += int(v.nbytes)
                elif isinstance(v, list):
                    for x in v:
                        for w in getattr(x, "__dict__", {}).values():
                            if isinstance(w, np.ndarray):
                                total += int(w.nbytes)
                        total += 256
    return total


_context: AppContext | None = None
_context_lock = threading.Lock()


def bootstrap_reference(session_factory: sessionmaker[Session], seed_dir: Path) -> int:
    """Load the seed CSV of every reference table that is still empty. Returns the row count loaded."""
    total = 0
    with session_factory() as session:
        for name in REFERENCE_TABLES:
            if session.scalars(select(REF_MODELS[name]).limit(1)).first() is not None:
                continue
            path = seed_dir / f"{name}.csv"
            if not path.exists():
                continue
            df = coerce(pd.read_csv(path, dtype=str, keep_default_na=False), TABLES[name])
            total += reference.replace_all(session, name, df, user="seed")
        total += seed_pdp_version(session, seed_dir)
        session.commit()
    return total


def seed_pdp_version(session: Session, seed_dir: Path) -> int:
    """The production plan of the demonstration set is an imported version like any other (there is no
    ERP plan) : ``pdp_seed.csv`` (program_id, week_start, qty) becomes the active version when the
    application holds none yet."""
    path = seed_dir / "pdp_seed.csv"
    if not path.exists() or session.scalars(select(PdpVersion).limit(1)).first() is not None:
        return 0
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    version = PdpVersion(name="PDP du jeu de démonstration", source_file=path.name, note="chargé au premier démarrage",
                         imported_by="seed", active=True)
    n = 0
    for r in df.to_dict("records"):
        if not r.get("program_id") or not r.get("week_start"):
            continue
        version.lines.append(PdpLine(program_id=str(r["program_id"]), week_start=dt.date.fromisoformat(str(r["week_start"])[:10]),
                                     qty=float(r["qty"] or 0)))
        n += 1
    session.add(version)
    return n


def get_context() -> AppContext:
    global _context
    if _context is None:
        with _context_lock:
            if _context is None:
                settings = get_settings()
                creds = None
                if settings.resolved_db_url == "lakebase":
                    creds = LakebaseCredentials(settings.lakebase_endpoint, settings.lakebase_branch)
                engine = make_engine(settings.resolved_db_url, creds, settings.db_schema)
                factory = init_store(engine, settings.db_schema)
                grant_sync_role(engine, settings.sync_role or "", settings.db_schema)
                source = build_source(settings, engine)
                if settings.seed_reference_enabled:
                    n = bootstrap_reference(factory, settings.seed_dir)
                    if n:
                        log.info("Référentiel initialisé depuis le seed : %d lignes", n)
                log.info("APPRO context ready: source=%s db=%s", source.name, settings.resolved_db_url.split("@")[-1])
                _context = AppContext(settings=settings, source=source, session_factory=factory)
    return _context


def set_context(ctx: AppContext | None) -> None:
    """Used by tests to inject an isolated context."""
    global _context
    _context = ctx
