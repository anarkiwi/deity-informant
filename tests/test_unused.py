"""The values nothing observes, dropped over a module by MLIR (``cgen/unused.py``)."""

import numpy as np
import pytest

from deity_informant.cgen import func, mlir, optimizer, regions, unused

HEAD = """module {
  func.func private @io_read(i16) -> i8
  func.func private @io_write(i16, i8)
"""


@pytest.fixture(name="prefix", scope="module")
def fixture_prefix():
    """The command prefix running ``mlir-opt``; skips without it."""
    prefix = mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


def funcs_of(top):
    """``{name: function}`` of the functions ``top`` defines."""
    ops = [o for o in top.regions[0][0].ops if o.name == "func.func" and o.regions[0]]
    funcs = [func.Func(o, None) for o in ops if o.regions[0][0].ops]
    return {f.name: f for f in funcs}


def parsed(prefix, body):
    """The generic form of the functions ``body``, parsed."""
    return mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], HEAD + body + "}\n"))


def reads(_, o):
    """An ``io_read`` is made for its value alone."""
    return o.prop("callee") == "@io_read"


def calls(f):
    return [o.prop("callee")[1:] for o in f.walk() if o.name == "func.call"]


def dropped(prefix, body, discarded=reads):
    """``(functions, places)`` of ``body`` after :func:`unused.drop`."""
    top = parsed(prefix, body)
    top, places = unused.drop(list(funcs_of(top).values()), top, prefix, discarded)
    return funcs_of(top), places


ROUND = """
  func.func private @f(%a: i8, %b: i8, %c: i8) -> (i8, i8, i8) {
    %one = arith.constant 1 : i8
    %d = arith.addi %a, %one : i8
    %e = arith.addi %b, %one : i8
    return %d, %e, %c : i8, i8, i8
  }
  func.func @play(%x: i8, %y: i8) {
    %z = arith.constant 0 : i8
    %io = arith.constant -16384 : i16
    cf.br ^l(%x, %y, %z : i8, i8, i8)
  ^l(%p: i8, %q: i8, %r: i8):
    %s:3 = func.call @f(%p, %q, %r) : (i8, i8, i8) -> (i8, i8, i8)
    func.call @io_write(%io, %s#1) : (i16, i8) -> ()
    %t = arith.cmpi eq, %s#1, %z : i8
    cf.cond_br %t, ^l(%s#0, %s#1, %s#2 : i8, i8, i8), ^m
  ^m:
    return
  }
"""


def test_a_register_only_passed_round_a_loop_goes(prefix):
    """The one register the loop writes stays, known by its place, through call and loop."""
    funcs, places = dropped(prefix, ROUND)
    assert places["f"][:2] == ([1], [1])
    loop = funcs["play"].blocks[1]
    assert len(loop.args) == 1
    call, write, _, branch = loop.ops
    assert call.args == [loop.args[0][0]] and write.args[1] == call.res[0]
    assert branch.args[1:] == call.res
    assert unused.AT not in mlir.generic(funcs["f"].op)


NEVER = """
  func.func @play(%x: i8) {
    %no = arith.constant false
    %io = arith.constant -16384 : i16
    cf.cond_br %no, ^a(%x : i8), ^b(%x : i8)
  ^a(%p: i8):
    func.call @io_write(%io, %p) : (i16, i8) -> ()
    cf.br ^b(%p : i8)
  ^b(%q: i8):
    return
  }
"""


def test_a_block_a_constant_keeps_from_running_stays_whole(prefix):
    """Its write keeps its operands, and a value given to both successors stays one to the
    successor which uses it."""
    funcs, _ = dropped(prefix, NEVER)
    entry, arm, last = funcs["play"].blocks
    assert arm.ops[0].args[1] == arm.args[0][0] and not last.args
    x, no = funcs["play"].blocks[0].args[0][0], entry.ops[-1].args[0]
    assert funcs["play"].defs[no].name == "arith.constant"
    assert entry.ops[-1].args == [no, x] and not arm.ops[-1].args


READS = """
  func.func @play() {
    %io = arith.constant -12260 : i16
    %a = func.call @io_read(%io) : (i16) -> i8
    %b = func.call @io_read(%io) : (i16) -> i8
    func.call @io_write(%io, %b) : (i16, i8) -> ()
    return
  }
"""


@pytest.mark.parametrize("discarded, count", [(reads, 1), (lambda f, o: False, 2)])
def test_a_read_goes_only_where_its_value_is_all_it_makes(prefix, discarded, count):
    funcs, _ = dropped(prefix, READS, discarded)
    assert calls(funcs["play"]) == ["io_read"] * count + ["io_write"]


IDLE = """
  func.func private @leaf(%a: i8) -> i8 {
    return %a : i8
  }
  func.func private @idle(%a: i8) -> i8 {
    %b = func.call @leaf(%a) : (i8) -> i8
    return %b : i8
  }
  func.func private @spin(%a: i8) -> i8 {
    cf.br ^l
  ^l:
    %t = arith.trunci %a : i8 to i1
    cf.cond_br %t, ^l, ^m
  ^m:
    return %a : i8
  }
  func.func private @writes(%a: i8) -> i8 {
    %io = arith.constant -16384 : i16
    func.call @io_write(%io, %a) : (i16, i8) -> ()
    return %a : i8
  }
  func.func @play(%x: i8) {
    %io = arith.constant -16384 : i16
    %p = func.call @idle(%x) : (i8) -> i8
    %q = func.call @spin(%x) : (i8) -> i8
    %r = func.call @writes(%x) : (i8) -> i8
    %s = func.call @idle(%x) : (i8) -> i8
    func.call @io_write(%io, %s) : (i16, i8) -> ()
    return
  }
"""


def test_a_call_without_effect_is_made_for_its_result_only(prefix):
    """A callee of idle functions is idle; one that loops may not end, one that writes is
    observed, and the call whose result is written stays."""
    funcs = funcs_of(parsed(prefix, IDLE))
    assert unused.uncall(list(funcs.values()), reads)
    assert calls(funcs["play"]) == ["spin", "writes", "idle", "io_write"]
    assert not unused.uncall(list(funcs.values()), reads)


@pytest.mark.parametrize("predicate", ["eq", "ne"])
def test_derived_result_flags(prefix, predicate):
    """A flag is redundant only when every exit computes it from the same result column."""
    body = """
    func.func private @read(%cond: i1, %arg: i8) -> (i8, i8, i8) {
      %z = arith.constant 0 : i8
      %s = arith.constant 7 : i8
      %port = arith.constant -11264 : i16
      cf.cond_br %cond, ^yes, ^no
    ^yes:
      %a = call @io_read(%port) : (i16) -> i8
      %zero = arith.cmpi eq, %a, %z : i8
      %ext = arith.extui %zero : i1 to i8
      %sign = arith.shrui %a, %s : i8
      return %a, %ext, %sign : i8, i8, i8
    ^no:
      %other = arith.cmpi PRED, %arg, %z : i8
      %extended = arith.extui %other : i1 to i8
      %high = arith.shrui %arg, %s : i8
      return %arg, %extended, %high : i8, i8, i8
    }
    func.func private @observe(i8, i8, i8)
    func.func @play(%cond: i1, %x: i8) {
      %b, %z, %n = call @read(%cond, %x) : (i1, i8) -> (i8,i8,i8)
      call @observe(%b, %z, %n) : (i8,i8,i8) -> ()
      return
    }
    """
    mem = regions.Memory(bytes(65536), np.zeros(65536, dtype=bool), [], (0, 0))
    mod = optimizer.Module(parsed(prefix, body.replace("PRED", predicate)), mem)
    mod.prefix = prefix
    mod.drop_unused()
    read, play = mod.by_name["read"], mod.by_name["play"]
    assert calls(read) == ["io_read"] and calls(play) == ["read", "observe"]
    byte, zero, sign = play.blocks[-1].ops[-2].args
    assert play.defining(sign, "arith.shrui").args[0] == byte
    if predicate == "eq":
        assert read.gives == [0]
        test = play.defining(zero, "arith.extui").args[0]
        assert play.defining(test, "arith.cmpi").args[0] == byte
    else:
        assert read.gives == [0, 1]
        assert play.defs[zero] is play.defs[byte]
    assert not mod.forward()
