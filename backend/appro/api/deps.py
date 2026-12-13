"""FastAPI dependencies: context, DB session, current user."""
from __future__ import annotations

from typing import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..services.access import Access, resolve_access
from ..services.context import AppContext, get_context


def ctx_dep() -> AppContext:
    return get_context()


def session_dep(ctx: AppContext = Depends(ctx_dep)) -> Iterator[Session]:
    session = ctx.session()
    try:
        yield session
    finally:
        session.close()


def current_user(request: Request) -> str:
    """Databricks Apps forwards the identity of the signed-in user in request headers.  Without them, the
    development fallbacks (``x-appro-user`` header, « local-dev ») only exist on the local seed source :
    on a deployed source an anonymous request is refused."""
    for header in ("x-forwarded-email", "x-forwarded-preferred-username", "x-forwarded-user"):
        v = request.headers.get(header)
        if v:
            return v
    from ..config import get_settings
    if get_settings().data_source.lower() == "local":
        return request.headers.get("x-appro-user", "local-dev")
    raise HTTPException(401, "Identité absente : l'application attend les en-têtes d'identité de Databricks Apps")


_ACCESS: dict[tuple, Access] = {}
ACCESS_TABLES = ("ref_planners", "ref_delegations", "ref_articles", "ref_suppliers")


def user_access(ctx: AppContext, user: str) -> Access:
    """Rights of ``user`` (planners, delegations, roles – services/access.py), kept as long as the four tables they
    come from do not move (and for the day : a delegation starts and ends on a date).  They were worked out twice
    per request, each time from every row of the articles."""
    import datetime as dt
    token, frames = ctx.snapshot(*ACCESS_TABLES)
    admins, transport = ctx.settings.admin_emails, ctx.settings.transport_user_emails
    key = (id(ctx), user, token, dt.date.today(), frozenset(admins or ()), None if transport is None else frozenset(transport))
    hit = _ACCESS.get(key)
    if hit is None:
        hit = resolve_access(user, frames["ref_planners"], frames["ref_delegations"], frames["ref_articles"],
                             admins=admins, suppliers=frames["ref_suppliers"], transport_users=transport)
        if len(_ACCESS) > 2000:
            _ACCESS.clear()
        _ACCESS[key] = hit
    return hit


def access_dep(request: Request, ctx: AppContext = Depends(ctx_dep), user: str = Depends(current_user)) -> Access:
    """Rights of the signed-in user : those the gate of the application resolved for this request, else resolved here."""
    known = getattr(request.state, "access", None)
    if known is not None and known.user == user:
        return known
    return user_access(ctx, user)
