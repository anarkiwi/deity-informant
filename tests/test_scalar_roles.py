"""Dataflow of promoted bytes outside the loop-carried state."""

from types import SimpleNamespace

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_unused import funcs_of, parsed
from deity_informant.cgen import playloop


def _module(prefix, body):
    """Mark the constant-address memory accesses in a lifted function as scalars."""
    f = funcs_of(parsed(prefix, body))["play"]
    for o in f.walk():
        if o.name in ("memref.load", "memref.store"):
            if (a := f.const_of(f.address(o))) is not None:
                f.promoted[id(o)] = ("s", a)
    state = SimpleNamespace(scalars={a for _, a in f.promoted.values()})
    return SimpleNamespace(funcs=[f], state=state, calls_do={}, frame=set())


def test_scalar_sources(prefix):
    """An edge can bring a literal or parameter to a store. A table value keeps its origin."""
    mod = _module(
        prefix,
        """
  func.func @play(%m: memref<256xi8>, %arg: i8, %cond: i1) {
    %a = arith.constant 1 : index
    %b = arith.constant 2 : index
    %c = arith.constant 3 : index
    %d = arith.constant 4 : index
    %io = arith.constant -11264 : i16
    %k = arith.constant -1 : i8
    %v = memref.load %m[%a] : memref<256xi8>
    memref.store %v, %m[%b] : memref<256xi8>
    %r = call @io_read(%io) : (i16) -> i8
    memref.store %r, %m[%c] : memref<256xi8>
    cf.cond_br %cond, ^end(%k : i8), ^end(%arg : i8)
  ^end(%x: i8):
    memref.store %x, %m[%d] : memref<256xi8>
    return
  }
""",
    )
    extra = playloop.scalar_roles(mod)
    assert extra[1]["role"] == "store_data"
    assert extra[2]["role"] == "copy_store" and extra[2]["source"] == [1]
    assert extra[3]["role"] == "io_store"
    assert extra[4]["inputs"] == ["literal", "parameter"] and extra[4]["sets"] == [255]
    mod.calls_do[1] = playloop.Cell(steps={1})
    mod.frame.add(2)
    info = playloop.info(mod.calls_do, {}, {}, extra=playloop.scalar_roles(mod))
    assert info["cells"][1]["role"] == "counter" and 2 not in info["cells"]


def test_use_through_block_arguments(prefix):
    """Track a byte through a loop but stop at loads, calls and select predicates."""
    mod = _module(
        prefix,
        """
  func.func private @choose(i8) -> i8
  func.func @play(%m: memref<256xi8>) -> i8 {
    %a = arith.constant 1 : index
    %b = arith.constant 2 : index
    %c = arith.constant 3 : index
    %d = arith.constant 4 : index
    %io = arith.constant -11264 : i16
    %x = memref.load %m[%a] : memref<256xi8>
    %y = memref.load %m[%b] : memref<256xi8>
    %v = memref.load %m[%c] : memref<256xi8>
    %one = arith.constant 1 : i8
    %zero = arith.constant 0 : i8
    cf.br ^loop(%x : i8)
  ^loop(%i: i8):
    %at = arith.index_castui %i : i8 to index
    %data = memref.load %m[%at] : memref<256xi8>
    memref.store %data, %m[%d] : memref<256xi8>
    %p = arith.cmpi eq, %v, %zero : i8
    %what = arith.select %p, %y, %data : i8
    call @io_write(%io, %what) : (i16, i8) -> ()
    %next = arith.addi %i, %one : i8
    %done = arith.cmpi eq, %next, %zero : i8
    cf.cond_br %done, ^end, ^loop(%next : i8)
  ^end:
    %unused = call @choose(%v) : (i8) -> i8
    return %y : i8
  }
""",
    )
    rows = playloop.scalar_roles(mod)
    assert rows[1]["feeds"] == ["predicate", "selector"]
    assert rows[2]["feeds"] == ["io_data", "result"] and rows[2]["regs"] == [0xD400]
    assert rows[3]["feeds"] == ["argument", "predicate"] and "regs" not in rows[3]
    assert rows[4]["role"] == "indexed_store"


def test_promoted_fields_aggregate_uses_without_overwriting_word_roles(prefix):
    """A dynamic access and a fixed element of the same field describe a single variable."""
    mod = _module(
        prefix,
        """
  func.func @play(%m: memref<256xi8>, %i: index) -> i8 {
    %a = arith.constant 6 : index
    %b = arith.constant 7 : index
    %first = memref.load %m[%a] : memref<256xi8>
    %next = memref.load %m[%i] : memref<256xi8>
    %sum = arith.addi %first, %next : i8
    memref.store %sum, %m[%b] : memref<256xi8>
    return %next : i8
  }
""",
    )
    f = mod.funcs[0]
    first, other, store = [o for o in f.walk() if o.name.startswith("memref.")]
    f.promoted = {
        id(first): ("v", 0, 1, 0),
        id(other): ("v", 0, 1, other.args[-1]),
        id(store): ("v", 0, 2, 0),
    }
    mod.state.structs = [([5, 15], [1, 2])]
    mod.elements_do = {}
    info = playloop.info({}, {}, {}, fields=playloop.field_roles(mod))
    rows = info["elements"]
    assert rows[6]["feeds"] == ["result", "store_data"]
    assert rows[7]["role"] == "computed_store"
    mod.elements_do = {(6, 7): playloop.Cell(word=(6, 7), steps={-1})}
    rows = playloop.field_roles(mod)
    assert not rows
    info = playloop.info({}, mod.elements_do, {}, fields=rows)
    assert info["elements"][6]["role"] == "counter"
