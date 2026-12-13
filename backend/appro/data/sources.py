"""ERP fact sources.

Three implementations of the same :class:`FactSource` protocol return the canonical fact frames
(:data:`appro.data.schemas.FACT_TABLES`):

* :class:`LocalCsvSource` – the seed CSV files (``data/seed``), for development, tests and demos ;
* :class:`UnityCatalogSource` – runs the mapping SQL of :mod:`appro.data.erp_sql` on a Databricks
  SQL warehouse against the ERP extractions (``commandes_edi``, ``recep_edi``…) ;
* :class:`LakebaseSource` – reads the ``erp_*`` mirror tables of the application database, filled
  by the synchronisation job (``jobs/sync_erp_to_lakebase.py``).

A frame is kept in memory until the source says its content changed (:meth:`_CachedSource._marker` : the file
changed, the synchronisation job rewrote the mirror table) ; a source that cannot tell falls back on
``cache_ttl_seconds``.  Every reload gives the table a new **generation** : what is built from the frames (the
engine dataset, the OTD lines) is kept as long as the generations it used stand.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from .erp_sql import ErpTables, fact_queries, with_source_columns
from .schemas import FACT_TABLES, TABLES, coerce

log = logging.getLogger(__name__)


class FactSource(Protocol):
    name: str

    def table(self, name: str) -> pd.DataFrame: ...
    def frame_gen(self, name: str) -> tuple[pd.DataFrame, int]: ...
    def invalidate(self) -> None: ...
    def refresh(self) -> None: ...
    def describe(self) -> dict: ...


class _CachedSource:
    """Shared caching behaviour : one frame per table, reloaded when its marker changes (else after the TTL), by one
    thread at a time ; the others wait for that load instead of starting their own."""

    name = "base"

    def __init__(self, cache_ttl_seconds: float = 300.0) -> None:
        self._ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[float, pd.DataFrame, Any]] = {}     # table → (loaded at, frame, marker)
        self._gen: dict[str, int] = {}
        self._lock = threading.Lock()
        self._loading: dict[str, threading.Lock] = {}
        self.last_error: str | None = None

    def _load(self, name: str) -> pd.DataFrame:  # pragma: no cover - abstract
        raise NotImplementedError

    def _marker(self, name: str) -> Any:
        """A cheap token of the content the source holds **now** for the table (file stamp, synchronisation mark) ;
        ``None`` when the source cannot tell : the frame is then reloaded after the TTL."""
        return None

    def _fresh(self, hit: tuple[float, pd.DataFrame, Any], now: float, marker: Any) -> bool:
        return hit[2] == marker if marker is not None else now - hit[0] < self._ttl

    def table(self, name: str) -> pd.DataFrame:
        return self.frame_gen(name)[0]

    def frame_gen(self, name: str) -> tuple[pd.DataFrame, int]:
        """The frame of the table and the number of the load it comes from (its **generation**), read together : a
        table whose content changed at the source is reloaded here, and gets a new number."""
        if name not in TABLES:
            raise KeyError(f"Unknown table {name!r}")
        now = time.monotonic()
        marker = self._marker(name)
        with self._lock:
            hit = self._cache.get(name)
            if hit and self._fresh(hit, now, marker):
                return hit[1], self._gen[name]
            loading = self._loading.setdefault(name, threading.Lock())
        with loading:
            with self._lock:      # another thread loaded it while this one waited
                hit = self._cache.get(name)
                if hit and self._fresh(hit, time.monotonic(), marker):
                    return hit[1], self._gen[name]
            try:
                df = coerce(self._load(name), TABLES[name])
                self.last_error = None
            except Exception as exc:
                self.last_error = f"{name}: {type(exc).__name__}: {exc}"
                raise
            with self._lock:
                self._cache[name] = (time.monotonic(), df, marker)
                gen = self._gen[name] = self._gen.get(name, 0) + 1
            return df, gen

    def invalidate(self) -> None:
        """The data version moved (a synchronisation may have run) : look at the markers again at the next read."""

    def refresh(self) -> None:
        with self._lock:
            self._cache.clear()
        self.invalidate()

    def describe(self) -> dict:
        return {"name": self.name, "cached_tables": sorted(self._cache), "last_error": self.last_error}


class LocalCsvSource(_CachedSource):
    """Seed CSV files (one file per canonical table, facts and reference alike)."""

    name = "local-csv"

    def __init__(self, folder: str | os.PathLike, cache_ttl_seconds: float = 300.0) -> None:
        super().__init__(cache_ttl_seconds)
        self.folder = Path(folder)
        if not self.folder.exists():
            raise FileNotFoundError(f"Seed folder not found: {self.folder}")

    def _marker(self, name: str) -> Any:
        try:
            st = (self.folder / f"{name}.csv").stat()
        except OSError:
            return ("absent",)
        return (st.st_mtime_ns, st.st_size)

    def _load(self, name: str) -> pd.DataFrame:
        path = self.folder / f"{name}.csv"
        if not path.exists():
            return pd.DataFrame(columns=list(TABLES[name].column_names))
        return pd.read_csv(path, dtype=str, keep_default_na=False)

    def describe(self) -> dict:
        d = super().describe()
        d.update({"folder": str(self.folder)})
        return d


class UnityCatalogSource(_CachedSource):
    """Databricks SQL warehouse source (service-principal auth through the SDK ``Config``)."""

    name = "unity-catalog"

    def __init__(self, tables: ErpTables, warehouse_id: str, cache_ttl_seconds: float = 300.0) -> None:
        super().__init__(cache_ttl_seconds)
        self.tables, self.warehouse_id = tables, warehouse_id
        self.queries = fact_queries(tables)
        self._conn = None
        self._conn_lock = threading.Lock()

    def _connection(self):
        if self._conn is None:
            with self._conn_lock:
                if self._conn is None:
                    from databricks import sql  # imported lazily: not needed locally
                    from databricks.sdk.core import Config
                    cfg = Config()
                    self._conn = sql.connect(
                        server_hostname=cfg.host,
                        http_path=f"/sql/1.0/warehouses/{self.warehouse_id}",
                        credentials_provider=lambda: cfg.authenticate,
                    )
        return self._conn

    def _probe(self) -> None:
        """Once : read the columns of the orders extraction and drop the optional ones it lacks (``Heure_debut``)."""
        if getattr(self, "_probed", False):
            return
        with self._connection().cursor() as cur:
            cur.execute(f"SELECT * FROM {self.tables.fqn(self.tables.orders)} LIMIT 0")
            cols = [d[0] for d in (cur.description or [])]
        self.tables = with_source_columns(self.tables, cols)
        if not self.tables.orders_hour:
            log.warning("%s has no Heure_debut column : delivery hour left empty", self.tables.orders)
        self.queries = fact_queries(self.tables)
        self._probed = True

    def _load(self, name: str) -> pd.DataFrame:
        if name not in self.queries:
            return pd.DataFrame(columns=list(TABLES[name].column_names))
        log.info("UC query for %s", name)
        try:
            self._probe()
            query = self.queries[name]
            with self._connection().cursor() as cur:
                cur.execute(query)
                return cur.fetchall_arrow().to_pandas()
        except Exception:
            with self._conn_lock:
                self._conn = None   # reconnect on the next call
            raise

    def describe(self) -> dict:
        d = super().describe()
        d.update({"catalog": self.tables.catalog, "schema": self.tables.schema, "warehouse_id": self.warehouse_id,
                  "tables": {k: v for k, v in self.tables.__dict__.items() if k not in ("catalog", "schema")}})
        return d


class LakebaseSource(_CachedSource):
    """The ``erp_*`` mirror tables of the application database (same engine as the store)."""

    name = "lakebase"

    def __init__(self, engine: Any, cache_ttl_seconds: float = 300.0) -> None:
        super().__init__(cache_ttl_seconds)
        self.engine = engine
        self._marks: dict[str, Any] = {}
        self._marks_at: float | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._marks_at = None

    def _marker(self, name: str) -> Any:
        """What the synchronisation job last wrote for the mirror table (``erp_sync_log``) : the fingerprint of its
        content when the job records one, else the copy time and the row count.  The journal is read again when
        the data version moves (:meth:`invalidate`) and at least every ``cache_ttl_seconds`` ; a table the job
        never logged, or an unreadable journal, falls back on the TTL."""
        now = time.monotonic()
        with self._lock:
            known = self._marks_at is not None and now - self._marks_at < self._ttl
            if known:
                return self._marks.get(f"erp_{name[4:]}")
        marks: dict[str, Any] = {}
        try:
            from sqlalchemy import text
            with self.engine.connect() as conn:
                try:
                    rows = conn.execute(text("SELECT table_name, row_count, synced_at, content_hash FROM erp_sync_log")).all()
                except Exception:     # a journal created before the fingerprint column
                    conn.rollback()
                    rows = [(*r, None) for r in conn.execute(text("SELECT table_name, row_count, synced_at FROM erp_sync_log")).all()]
            for table_name, row_count, synced_at, content_hash in rows:
                marks[str(table_name)] = ("hash", str(content_hash)) if content_hash else ("copy", str(synced_at), int(row_count or 0))
        except Exception:             # no journal yet : the TTL decides
            marks = {}
        with self._lock:
            self._marks, self._marks_at = marks, now
        return marks.get(f"erp_{name[4:]}")

    def _load(self, name: str) -> pd.DataFrame:
        if name not in FACT_TABLES:
            return pd.DataFrame(columns=list(TABLES[name].column_names))
        from sqlalchemy import text
        cols = ", ".join(TABLES[name].column_names)
        with self.engine.connect() as conn:
            return pd.read_sql(text(f"SELECT {cols} FROM erp_{name[4:]}"), conn)

    def sync_status(self) -> list[dict]:
        from sqlalchemy import text
        try:
            with self.engine.connect() as conn:
                rows = conn.execute(text("SELECT table_name, row_count, synced_at, source, run_id FROM erp_sync_log "
                                         "ORDER BY table_name")).mappings().all()
            return [dict(r) for r in rows]
        except Exception as exc:  # table missing before the first sync
            return [{"error": str(exc)}]

    def describe(self) -> dict:
        d = super().describe()
        d.update({"sync": self.sync_status()})
        return d
