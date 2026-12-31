"""Differential execution of closed-form shift loops and rejected recurrences."""

import pytest

from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_words import _execute
from deity_informant_emitc import emit
from deity_informant.cgen import mlir, portable_shifts

LOOP = """
func.func @play(%word:i16,%count:i8)->i16 {
  %one = arith.constant 1:i16
  %minus = arith.constant -1:i8
  cf.br ^loop(%word,%count:i16,i8)
^loop(%x:i16,%n:i8):
  %out = arith.shrui %x,%one:i16
  %next = arith.addi %n,%minus:i8
  %done = arith.cmpi sle,%next,%minus:i8
  cf.cond_br %done,^exit,^loop(%out,%next:i16,i8)
^exit:
  return %out:i16
}
"""

LEFT = """
func.func @play(%word:i8,%count:i8)->i8 {
  %one = arith.constant 1:i8
  %bound = arith.constant -128:i8
  cf.br ^loop(%count,%word:i8,i8)
^loop(%n:i8,%x:i8):
  %next = arith.subi %n,%one:i8
  %again = arith.cmpi ult,%next,%bound:i8
  %out = arith.shli %x,%one:i8
  cf.cond_br %again,^loop(%next,%out:i8,i8),^exit(%out,%word:i8,i8)
^exit(%result:i8,%initial:i8):
  %mixed = arith.xori %result,%initial:i8
  return %mixed:i8
}
"""


def _parse(prefix, source):
    top = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], source))
    ops = top.regions[0][0].ops
    fn = next(fn for fn in ops if fn.prop("sym_name") == "play")
    return top, ops, mlir.Values(fn.regions[0])


@pytest.mark.parametrize(
    "source,direction,mix,bits,slot", [(LOOP, ">>", "0", 16, 1), (LEFT, "<<", "x", 8, 0)]
)
def test_all_counts(prefix, tmp_path, source, direction, mix, bits, slot):
    top, ops, f = _parse(prefix, source)
    loop = f.blocks[1]
    assert list(portable_shifts.counts(f)) == [loop.args[slot][0]]
    portable_shifts.fold(ops)
    assert loop.ops[-1].name == "cf.br" and loop.ops[-1].succs == [f.blocks[-1].name]
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], mlir.generic(top))
    result = emit(text)
    assert result.source.count(direction) == 1 and "while (" not in result.source
    _execute(
        tmp_path,
        result,
        f"""
        int main(void) {{
            for (unsigned n=0; n<256; ++n) {{
                for (unsigned i=0; i<{1<<bits}; ++i) {{
                    uint{bits}_t x=i, v=x;
                    uint8_t left=n;
                    do {{
                        v {direction}= 1;
                        --left;
                    }} while (!(left & 128u));
                    assert(play(x,n)==(v ^ {mix}));
                }}
            }}
        }}
        """,
    )


@pytest.mark.parametrize(
    "source",
    [
        LOOP.replace("return %out", "return %x"),
        LOOP.replace("return %out", "%keep = arith.extui %next:i8 to i16\n  return %keep"),
        LOOP.replace("return %out", "%keep = arith.extui %done:i1 to i16\n  return %keep"),
        LOOP.replace("constant 1:", "constant 2:"),
        LOOP.replace("constant -1:", "constant -2:"),
        LOOP.replace("cmpi sle", "cmpi sge"),
        LOOP.replace("arith.addi", "arith.muli"),
        LOOP.replace("return %out", "%keep = arith.extui %n:i8 to i16\n  return %keep"),
        LOOP.replace("%out,%next", "%word,%next"),
        LOOP.replace("%out,%next", "%out,%count"),
        LOOP.replace("%n,%minus:i8", "%n,%minus overflow<nsw>:i8"),
        "func.func private @observe(i16)\n"
        + LOOP.replace("  %out =", "  func.call @observe(%x):(i16)->()\n  %out ="),
    ],
)
def test_preserve_unproven_loop(prefix, source):
    top, ops, f = _parse(prefix, source)
    before = mlir.generic(top)
    assert not list(portable_shifts.counts(f))
    portable_shifts.fold(ops)
    assert mlir.generic(top) == before


def test_interned_helper_and_call_origins(prefix):
    source = LOOP.replace("%one:i16\n", '%one:i16 loc("shift")\n').replace(
        "%minus:i8\n", '%minus:i8 loc("counter")\n'
    )
    name = "shift_right_countdown16"
    top, ops, f = _parse(
        prefix,
        f"func.func private @{name}(i8)\n" + source + source.replace("@play", "@second"),
    )
    portable_shifts.fold(ops)
    call = f.blocks[1].ops[0]
    assert call.name == "func.call" and call.prop("callee") == "@" + name + "_"
    assert '"shift"' in call.where and '"counter"' in call.where
    assert len(ops) == 4 and ops[-1].prop("sym_visibility") == "private"
    result = emit(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], mlir.generic(top)))
    assert result.source.count(">>") == 1


ZERO_TEST = """
func.func @play(%word:i16,%count:i8)->i16 {
  %one = arith.constant 1:i16
  %minus = arith.constant -1:i8
  %zero = arith.constant 0:i8
  %skip = arith.cmpi eq,%count,%zero:i8
  cf.cond_br %skip,^exit(%word:i16),^loop(%word,%count:i16,i8)
^loop(%x:i16,%n:i8):
  %out = arith.shrui %x,%one:i16
  %next = arith.addi %n,%minus:i8
  %done = arith.cmpi eq,%next,%zero:i8
  cf.cond_br %done,^exit(%out:i16),^loop(%out,%next:i16,i8)
^exit(%result:i16):
  return %result:i16
}
"""


@pytest.mark.parametrize("guarded", [True, False])
def test_zero_tested_count(prefix, tmp_path, guarded):
    source = (
        ZERO_TEST
        if guarded
        else ZERO_TEST.replace("cf.cond_br %skip,^exit(%word:i16),^loop", "cf.br ^loop")
    )
    top, ops, f = _parse(prefix, source)
    portable_shifts.fold(ops)
    assert f.blocks[0].ops[-1].name == "cf.br"
    result = emit(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], mlir.generic(top)))
    assert "while (" not in result.source and result.source.count(">>") == 1
    _execute(
        tmp_path,
        result,
        f"""
        int main(void) {{
            for (unsigned count=0; count<256; ++count)
                for (unsigned x=0; x<65536; ++x) {{
                    unsigned n = count;
                    if (!n && {int(not guarded)}) n=256;
                    uint16_t expected=n>=16 ? 0 : x>>n;
                    assert(play(x,count)==expected);
                }}
        }}
    """,
    )


@pytest.mark.parametrize(
    "change",
    [
        ("^exit(%word:i16)", "^exit(%one:i16)"),
        ("cmpi eq,%count", "cmpi ne,%count"),
        ("cmpi eq,%count,%zero", "cmpi eq,%count,%minus"),
        ("cmpi eq,%count,%zero", "cmpi eq,%zero,%count"),
    ],
)
def test_keep_distinct_entry_condition(prefix, change):
    top, ops, f = _parse(prefix, ZERO_TEST.replace(*change))
    portable_shifts.fold(ops)
    assert f.blocks[0].ops[-1].name == "cf.cond_br"
    assert "shift_right_wrapping16" in mlir.generic(top)
