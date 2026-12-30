import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scoring import score_rows  # noqa: E402


def test_exact_match_including_float_rounding_and_decimals():
    assert score_rows([(2,)], [(2,)]) == "exact"
    assert score_rows([(3.4999,)], [(3.5,)]) == "exact"
    assert score_rows([(Decimal("50.0"),)], [(50.0,)]) == "exact"
    assert score_rows([(222000,)], [(222000.0,)]) == "exact"


def test_extra_column_is_accepted_as_contains():
    assert score_rows([("Apex Health",)], [("Apex Health", 222000)]) == "contains"


def test_wrong_value_missing_value_or_row_count_fails():
    assert score_rows([(2,)], [(3,)]) == "fail"                      # EVAL-02 style miss
    assert score_rows([("Apex Health", 222000)], [("Apex Health",)]) == "fail"
    assert score_rows([(2,)], [(3,), (2,)]) == "fail"                # right value, wrong shape
    assert score_rows([(2,)], []) == "fail"


def test_null_values_compare():
    assert score_rows([(None,)], [(None,)]) == "exact"


def test_row_order_is_ignored_unless_ordered():
    a, b = [("x", 1), ("y", 2)], [("y", 2), ("x", 1)]
    assert score_rows(a, b) == "exact"
    assert score_rows(a, b, ordered=True) == "fail"
    assert score_rows(a, [("y", 2, "extra"), ("x", 1, "extra")]) == "contains"
    assert score_rows(a, [("x", 1), ("x", 1)]) == "fail"
