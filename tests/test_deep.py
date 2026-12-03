"""Structuring as deep as its dominator tree: deity_informant.cgen.structure.deep."""

import sys

import pytest

from deity_informant.cgen.structure import deep


def _depth(n):
    return 0 if n == 0 else 1 + _depth(n - 1)


def test_recursion_past_the_default_limit_runs_and_the_limit_is_restored():
    limit = sys.getrecursionlimit()
    assert deep(_depth, 4 * limit) == 4 * limit
    assert sys.getrecursionlimit() == limit
    with pytest.raises(RecursionError):
        _depth(4 * limit)


def test_keyword_arguments_and_exceptions_pass_through():
    assert deep(int, "ff", base=16) == 255
    with pytest.raises(ValueError):
        deep(int, "zz")
