"""Scoring for the golden-dataset evaluation.

exact     the generated result matches the expected result row for row.
contains  same number of rows, and each expected row's values all appear in the matching
          generated row. This accepts a helpful extra column (company name plus its ARR)
          but not a wrong value, a missing value or a different row count.
fail      anything else.
Row order is ignored unless ordered=True (a golden question can set "ordered": True).
"""
from decimal import Decimal


def _norm(value):
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return round(value, 2)
    return value


def _rows(rows):
    return [tuple(_norm(v) for v in row) for row in rows]


def _contains(expected_row, actual_row):
    remaining = list(actual_row)
    for value in expected_row:
        if value in remaining:
            remaining.remove(value)
        else:
            return False
    return True


def _match_unordered(expected, actual):
    remaining = list(actual)
    for exp_row in expected:
        for i, act_row in enumerate(remaining):
            if _contains(exp_row, act_row):
                remaining.pop(i)
                break
        else:
            return False
    return not remaining


def score_rows(expected, actual, ordered=False):
    exp, act = _rows(expected), _rows(actual)
    if len(exp) != len(act):
        return "fail"
    if ordered:
        if exp == act:
            return "exact"
        return "contains" if all(_contains(e, a) for e, a in zip(exp, act)) else "fail"
    if sorted(exp, key=repr) == sorted(act, key=repr):
        return "exact"
    return "contains" if _match_unordered(exp, act) else "fail"
