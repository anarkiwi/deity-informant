"""The LLVM InstCombine round trip (``cgen/llvmopt.py``): lowering, recovery and the printer's
reading of the forms it returns."""

import json
import re

import numpy as np
import pytest
from deity_informant_emitc.ir import Block

from llvm_irbridge import LLVM, replay

from deity_informant.cgen import experiment, func, llvmopt, mlir

ORIG = """"builtin.module"() ({
  "memref.global"() <{sym_name = "M", sym_visibility = "private", type = memref<65536xi8>}> : () -> () loc("<stdin>":2:3)
  "func.func"() <{function_type = (i16) -> (), sym_name = "trap", sym_visibility = "private"}> ({
  }) : () -> () loc("<stdin>":4:3)
  "func.func"() <{function_type = (i8, i8) -> (i8, i16), sym_name = "g", sym_visibility = "private"}> ({
  ^bb0(%arg0: i8 loc("<stdin>":5:1), %arg1: i8 loc("<stdin>":5:2)):
    %0 = "arith.constant"() <{value = 7 : i16}> : () -> i16 loc(unknown)
    "func.return"(%arg0, %0) : (i8, i16) -> () loc("0x1000"("1:1"))
  }) : () -> () loc("<stdin>":5:3)
  "func.func"() <{function_type = (i8, i8) -> i8, sym_name = "f"}> ({
  ^bb0(%a: i8, %b: i8):
    %g = "memref.get_global"() <{name = @M}> : () -> memref<65536xi8> loc("<stdin>":9:9)
    %1 = "arith.constant"() <{value = 4096 : index}> : () -> index loc(unknown)
    %2 = "memref.load"(%g, %1) : (memref<65536xi8>, index) -> i8 loc("0x1002"("1:2"))
    %3 = "arith.addi"(%2, %a) : (i8, i8) -> i8 loc("0x1004"("1:3"))
    %4:2 = "func.call"(%3, %b) <{callee = @g, no_inline}> {site = 5 : i32} : (i8, i8) -> (i8, i16) loc(callsite("0x1006"("1:4") at "0x2000"("2:1")))
    "memref.store"(%4#0, %g, %1) : (i8, memref<65536xi8>, index) -> () loc("0x1008"("1:5"))
    %5 = "arith.cmpi"(%3, %a) <{predicate = 9 : i64}> : (i8, i8) -> i1 loc("0x100a"("1:6"))
    "cf.cond_br"(%5, %3)[^bb1, ^bb2] <{operandSegmentSizes = array<i32: 1, 1, 0>}> : (i1, i8) -> () loc("0x100c"("1:7"))
  ^bb1(%6: i8):
    "func.return"(%6) : (i8) -> () loc("0x100e"("1:8"))
  ^bb2:
    "func.return"(%a) : (i8) -> () loc("0x1010"("1:9"))
  }) : () -> () loc("<stdin>":8:3)
}) : () -> () loc("<stdin>":1:1)
"""


@pytest.fixture(name="lowered", scope="module")
def fixture_lowered():
    """``(text, table)`` of :data:`ORIG` lowered."""
    return llvmopt.lower(ORIG)


def number(table, where):
    """The location number of location text ``where``."""
    return table.locs.index(where) + 1


def test_provenance_only_attaches_to_imported_operations():
    fn = mlir.parse(ORIG).regions[0][0].ops[-1]
    loaded = next(op for op in fn.walk() if op.name == "memref.load")
    assert loaded.pc == 0x1002 and loaded.loc == ((0x1002, "1:2"),)
    generated = mlir.Op("arith.trunci", ["%lo"], ["%word"], "", [], where=loaded.where)
    assert generated.pc is None and not generated.loc


def test_fused_location_chain_is_its_first_part():
    """A location LLVM fused from several reads as its first part's chain, the call sites an
    inlined operation came through included."""
    inlined = 'callsite("0x19a1"("15:54") at "0x142b"("5:30"))'
    other = 'callsite("0x199e"("15:51") at "0x142b"("5:30"))'
    chain = ((0x19A1, "15:54"), (0x142B, "5:30"))
    assert mlir._chain(f"fused[{inlined}, {other}]") == chain
    assert mlir._chain(f"fused[{inlined}]") == chain
    assert mlir._chain('fused["0x1000"("1:1"), "0x1002"("1:2")]') == ((0x1000, "1:1"),)
    assert mlir._chain("fused[]") == ()
    assert mlir._chain(f'"tables:19"({inlined})') == chain
    assert mlir._chain(f'"words:55"(fused[{inlined}, {other}])') == chain


def test_lowering_makes_memory_calls_and_numbers_locations(lowered):
    text, table = lowered
    assert "memref" not in text.replace("memref.global", "")
    assert '"func.call"(%1) <{callee = @__ld.M}> : (index) -> i8' in text
    assert '"func.call"(%4#0, %1) <{callee = @__st.M}> : (i8, index) -> ()' in text
    assert 'sym_name = "__ld.M"' in text and 'sym_name = "__st.M"' in text
    assert "{site" not in text and re.findall(r"loc\((.*?)\)", text) == [
        f'"o":{n}:1' for n in range(1, len(table.locs) + 1)
    ]
    call = number(table, 'callsite("0x1006"("1:4") at "0x2000"("2:1"))')
    assert table.names[call - 1] == "func.call"
    assert table.props[call - 1] == "callee = @g, no_inline"
    assert table.attrs[call - 1] == "{site = 5 : i32}"
    assert table.names[number(table, '"0x1002"("1:2")') - 1] == "memref.load"
    assert table.gets == {"f": {"M": '"<stdin>":9:9'}}
    assert table.close == '}) : () -> () loc("<stdin>":1:1)'
    assert table.funcs["f"][1] == '}) : () -> () loc("<stdin>":8:3)'
    branch = number(table, '"0x100c"("1:7")')
    assert table.branches[branch] == (
        number(table, '"0x100e"("1:8")'),
        number(table, '"0x1010"("1:9")'),
    )


def llvm_func(table, name, body, args="%a: i8, %b: i8", ftype="i8 (i8, i8)"):
    """An imported ``llvm`` module holding function ``name`` of ``body`` (with ``{N:where}``
    standing for the location number of location text ``where``)."""
    body = re.sub(r"\{N:(.*?)\}", lambda m: f'loc("o":{number(table, m.group(1))}:1)', body)
    return f""""builtin.module"() ({{
  "llvm.func"() <{{function_type = !llvm.func<{ftype}>, sym_name = "{name}"}}> ({{
  ^bb0({args}):
{body}
  }}) : () -> ()
}}) : () -> ()
"""


def recovered(table, body, name="f", **kw):
    """The parsed recovered function of :func:`llvm_func`."""
    out = llvmopt.recover(llvm_func(table, name, body, **kw), table)
    top = mlir.parse(out)
    return next(o for o in top.regions[0][0].ops if o.prop("sym_name") == name), out


def ops(fn):
    """The operations of ``fn``, in order."""
    return [o for b in fn.regions[0] for o in b.ops]


def test_recovery_restores_dialects_locations_and_attributes(lowered):
    _, table = lowered
    body = """
    %c = "llvm.mlir.constant"() <{value = 4096 : i64}> : () -> i64
    %t = "llvm.mlir.constant"() <{value = true}> : () -> i1
    %0 = "llvm.call"(%c) <{callee = @__ld.M}> : (i64) -> i8 {N:"0x1002"("1:2")}
    %1 = "llvm.or"(%0, %a) <{isDisjoint}> : (i8, i8) -> i8 {N:"0x1004"("1:3")}
    %2 = "llvm.call"(%1, %b) <{callee = @g}> : (i8, i8) -> !llvm.struct<(i8, i16)> {N:callsite("0x1006"("1:4") at "0x2000"("2:1"))}
    %3 = "llvm.extractvalue"(%2) <{position = array<i64: 0>}> : (!llvm.struct<(i8, i16)>) -> i8
    %f = "llvm.freeze"(%3) : (i8) -> i8
    "llvm.call"(%f, %c) <{callee = @__st.M}> : (i8, i64) -> () {N:"0x1008"("1:5")}
    %4 = "llvm.icmp"(%1, %a) <{predicate = 9 : i64}> : (i8, i8) -> i1 {N:"0x100a"("1:6")}
    %5 = "llvm.xor"(%4, %t) : (i1, i1) -> i1 loc("o":0:0)
    %6 = "llvm.zext"(%1) <{nonNeg}> : (i8) -> i64 loc(unknown)
    %7 = "llvm.trunc"(%6) : (i64) -> i16 loc(unknown)
    %8 = "llvm.sext"(%5) : (i1) -> i8 loc(unknown)
    "llvm.cond_br"(%4, %8)[^bb1, ^bb2] <{operandSegmentSizes = array<i32: 1, 1, 0>}> : (i1, i8) -> () {N:"0x100c"("1:7")}
  ^bb1(%9: i8):
    "llvm.return"(%9) : (i8) -> () {N:"0x100e"("1:8")}
  ^bb2:
    "llvm.return"(%a) : (i8) -> () {N:"0x1010"("1:9")}"""
    fn, out = recovered(table, body)
    by = {o.name: o for o in ops(fn)}
    assert by["memref.load"].loc == ((0x1002, "1:2"),) and by["memref.load"].args[1] == "%c"
    assert by["memref.get_global"].where == '"<stdin>":9:9'
    assert by["arith.addi"].loc == ((0x1004, "1:3"),)
    call = by["func.call"]
    assert call.res == ["%2#0", "%2#1"] and call.loc == ((0x1006, "1:4"), (0x2000, "2:1"))
    assert "no_inline" in call.props and call.int_prop("site") == 5
    store = by["memref.store"]
    assert store.args[::2] == ["%2#0", "%c"] and store.args[1] == by["memref.get_global"].res[0]
    assert by["arith.cmpi"].int_prop("predicate") == 9
    assert by["arith.xori"].loc == ((0x100A, "1:6"),)
    assert by["arith.extsi"].loc == ((0x100C, "1:7"),)
    casts = [o.types for o in ops(fn) if o.name == "arith.index_castui"]
    assert casts == [(["i8"], ["index"]), (["index"], ["i16"])]
    assert by["arith.constant"].types[1] in (["index"], ["i1"])
    assert '"func.func"() <{function_type = (i8, i8) -> i8, sym_name = "f"}>' in out
    assert "__ld" not in out and "memref.global" in out and "llvm." not in out
    assert out.rstrip().endswith('}) : () -> () loc("<stdin>":1:1)')


def test_multi_result_function_and_struct_values(lowered):
    _, table = lowered
    body = """
    %p = "llvm.mlir.poison"() : () -> !llvm.struct<(i8, i16)>
    %z = "llvm.mlir.zero"() : () -> !llvm.struct<(i8, i16)>
    %k = "llvm.mlir.constant"() <{value = 7 : i16}> : () -> i16
    %c = "llvm.icmp"(%arg0, %arg1) <{predicate = 6 : i64}> : (i8, i8) -> i1
    %0 = "llvm.insertvalue"(%p, %arg0) <{position = array<i64: 0>}> : (!llvm.struct<(i8, i16)>, i8) -> !llvm.struct<(i8, i16)>
    %1 = "llvm.insertvalue"(%0, %k) <{position = array<i64: 1>}> : (!llvm.struct<(i8, i16)>, i16) -> !llvm.struct<(i8, i16)>
    %2 = "llvm.select"(%c, %1, %z) : (i1, !llvm.struct<(i8, i16)>, !llvm.struct<(i8, i16)>) -> !llvm.struct<(i8, i16)>
    "llvm.switch"(%arg0, %2, %p)[^bb1, ^bb1, ^bb2] <{case_operand_segments = array<i32: 1, 0>, case_values = dense<[3, 4]> : vector<2xi8>, operandSegmentSizes = array<i32: 1, 1, 1>}> : (i8, !llvm.struct<(i8, i16)>, !llvm.struct<(i8, i16)>) -> () {N:"0x1000"("1:1")}
  ^bb1(%s: !llvm.struct<(i8, i16)>):
    "llvm.return"(%s) : (!llvm.struct<(i8, i16)>) -> () {N:"0x1000"("1:1")}
  ^bb2:
    "llvm.unreachable"() : () -> ()"""
    fn, _ = recovered(
        table,
        body,
        "g",
        args="%arg0: i8, %arg1: i8",
        ftype="struct<(i8, i16)> (i8, i8)",
    )
    blocks = fn.regions[0]
    assert [t for _, t in blocks[1].args] == ["i8", "i16"]
    sw = blocks[0].ops[-1]
    assert sw.name == "cf.switch" and [e[2] for e in sw.edges()] == [None, 3, 4]
    assert [len(e[1]) for e in sw.edges()] == [2, 2, 0]
    assert [o.name for o in blocks[0].ops].count("arith.select") == 2
    ret = blocks[1].ops[-1]
    assert ret.name == "func.return" and ret.args == [a for a, _ in blocks[1].args]
    assert blocks[2].ops[-1].name == "func.return" and len(blocks[2].ops[-1].args) == 2
    f = func.Func(fn, None)
    a, b = np.meshgrid(np.arange(256), np.arange(256))
    want = np.where(a < b, a, 0)
    edge = sw.edges()[0][1]
    got = f.evaluate(sw.args[edge[0]], {"%arg0": a, "%arg1": b}, {})
    assert (got == want).all()


def test_unrecoverable_operations_raise(lowered):
    _, table = lowered
    with pytest.raises(ValueError, match="llvm.fadd"):
        recovered(
            table,
            '    %0 = "llvm.fadd"(%a, %b) : (i8, i8) -> i8\n    "llvm.return"(%0) : (i8) -> ()',
        )
    with pytest.raises(ValueError, match="umul.with.overflow"):
        recovered(
            table,
            '    %0 = "llvm.intr.umul.with.overflow"(%a, %b) : (i8, i8) -> !llvm.struct<(i8, i1)>\n'
            '    "llvm.return"(%a) : (i8) -> ()',
        )


def s8(x):
    """``x`` as signed bytes."""
    return (x ^ 0x80) - 0x80


#: Each intrinsic's operand count and its value on bytes ``a``, ``b`` (and ``b`` as a third).
INTRINSICS = {
    "smax": (2, lambda a, b: np.maximum(s8(a), s8(b))),
    "smin": (2, lambda a, b: np.minimum(s8(a), s8(b))),
    "umax": (2, np.maximum),
    "umin": (2, np.minimum),
    "abs": (1, lambda a, b: np.abs(s8(a))),
    "fshl": (3, lambda a, b: _fsh(a, b, True)),
    "fshr": (3, lambda a, b: _fsh(a, b, False)),
    "uadd.sat": (2, lambda a, b: np.minimum(a + b, 255)),
    "usub.sat": (2, lambda a, b: np.maximum(a - b, 0)),
    "sadd.sat": (2, lambda a, b: np.clip(s8(a) + s8(b), -128, 127)),
    "ssub.sat": (2, lambda a, b: np.clip(s8(a) - s8(b), -128, 127)),
    "ctpop": (1, lambda a, b: np.vectorize(lambda x: bin(x).count("1"))(a)),
    "ctlz": (1, lambda a, b: np.vectorize(lambda x: 8 - int(x).bit_length())(a)),
    "cttz": (
        1,
        lambda a, b: np.vectorize(lambda x: (int(x) & -int(x)).bit_length() - 1 if x else 8)(a),
    ),
    "bitreverse": (1, lambda a, b: np.vectorize(lambda x: int(f"{x:08b}"[::-1], 2))(a)),
    "ucmp": (2, lambda a, b: np.sign(a - b)),
    "scmp": (2, lambda a, b: np.sign(s8(a) - s8(b))),
}


def _fsh(a, b, left):
    """``fshl(a, b, b)`` or ``fshr(a, b, b)`` on bytes."""
    s = b % 8
    wide = (a << 8) | b
    return ((wide << s) >> 8) & 0xFF if left else (wide >> s) & 0xFF


def evaluated(table, body, a, b, ftype="i8 (i8, i8)"):
    """The value function ``f`` of ``body`` returns for each ``a``, ``b``."""
    fn, _ = recovered(table, body, ftype=ftype)
    f = func.Func(fn, None)
    ret = fn.regions[0][-1].ops[-1]
    return f.evaluate(ret.args[0], {"%a": a, "%b": b}, {})


@pytest.mark.parametrize("name", sorted(INTRINSICS))
def test_intrinsic_expansions(lowered, name):
    _, table = lowered
    n, ref = INTRINSICS[name]
    args = ", ".join(["%a", "%b", "%b"][:n])
    types = ", ".join(["i8"] * n)
    body = f"""
    %0 = "llvm.intr.{name}"({args}) : ({types}) -> i8 {{N:"0x1000"("1:1")}}
    "llvm.return"(%0) : (i8) -> () {{N:"0x1000"("1:1")}}"""
    a, b = np.meshgrid(np.arange(256), np.arange(256))
    got = evaluated(table, body, a, b)
    assert (got == ref(a, b) & 0xFF).all()


@pytest.mark.parametrize(
    "name,ref",
    [
        ("uadd", lambda a, b: a + b > 255),
        ("usub", lambda a, b: a < b),
        ("sadd", lambda a, b: abs(s8(a) + s8(b) + 0.5) > 128),
        ("ssub", lambda a, b: abs(s8(a) - s8(b) + 0.5) > 128),
    ],
)
def test_overflow_intrinsics(lowered, name, ref):
    _, table = lowered
    st = "!llvm.struct<(i8, i1)>"
    body = f"""
    %0 = "llvm.intr.{name}.with.overflow"(%a, %b) : (i8, i8) -> {st} {{N:"0x1000"("1:1")}}
    %1 = "llvm.extractvalue"(%0) <{{position = array<i64: 1>}}> : ({st}) -> i1
    %2 = "llvm.extractvalue"(%0) <{{position = array<i64: 0>}}> : ({st}) -> i8
    %3 = "llvm.zext"(%1) : (i1) -> i8
    %4 = "llvm.shl"(%3, %3) : (i8, i8) -> i8
    %5 = "llvm.xor"(%2, %4) : (i8, i8) -> i8
    "llvm.return"(%5) : (i8) -> () {{N:"0x1000"("1:1")}}"""
    a, b = np.meshgrid(np.arange(256), np.arange(256))
    op = np.add if name[1:] == "add" else np.subtract
    want = (op(a, b) & 0xFF) ^ (ref(a, b).astype(np.int64) << 1)
    assert (evaluated(table, body, a, b) == want).all()


def test_bswap_and_signed_operations(lowered):
    _, table = lowered
    body = """
    %0 = "llvm.zext"(%a) : (i8) -> i16
    %1 = "llvm.zext"(%b) : (i8) -> i16
    %k = "llvm.mlir.constant"() <{value = 8 : i16}> : () -> i16
    %2 = "llvm.shl"(%1, %k) : (i16, i16) -> i16
    %3 = "llvm.or"(%2, %0) : (i16, i16) -> i16
    %4 = "llvm.intr.bswap"(%3) : (i16) -> i16
    %5 = "llvm.ashr"(%4, %k) : (i16, i16) -> i16
    %6 = "llvm.sext"(%a) : (i8) -> i16
    %7 = "llvm.xor"(%5, %6) : (i16, i16) -> i16
    %8 = "llvm.trunc"(%7) : (i16) -> i8
    "llvm.return"(%8) : (i8) -> () {N:"0x1000"("1:1")}"""
    a, b = np.meshgrid(np.arange(256), np.arange(256))
    want = ((s8(a) >> 0) ^ s8(a)) & 0xFF
    assert (evaluated(table, body, a, b) == want).all()


def test_branch_successors_restored(lowered):
    _, table = lowered
    body = """
    %0 = "llvm.icmp"(%a, %b) <{predicate = 6 : i64}> : (i8, i8) -> i1 {N:"0x100a"("1:6")}
    "llvm.cond_br"(%0, %a)[^bb2, ^bb1] <{operandSegmentSizes = array<i32: 1, 0, 1>}> : (i1, i8) -> () {N:"0x100c"("1:7")}
  ^bb1(%9: i8):
    "llvm.return"(%9) : (i8) -> () {N:"0x100e"("1:8")}
  ^bb2:
    "llvm.return"(%a) : (i8) -> () {N:"0x1010"("1:9")}"""
    fn, _ = recovered(table, body)
    br = fn.regions[0][0].ops[-1]
    assert br.name == "cf.cond_br" and br.succs == ["bb1", "bb2"]
    assert br.ints("operandSegmentSizes") == [1, 1, 0]
    f = func.Func(fn, None)
    a, b = np.meshgrid(np.arange(256), np.arange(256))
    assert (f.evaluate(br.args[0], {"%a": a, "%b": b}, {}) == (a >= b)).all()


def test_printer_reads_signed_and_min_max_forms():
    text = """"builtin.module"() ({
  "func.func"() <{function_type = (i8, i8) -> i8, sym_name = "f"}> ({
  ^bb0(%a: i8, %b: i8):
    %k = "arith.constant"() <{value = 3 : i8}> : () -> i8
    %m = "arith.constant"() <{value = 100 : i8}> : () -> i8
    %0 = "arith.minui"(%a, %k) : (i8, i8) -> i8
    %1 = "arith.maxui"(%0, %k) : (i8, i8) -> i8
    %2 = "arith.remui"(%m, %k) : (i8, i8) -> i8
    %3 = "arith.shrsi"(%m, %k) : (i8, i8) -> i8
    %4 = "arith.extsi"(%1) : (i8) -> i16
    %5 = "arith.maxsi"(%a, %b) : (i8, i8) -> i8
    "func.return"(%5) : (i8) -> ()
  }) : () -> ()
}) : () -> ()
"""
    f = func.Func(mlir.parse(text).regions[0][0].ops[0], None)
    assert f.iv("%0") == (0, 3) and f.iv("%1") == (3, 3) and f.iv("%2") == (0, 2)
    assert f.iv("%3") == (12, 12) and f.iv("%4") == (3, 3) and f.iv("%5") == (0, 255)
    for name in ("%2", "%3"):
        assert f.evaluate(name, {}, {}) == {"%2": 1, "%3": 12}[name]


def test_signed_intervals_bound_branches():
    assert func.solution(4, 0xFF, 8) == (0, 0x7F)
    assert func.solution(2, 0, 8) == (0x80, 0xFF)
    assert func.solution(2, 5, 8) is None and func.solution(6, 5, 8) == (0, 4)


@pytest.fixture(name="prefix", scope="module")
def fixture_prefix():
    """The command prefix running the MLIR and LLVM tools; skips without them."""
    prefix = mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


SHIFTS = """"builtin.module"() ({
  "memref.global"() <{sym_name = "M", sym_visibility = "private", type = memref<65536xi8>}> : () -> () loc("<stdin>":2:3)
  "func.func"() <{function_type = (i8) -> (i8, i8), sym_name = "f", sym_visibility = "private"}> ({
  ^bb0(%a: i8):
    %g = "memref.get_global"() <{name = @M}> : () -> memref<65536xi8> loc("<stdin>":3:1)
    %one = "arith.constant"() <{value = 1 : i8}> : () -> i8 loc(unknown)
    %i = "arith.constant"() <{value = 53248 : index}> : () -> index loc(unknown)
    %0 = "arith.shrui"(%a, %one) : (i8, i8) -> i8 loc("0x1000"("1:1"))
    %1 = "arith.shrui"(%0, %one) : (i8, i8) -> i8 loc("0x1001"("1:2"))
    %2 = "arith.shrui"(%1, %one) : (i8, i8) -> i8 loc("0x1002"("1:3"))
    %3 = "arith.shrui"(%2, %one) : (i8, i8) -> i8 loc("0x1003"("1:4"))
    %4 = "memref.load"(%g, %i) : (memref<65536xi8>, index) -> i8 loc("0x1004"("1:5"))
    "memref.store"(%3, %g, %i) : (i8, memref<65536xi8>, index) -> () loc("0x1006"("1:6"))
    %5 = "memref.load"(%g, %i) : (memref<65536xi8>, index) -> i8 loc("0x1008"("1:7"))
    "func.return"(%4, %5) : (i8, i8) -> () loc("0x100a"("1:8"))
  }) : () -> () loc("<stdin>":3:3)
  "func.func"() <{function_type = (i8) -> i8, sym_name = "main"}> ({
  ^bb0(%a: i8):
    %0:2 = "func.call"(%a) <{callee = @f, no_inline}> : (i8) -> (i8, i8) loc("0x2000"("2:1"))
    "func.return"(%0#1) : (i8) -> () loc("0x2002"("2:2"))
  }) : () -> () loc("<stdin>":9:3)
}) : () -> () loc("<stdin>":1:1)
"""


#: Each access of ``f`` may reach a device.
DEVICE = {"f": [(".d", 0, 0xFFFF)] * 3}


def test_a_load_reads_what_was_stored_unless_a_device_may(prefix):
    """A load of a byte just stored is the value stored, and a store another overwrites goes,
    but every access that may reach a device stays, in order."""
    again = SHIFTS.replace(
        '"func.return"(%4, %5)',
        '"memref.store"(%a, %g, %i) : (i8, memref<65536xi8>, index) -> () loc("0x1009"("1:9"))\n'
        '    "func.return"(%4, %5)',
    )
    kept = {}
    for device in (None, {"f": [(".d", 0, 0xFFFF)] * 4}):
        body = ops(mlir.parse(llvmopt.combined(again, prefix, device=device)).regions[0][0].ops[1])
        kept[bool(device)] = [
            (o.name[7:], o.pc) for o in body if o.name.startswith("memref.") and o.pc
        ]
        value = [o for o in body if o.name == "arith.shrui"][-1].res[0]
        assert (body[-1].args[1] == value) is not bool(device)
    assert kept[False] == [("load", 0x1004), ("store", 0x1009)]
    assert kept[True] == [("load", 0x1004), ("store", 0x1006), ("load", 0x1008), ("store", 0x1009)]


def test_shift_chain_folds_end_to_end(prefix):
    out = llvmopt.combined(SHIFTS, prefix, device=DEVICE, pure={})
    top = mlir.parse(out)
    f, main = top.regions[0][0].ops[1:3]
    body = ops(f)
    shifts = [o for o in body if o.name == "arith.shrui"]
    assert len(shifts) == 1 and shifts[0].pc in range(0x1000, 0x1004)
    k = next(o for o in body if o.res == [shifts[0].args[1]])
    assert k.int_prop("value") == 4
    mem = [(o.name, o.pc) for o in body if o.name.startswith("memref.") and o.pc]
    assert mem == [("memref.load", 0x1004), ("memref.store", 0x1006), ("memref.load", 0x1008)]
    call = ops(main)[0]
    assert call.res == ["%0#0", "%0#1"] and "no_inline" in call.props
    assert body[-1].name == "func.return" and len(body[-1].args) == 2


#: A switch into both blocks of a cycle, whose exit test goes back to either; ``once`` and
#: ``nested`` have one-headed cycles, ``inside`` one entered twice within one entered once.
ENTWINED = """define i8 @twice(i8 %x) {
  switch i8 %x, label %out [
    i8 1, label %a
    i8 2, label %b
  ]
a:
  %p = phi i8 [ %x, %0 ], [ %q, %b ], [ 7, %c ]
  %n = add i8 %p, 1
  br label %b
b:
  %q = phi i8 [ %x, %0 ], [ %n, %a ], [ 9, %c ]
  %t = icmp ult i8 %q, 100
  br i1 %t, label %a, label %c
c:
  switch i8 %q, label %out [
    i8 100, label %a
    i8 101, label %b
  ]
out:
  %r = phi i8 [ 0, %0 ], [ %q, %c ]
  ret i8 %r
}

define i8 @once(i8 %x) {
  br label %a
a:
  %p = phi i8 [ %x, %0 ], [ %n, %a ]
  %n = add i8 %p, 1
  %t = icmp ult i8 %n, 100
  br i1 %t, label %a, label %out
out:
  ret i8 %n
}

define void @nested(i1 %x) {
  br label %a
a:
  br label %b
b:
  br i1 %x, label %b, label %c
c:
  br i1 %x, label %a, label %out
out:
  ret void
}

define void @inside(i1 %x) {
  br label %a
a:
  br i1 %x, label %b, label %c
b:
  br i1 %x, label %c, label %a
c:
  br i1 %x, label %b, label %out
out:
  ret void
}
"""


def test_cycles_entered_at_several_blocks_get_one_head(prefix):
    """They do whatever their terminators, and the other functions stay as they are."""

    def bodies(text):
        text = re.sub(r" *; preds = .*", "", text)
        return dict(re.findall(r"(?ms)^define [^\n]*@(\w+)\([^\n]*\n(.*?)^\}", text))

    assert llvmopt.entwined(ENTWINED) == {"twice", "inside"}
    out = llvmopt.headed(ENTWINED, prefix)
    assert not llvmopt.entwined(out)
    was, now = bodies(mlir.run(prefix, ["opt", "-S", "-passes=verify"], ENTWINED)), bodies(out)
    assert {f for f in was if was[f] != now[f]} == {"twice", "inside"}


def test_a_module_of_one_headed_cycles_runs_no_tool():
    """Its text is given back."""
    text = ENTWINED[ENTWINED.index("define i8 @once") : ENTWINED.index("define void @inside")]
    assert llvmopt.headed(text, ["no-such-tool"]) is text


def test_operations_are_equal_to_themselves_alone():
    """Two of one text differ, and comparing those of blocks that hold each other ends."""

    def loop():
        block = Block(name="b")
        block.ops.append(mlir.Op("cf.br", [], [], "", [], parent=block, succs=["b"]))
        return block

    a, b = loop(), loop()
    assert a != b and a.ops[0] != b.ops[0]
    assert [*a.ops, *b.ops].index(b.ops[0]) == 1


RANGED = SHIFTS.replace(
    '"func.return"(%4, %5) : (i8, i8) -> () loc("0x100a"("1:8"))',
    """%ten = "arith.constant"() <{value = 10 : i8}> : () -> i8 loc(unknown)
    %6 = "arith.cmpi"(%4, %ten) <{predicate = 6 : i64}> : (i8, i8) -> i1 loc("0x1009"("1:9"))
    %7 = "arith.extui"(%6) : (i1) -> i8 loc("0x1009"("1:9"))
    "func.return"(%7, %5) : (i8, i8) -> () loc("0x100a"("1:8"))""",
)


def test_load_ranges_fold_end_to_end(prefix):
    """A load's interval is its call's ``range``: a compare it decides folds, and the call
    comes back as the load of its global, dead once nothing reads it."""
    low, _ = llvmopt.lower(RANGED, {"f": [(0, 9), None]})
    assert "@__ld.M.r0_9" in low and "#llvm.constant_range<i8, 0, 10>" in low
    assert llvmopt.lower(RANGED, {"f": [(0, 0xFF), None]})[0].count("constant_range") == 0
    f = (
        mlir.parse(llvmopt.combined(RANGED, prefix, {"f": [(0, 9), None]}, DEVICE))
        .regions[0][0]
        .ops[1]
    )
    body = ops(f)
    assert not [o for o in body if o.name == "arith.cmpi"]
    ret = body[-1]
    one = next(o for o in body if o.res == [ret.args[0]])
    assert one.name == "arith.constant" and one.int_prop("value") == 1
    loads = [o for o in body if o.name == "memref.load"]
    assert [o.pc for o in loads] == [0x1008]
    unfolded = ops(mlir.parse(llvmopt.combined(RANGED, prefix, None, DEVICE)).regions[0][0].ops[1])
    assert [o for o in unfolded if o.name == "arith.cmpi"]
    assert [o.pc for o in unfolded if o.name == "memref.load"] == [0x1004, 0x1008]


ENDLESS = """
@M = external global [0 x i8]
declare i16 @__word(i8, i8)
define void @play(i8 %a) {
  %x = load i8, ptr getelementptr (i8, ptr @M, i64 4096), align 1
  %y = call i8 @step(i8 %x) #0
  store i8 %y, ptr getelementptr (i8, ptr @M, i64 4096), align 1
  store i8 7, ptr getelementptr (i8, ptr @M, i64 8192), align 1
  %address = call i16 @__word(i8 %y, i8 %x)
  %n = zext i16 %address to i64
  %p = getelementptr i8, ptr @M, i64 %n
  store i8 1, ptr %p, align 1
  ret void
}
define i8 @step(i8 %v) {
  %r = CALL
  ret i8 %r
}
attributes #0 = { noinline }
"""


def test_a_loop_takes_the_bytes_no_other_store_reaches(prefix):
    """The byte stepped is a value the loop's head takes and passes back; one the indexed
    store may reach stays in memory, and with no bound known both do."""
    play = ENDLESS.replace("CALL", "add i8 %v, 3")

    def loop_of(reach):
        text = llvmopt.endless(play, "play", reach, prefix)
        return mlir.Values(llvmopt.loops(text, prefix)[llvmopt.MAIN])

    loop = loop_of({0: (0x2000, 0x20FF)})
    (start,) = (o.prop("callee") for o in loop.walk() if o.name == "llvm.call")
    assert start.strip('@"') == "cell.4096"
    ((head, ways),) = ((a, w) for a, w in loop.arg_src.items() if loop.types[a] == "i8")
    passed = [o.args[i] for o, i, _ in ways]
    step = next(d for v in passed if (d := loop.defining(v, "arith.addi")))
    assert step.args[0] == head and loop.const_of(step.args[1]) == 3
    kept = loop_of({})
    assert not any(o.name == "llvm.call" for o in kept.walk())


def test_a_store_that_may_reach_a_device_keeps_bytes_in_memory(prefix):
    """One left a call takes the bytes it may reach from the loop's values as a plain one does."""
    call = "call void @__st.M.d(i8 1, i64 %n)"
    play = ENDLESS.replace("CALL", "add i8 %v, 3").replace("store i8 1, ptr %p, align 1", call)
    play += "declare void @__st.M.d(i8, i64)\n"
    assert f"@{llvmopt.CELL}" not in llvmopt.endless(play, "play", {}, prefix)


def test_no_loop_where_a_call_is_left(prefix):
    """A function that calls itself cannot be inlined."""
    assert (
        llvmopt.endless(ENDLESS.replace("CALL", "call i8 @step(i8 %v)"), "play", {}, prefix) is None
    )


def test_generic_text_round_trips():
    """:func:`mlir.generic` prints what :func:`mlir.parse` read, discardable attributes after
    the properties, multi-result names and block labels as they were."""
    src = SHIFTS.replace(
        '"func.return"(%0#1) : (i8) -> ()', '"func.return"(%0#1) {tag = 1 : i8} : (i8) -> ()'
    )
    top = mlir.parse(src)
    text = mlir.generic(top)
    assert mlir.generic(mlir.parse(text)) == text
    assert '%0:2 = "func.call"(%a) <{callee = @f, no_inline}>' in text
    assert '"func.return"(%0#1) {tag = 1 : i8} : (i8) -> ()' in text
    assert "^bb0(%a: i8):" in text
    ret = mlir.parse(text).regions[0][0].ops[2].regions[0][0].ops[-1]
    assert ret.attrs == "tag = 1 : i8" and ret.prop("tag") == "1 : i8"


#: A body whose ``xor`` and ``zext`` LLVM made without locations: each takes the position
#: IR text gives it, a column past the first, naming no location of the table.
UNLOCATED = """
    %t = "llvm.mlir.constant"() <{value = true}> : () -> i1
    %4 = "llvm.icmp"(%a, %b) <{predicate = 9 : i64}> : (i8, i8) -> i1 {N:"0x100a"("1:6")}
    %5 = "llvm.xor"(%4, %t) : (i1, i1) -> i1 loc("o":99999:57)
    %8 = "llvm.zext"(%5) : (i1) -> i8 loc("o":2:7)
    "llvm.return"(%8) : (i8) -> () {N:"0x100e"("1:8")}"""


def test_positions_llvm_gives_unlocated_operations_are_no_location_numbers(lowered):
    """An operation LLVM made without a location imports at its position in the IR text,
    which names no location of the table even within its numbers: it takes its neighbour's,
    as a merged one does."""
    locs = {o.name: o.loc for o in ops(recovered(lowered[1], UNLOCATED)[0])}
    assert locs["arith.xori"] == ((0x100A, "1:6"),) and locs["arith.extui"] == ((0x100E, "1:8"),)


def test_large_switch_values_survive_generic_printing(prefix):
    """A byte dispatch can have more cases than MLIR prints as a list by default."""
    cases = list(range(0, 256, 2))
    arms = ", ".join(f"{v}: ^even" for v in cases)
    src = f"""
func.func @dispatch(%x: i8) -> i8 {{
  cf.switch %x : i8, [default: ^odd, {arms}]
^even:
  return %x : i8
^odd:
  %one = arith.constant 1 : i8
  return %one : i8
}}
"""
    top = mlir.parse(mlir.optimize(src, prefix))
    switch = next(op for op in ops(top.regions[0][0].ops[0]) if op.name == "cf.switch")
    assert [v & 255 for _, _, v in switch.edges()[1:]] == cases


def test_only_a_function_that_cannot_trap_is_said_to_return():
    """An access that may reach a device may trap instead: only pure functions return."""
    text = "".join(
        f"declare {t} @{n}({a})\n"
        for t, n, a in (
            ("i8", "__ld.M.d", "i64"),
            ("void", "__st.M.d", "i8, i64"),
            ("i8", "io_read.d", "i16"),
            ("void", "io_write.d", "i16, i8"),
            ("i16", "__word", "i8, i8"),
        )
    )
    got = {
        x.split("@")[1].split("(")[0]: x
        for x in llvmopt.expose(text, ("__word",)).splitlines()
        if x.startswith("declare")
    }
    assert len(got) == 5 and all("memory(" in x for x in got.values())
    assert {n for n, x in got.items() if "willreturn" in x} == {"__word"}


def test_no_pass_moves_a_load_ahead_of_an_access_that_may_trap(prefix):
    """The play loop reads a byte after an access that may trap where the program does."""
    text = """@M = external global [65536 x i8]
declare i8 @io_read.d(i16)
declare void @use(i8)
define i8 @f(i1 %c, i64 %i) {
  %p = getelementptr i8, ptr @M, i64 %i
  br i1 %c, label %a, label %b
a:
  %x = load i8, ptr %p, align 1
  call void @use(i8 %x) memory(none)
  br label %j
b:
  br label %j
j:
  %d = call i8 @io_read.d(i16 54299)
  %y = load i8, ptr %p, align 1
  %z = add i8 %d, %y
  ret i8 %z
}
"""
    stage = [*llvmopt.ENDLESS, llvmopt.PROMOTE.flag()]
    out = mlir.run(prefix, stage, llvmopt.expose(text))
    assert "= load i8" in out.split("call i8 @io_read.d(")[1]


WORD = """
@M = external global [65536 x i8]
declare i16 @__word(i8, i8)
declare i8 @__high(i16)
declare i8 @__low(i16)
define void @cgen.main() {
  %lo = load i8, ptr getelementptr (i8, ptr @M, i64 4), align 1
  %hi = load i8, ptr getelementptr (i8, ptr @M, i64 5), align 1, !range !0
  %word = call i16 @__word(i8 %hi, i8 %lo)
  %next = add i16 %word, 1
  %l = call i8 @__low(i16 %next)
  %h = call i8 @__high(i16 %next)
  store i8 %l, ptr getelementptr (i8, ptr @M, i64 4), align 1
  store i8 %h, ptr getelementptr (i8, ptr @M, i64 5), align 1
  ret void
}
!0 = !{i8 0, i8 4}
"""


def test_a_word_read_for_its_byte_has_no_range_of_the_bytes(prefix):
    """Both halves share one initial word and its widened loads carry no byte range."""
    cells, out = llvmopt._promote(WORD, {}, {}, set(), prefix)
    assert cells == {4, 5}
    assert "call i16 @cell.4.5()" in out and "!range" not in out
    mlir.run(prefix, ["opt", "-passes=verify", "-disable-output"], out)


def test_a_load_of_no_address_is_poison(prefix, lowered):
    """A load LLVM leaves of a poison address, with its range and that nothing writes it, comes
    back as a poison value the recovered dialects have."""
    text = """define i8 @f(i8 %a, i8 %b) {
  %1 = load i8, ptr poison, align 1, !range !0, !invariant.load !1
  ret i8 %1
}
!0 = !{i8 0, i8 4}
!1 = !{}
"""
    hidden = llvmopt.hide(text)
    assert "load i8" not in hidden and "!range" not in hidden
    raised = mlir.run(prefix, list(llvmopt.RAISE), hidden)
    out = llvmopt.recover(raised, lowered[1])
    assert '"ub.poison"()' in out and '"llvm.' not in out


INDEXED = """
@M = external global [65536 x i8]
define void @cgen.main(i64 %index) {
  %i = and i64 %index, 7
  %base = getelementptr i8, ptr @M, i64 %i
  %p = getelementptr i8, ptr %base, i64 4100
  store i8 2, ptr getelementptr (i8, ptr @M, i64 4099), align 1
  store i8 3, ptr getelementptr (i8, ptr @M, i64 4100), align 1
  store i8 4, ptr getelementptr (i8, ptr @M, i64 4103), align 1
  store i8 5, ptr getelementptr (i8, ptr @M, i64 4107), align 1
  store i8 6, ptr getelementptr (i8, ptr @M, i64 4108), align 1
  store i8 1, ptr %p, align 1
  ret void
}
"""


def test_lost_store_locations_keep_masked_index_bounds(prefix):
    """A masked index excludes both neighbours of the interval it reaches."""
    cells, _ = llvmopt._promote(INDEXED, {}, {}, set(), prefix)
    assert cells == {4099, 4108}


@pytest.mark.parametrize(
    "store",
    ["store i8 1, ptr %alias", "store i16 1, ptr %p", "%v = atomicrmw add ptr %p, i8 1 monotonic"],
)
def test_unknown_or_wide_store_blocks_promotion(prefix, store):
    """Even fixed bytes accessed before the unsupported store must stay in memory."""
    text = INDEXED.replace("i64 %index)", "i64 %index, ptr %alias)")
    text = text.replace("store i8 1, ptr %p", store)
    assert llvmopt._promote(text, {}, {}, set(), prefix)[0] == set()


STORE_DEBUG = """
!llvm.dbg.cu = !{!0}
!llvm.module.flags = !{!1}
!0 = distinct !DICompileUnit(language: DW_LANG_C, file: !2, emissionKind: FullDebug)
!1 = !{i32 2, !"Debug Info Version", i32 3}
!2 = !DIFile(filename: "o", directory: ".")
!3 = !DISubroutineType(types: !{})
!4 = distinct !DISubprogram(name: "cgen.main", scope: !2, file: !2, line: 1, type: !3,
                           spFlags: DISPFlagDefinition, unit: !0)
!5 = !DILocation(line: 3, column: 1, scope: !4)
"""


def test_certified_store_targets_preserve_holes(prefix):
    """An exact set of store targets leaves the interior free for promotion."""
    text = INDEXED.replace("%index) {", "%index) !dbg !4 {")
    text = text.replace("ptr %p, align 1", "ptr %p, align 1, !dbg !5")
    text += STORE_DEBUG
    reach = {3: (4100, 4107)}
    cells, _ = llvmopt._promote(text, reach, {3: [4100, 4107]}, {4108}, prefix)
    assert cells == {4099, 4103}


def test_indexed_load_sees_mirrored_stores(prefix):
    """Stores to promoted bytes visible to the indexed read also update memory."""
    text = INDEXED.replace("store i8 1, ptr %p", "%read = load i8, ptr %p")
    text = text.replace("define void", "define i8").replace("ret void", "ret i8 %read")
    cells, out = llvmopt._promote(text, {0: (4100, 4107)}, {}, set(), prefix)
    assert cells == {4099, 4100, 4103, 4107, 4108}
    assert {int(a) for a in re.findall(r"store i8 .*?ptr @M, i64 (\d+)", out)} == {4100, 4103, 4107}


def test_certified_ram_access_through_helpers(prefix):
    """A single unconditional RAM target allows a helper pair to use one slot."""
    text = """
@M = external global [0 x i8]
declare void @__st.M.d(i8, i64)
declare i8 @__ld.M.d(i64)
define i8 @cgen.main(i64 %p) {
  %v = call i8 @__ld.M.d(i64 %p)
  %next = add i8 %v, 1
  call void @__st.M.d(i8 %next, i64 %p)
  ret i8 %v
}
"""
    assert llvmopt._promote(text, {}, {0: [42]}, set(), prefix)[0] == set()
    cells, out = llvmopt._promote(text, {}, {0: [42]}, set(), prefix, fixed={0: 42})
    assert cells == {42} and "call i8 @cell.42()" in out
    assert "call i8 @__ld.M.d" not in out and "call void @__st.M.d" not in out
    mlir.run(prefix, ["opt", "-passes=verify", "-disable-output"], out)


@pytest.mark.parametrize("effects", ["", "memory(inaccessiblemem: write)"])
def test_call_effects_on_lifted_memory(prefix, effects):
    """Only a call that may modify ordinary RAM prevents promotion."""
    text = INDEXED.replace("store i8 1, ptr %p, align 1", "call void @other()")
    text += f"declare void @other() {effects}\n"
    cells, _ = llvmopt._promote(text, {}, {}, set(), prefix)
    assert cells == ({4099, 4100, 4103, 4107, 4108} if effects else set())


def test_wrapped_i16_byte_offset(prefix):
    """A negative i16 constant denotes an offset near the top of memory after zext."""
    text = """
@M = external global [0 x i8]
define void @cgen.main(i8 %x) {
  %i = zext i8 %x to i16
  %sum = add i16 %i, -512
  %offset = zext i16 %sum to i64
  %p = getelementptr i8, ptr @M, i64 %offset
  store i8 1, ptr %p
  store i8 2, ptr getelementptr (i8, ptr @M, i64 65023)
  store i8 3, ptr getelementptr (i8, ptr @M, i64 65279)
  store i8 4, ptr getelementptr (i8, ptr @M, i64 65280)
  ret void
}
"""
    cells, _ = llvmopt._promote(text, {}, {}, set(), prefix)
    assert cells == {65023, 65280}


def test_a_load_selecting_two_ram_bytes_reads_the_promoted_slots(prefix):
    """A selection of two addresses still reads each byte's loop-carried value."""
    text = """
@M = external global [0 x i8]
define i8 @cgen.main(i1 %flag) {
  %p = select i1 %flag, ptr getelementptr (i8, ptr @M, i64 9), ptr @M
  %x = load i8, ptr %p
  store i8 %x, ptr @M
  store i8 7, ptr getelementptr (i8, ptr @M, i64 9)
  ret i8 %x
}
"""
    cells, out = llvmopt._promote(text, {}, {}, set(), prefix)
    assert cells == {0, 9}
    assert "load i8, ptr %p" not in out
    assert "load i8, ptr %of.9" in out and "load i8, ptr %of.0" in out
    mlir.run(prefix, ["opt", "-passes=verify", "-disable-output"], out)


@pytest.mark.parametrize("conditional", [False, True], ids=["merged", "conditional"])
def test_branch_stores_retain_their_certified_targets(prefix, conditional):
    """Merging or speculating stores must preserve the gap between possible targets."""
    branches = (
        """
  store i8 7, ptr %p, !dbg !5
  br i1 %cond, label %update, label %end
"""
        if conditional
        else """
  br i1 %cond, label %first, label %update
first:
  store i8 7, ptr %p, !dbg !5
  br label %end
"""
    )
    text = """
@M = external global [0 x i8]
declare i64 @index() memory(none)
define void @play() !dbg !4 {
  %i = call i64 @index(), !dbg !5
  %p = getelementptr i8, ptr @M, i64 %i
  store i8 1, ptr getelementptr (i8, ptr @M, i64 4)
  store i8 2, ptr getelementptr (i8, ptr @M, i64 5)
  store i8 3, ptr getelementptr (i8, ptr @M, i64 6)
  %cond = icmp eq i64 %i, 4
BRANCHES
update:
  store i8 8, ptr %p, !dbg !6
  br label %end
end:
  ret void
}
"""
    text += (
        STORE_DEBUG.replace("cgen.main", "play")
        + "!6 = !DILocation(line: 4, column: 1, scope: !4)\n"
    )
    text = text.replace("BRANCHES", branches)
    stores = {3: [4, 6], 4: [4]} if conditional else {3: [4], 4: [6]}
    wrapped = llvmopt._state(text, {}, stores, set(), prefix, entry="play")
    flat = mlir.run(prefix, [*llvmopt.ENDLESS, llvmopt.FLATTEN.flag()], wrapped)
    # A surviving location can only describe one of the original stores.
    fixed = {} if conditional else {0: 4, 3: 4, 4: 6}
    cells, _ = llvmopt._promote(flat, {}, stores, set(), prefix, fixed=fixed)
    assert cells == {5}


@pytest.mark.parametrize("read", ["load i8, ptr %p", "call i8 @read()"])
def test_broad_reads_observe_fixed_stores(prefix, read):
    """A pointer spanning multiple pages or a readonly call can read promoted RAM."""
    text = INDEXED.replace("and i64 %index, 7", "and i64 %index, 511")
    text = text.replace("store i8 1, ptr %p, align 1", f"%x = {read}")
    text = text.replace("define void", "define i8").replace("ret void", "ret i8 %x")
    text += "declare i8 @read() memory(read)\n"
    cells, out = llvmopt._promote(text, {}, {}, set(), prefix)
    assert 4103 in cells
    assert "store i8 4, ptr getelementptr (i8, ptr @M, i64 4103)" in out
    mlir.run(prefix, ["opt", "-passes=verify", "-disable-output"], out)


def test_forwarding_reopens_dead_store_elimination(prefix):
    """Forwarding a live read lets a later store kill the first one."""
    ir = """
define i8 @play(ptr %p, i8 %a, i8 %b) {
  store i8 %a, ptr %p
  %read = load i8, ptr %p
  store i8 %b, ptr %p
  ret i8 %read
}
"""
    out = llvmopt._state(ir, {}, {}, (), prefix, memory=LLVM.module("dse", "early-cse<memssa>"))
    assert "store i8 %a" not in out and "store i8 %b" in out and "ret i8 %a" in out


def test_multiway_entry_keeps_direct_edges(prefix):
    """A three-way cycle keeps its own branches while a binary cycle gets a head."""
    multiway = """define i8 @multi(i8 %x) {
  switch i8 %x, label %a [
    i8 1, label %b
    i8 2, label %c
  ]
a:
  %p = phi i8 [ 1, %0 ], [ %r, %c ]
  br label %b
b:
  %q = phi i8 [ 2, %0 ], [ %p, %a ]
  br label %c
c:
  %r = phi i8 [ 3, %0 ], [ %q, %b ]
  %t = icmp eq i8 %r, %x
  br i1 %t, label %a, label %out
out:
  ret i8 %r
}
"""
    assert llvmopt.headed(multiway, ["no-such-tool"]) is multiway
    out = llvmopt.headed(ENTWINED + multiway, prefix)
    assert llvmopt.entwined(out) == {"multi"}
    assert "poison" not in out[out.index("define i8 @multi") :]


def test_record_lowering_and_memory_passes(prefix, tmp_path):
    """Every recorded process replays independently, including native memory passes."""

    plain = llvmopt.combined(SHIFTS, prefix, device=DEVICE, pure={})
    with experiment.capture(tmp_path, native=True) as stages:
        traced = llvmopt.combined(SHIFTS, prefix, device=DEVICE, pure={})
    assert plain == traced and len(stages) == 1
    manifest = json.loads((tmp_path / "toolchain.json").read_text())
    assert set(manifest["tools"]) == set(mlir.TOOLS)
    root = tmp_path / "compiler"
    calls = sorted(root.iterdir(), key=lambda path: int(path.name))
    names = [json.loads((path / "command.json").read_text())["argv"][0] for path in calls]
    assert names[:3] == ["mlir-opt", "mlir-translate", "di-state"]
    assert names[-2:] == ["mlir-translate", "mlir-opt"]
    assert "opt" in names
    report = (calls[2] / "stderr").read_text()
    assert "IR Dump After" in report and "Pass execution timing report" in report
    for stage in calls:
        assert replay(stage).stdout == (stage / "stdout").read_text()


def test_memory_pipeline_does_not_forward_across_a_join(prefix):
    ir = """
define i8 @choose(ptr %p, i1 %c, i8 %a, i8 %b) {
  br i1 %c, label %left, label %right
left:
  store i8 %a, ptr %p
  br label %join
right:
  store i8 %b, ptr %p
  br label %join
join:
  %x = load i8, ptr %p
  ret i8 %x
}
"""
    out = llvmopt._state(ir, {}, {}, (), prefix, memory=llvmopt.MEMORY)
    assert "load i8, ptr %p" in out and "phi i8" not in out
