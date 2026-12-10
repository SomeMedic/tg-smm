from decimal import Decimal

import pytest

from app.domain.forms import estimate_cost


@pytest.mark.parametrize("model,expected", [("per_1000_comments", "0.012"), ("per_comment", "12")])
def test_explicit_verified_comment_unit_uses_actual_comment_count(model, expected):
    assert estimate_cost(
        Decimal("4"), None, {"comments": "first\nsecond\nthird"}, model
    ) == Decimal(expected)


def test_comment_price_does_not_infer_unit_or_override_quantity():
    assert estimate_cost(Decimal("4"), None, {"comments": "first\nsecond"}, "per_1000") is None
    assert estimate_cost(Decimal("4"), 100, {"comments": "first\nsecond"}, "per_comment") is None
