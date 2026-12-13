"""How long each request takes, and how many SQL statements it runs.

Every API answer carries a ``Server-Timing`` header (the browser's network tab shows it) ; a request slower than
``APPRO_SLOW_REQUEST_MS`` is logged with its route ; ``/api/health`` gives the median and the 95th percentile of the
last calls of each route.  Nothing is stored outside the process."""
from __future__ import annotations

import contextvars
import logging
import threading
from collections import deque
from typing import Any

log = logging.getLogger("appro.timing")

#: per request : ``[number of SQL statements]`` ; a list, so that the worker thread serving the route and the event
#: loop see the same counter (a context variable is copied into the thread, the object it holds is shared)
_SQL: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("appro_sql_count", default=None)
_LOCK = threading.Lock()
_ROUTES: dict[str, deque[float]] = {}
_SLOW: dict[str, int] = {}
KEEP = 200


def begin() -> list[int]:
    holder = [0]
    _SQL.set(holder)
    return holder


def count_statement(*_args: Any, **_kw: Any) -> None:
    """SQLAlchemy ``before_cursor_execute`` listener (set on the engine of the application)."""
    holder = _SQL.get()
    if holder is not None:
        holder[0] += 1


def watch(engine: Any) -> None:
    from sqlalchemy import event
    if not event.contains(engine, "before_cursor_execute", count_statement):
        event.listen(engine, "before_cursor_execute", count_statement)


def record(route: str, ms: float, statements: int, slow_ms: float) -> None:
    with _LOCK:
        if route not in _ROUTES and len(_ROUTES) >= 300:
            return
        _ROUTES.setdefault(route, deque(maxlen=KEEP)).append(ms)
        if ms >= slow_ms:
            _SLOW[route] = _SLOW.get(route, 0) + 1
    if ms >= slow_ms:
        log.warning("Requête lente : %s en %.0f ms (%d requêtes SQL)", route, ms, statements)


def _pct(xs: list[float], q: float) -> float:
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summary(top: int = 25) -> list[dict[str, Any]]:
    """The routes of this process, slowest 95th percentile first (the last ``KEEP`` calls of each)."""
    with _LOCK:
        rows = [(route, sorted(xs), _SLOW.get(route, 0)) for route, xs in _ROUTES.items() if xs]
    out = [{"route": route, "calls": len(xs), "p50_ms": round(_pct(xs, 0.5)), "p95_ms": round(_pct(xs, 0.95)), "max_ms": round(xs[-1]), "slow": slow}
           for route, xs, slow in rows]
    return sorted(out, key=lambda r: -r["p95_ms"])[:top]


def reset() -> None:
    with _LOCK:
        _ROUTES.clear()
        _SLOW.clear()
