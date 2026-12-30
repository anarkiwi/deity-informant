"""Portable lowering of instance constants through MLIR's verifier."""

from itertools import count
from types import SimpleNamespace

import numpy as np
import pytest
from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import

from deity_informant.cgen import mlir
from deity_informant.cgen.portable_tables import Tables


def family(element):
    return mlir.Op(
        "arith.kfam",
        ["%result"],
        ["%instance"],
        "",
        [],
        (("i8",), (element,)),
        where='"source":8:2',
    )


def test_intern_by_type_and_contents():
    tables = Tables(reserved=["lookup_0", "lookup_2"])
    names = (f"%v{i}" for i in count())

    def symbol(element, values):
        f = SimpleNamespace(ktabs={"%result": np.array(values)})
        return tables.lower(f, family(element), names.__next__)[0].prop("name")

    assert symbol("i8", [1, 2]) == symbol("i8", [1, 2]) == "@lookup_1"
    assert symbol("i16", [1, 2]) == "@lookup_3"
    assert symbol("i8", [2, 1]) == "@lookup_4"
    assert len(tables.globals) == 3


@pytest.mark.parametrize("width", [1, 8, 16])
def test_verified_load(prefix, width):
    element = f"i{width}"
    values = np.zeros(256, dtype=np.int64)
    values[255] = (1 << width) - 1
    f = SimpleNamespace(ktabs={"%result": values})
    tables = Tables()
    op = family(element)
    get, cast, load = tables.lower(f, op, iter(["%table", "%offset"]).__next__)
    assert get.where == cast.where == load.where == op.where
    assert cast.name == "arith.index_castui"
    assert load.res == op.res
    table = tables.globals[0]
    assert table.prop("constant") == ""
    assert table.prop("sym_visibility") == "private"
    assert table.ints("initial_value") == values.tolist()

    source = f"""module {{
      {mlir.generic(table)}
      func.func @f(%instance: i8) -> {element} {{
        {mlir.generic(get)}
        {mlir.generic(cast)}
        {mlir.generic(load)}
        return %result : {element}
      }}
    }}"""
    verified = mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], source))
    (read,) = [
        o for o in verified.regions[0][0].ops[1].regions[0][0].ops if o.name == "memref.load"
    ]
    assert read.where == op.where
    assert read.types == ([f"memref<256x{element}>", "index"], [element])


def test_constant_family():
    tables = Tables()
    f = SimpleNamespace(ktabs={"%result": np.full(256, 27)})
    op = family("i8")
    (constant,) = tables.lower(f, op, iter(()).__next__)
    assert constant.name == "arith.constant"
    assert constant.int_prop("value") == 27
    assert constant.where == op.where
    assert not tables.globals
