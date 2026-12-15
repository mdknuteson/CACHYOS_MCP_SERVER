"""Resolution: requested route -> concrete provider order."""
from __future__ import annotations

from aios.errors import BudgetError, ValidationError
from aios.router.catalog import CATALOG, Provider


def resolve(requested: str, need: frozenset[str] = frozenset(), *,
            allow_paid: bool = True) -> tuple[Provider, ...]:
    """Ordered providers for a call. 'auto' defers to the config's own chain."""
    route = (requested or "auto").strip().lower()
    if route != "auto" and route not in CATALOG.route_names:
        raise ValidationError(
            f"unknown route {route!r}; try auto or {sorted(CATALOG.route_names)[:6]}"
        )
    if not CATALOG.capabilities(route) >= need:
        raise ValidationError(f"route {route!r} lacks capability {sorted(need)}")
    chain = CATALOG.chain(route)
    if not allow_paid:
        chain = tuple(p for p in chain if p.local)
    if not chain:
        raise BudgetError(f"route {route!r} has no local provider")
    return chain


def first(requested: str, need: frozenset[str] = frozenset(), **kw) -> Provider:
    return resolve(requested, need, **kw)[0]
