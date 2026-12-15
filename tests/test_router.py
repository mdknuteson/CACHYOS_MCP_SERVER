import pytest

from aios.errors import BudgetError, ValidationError
from aios.router import policy
from aios.router.catalog import CATALOG


def test_auto_resolves():
    assert policy.resolve("auto")


def test_unknown_route():
    with pytest.raises(ValidationError):
        policy.resolve("nope")


def test_vision_capability():
    assert all("vision" in p.tags for p in policy.resolve("vision-venice"))


def test_local_only():
    chain = policy.resolve("auto", allow_paid=False)
    assert chain and all(p.local for p in chain)


def test_budget_error():
    with pytest.raises(BudgetError):
        policy.resolve("vision-venice", allow_paid=False)


def test_config_is_source_of_truth():
    assert "grok-fast" in CATALOG.route_names
    assert CATALOG.providers["local-llama"].local
