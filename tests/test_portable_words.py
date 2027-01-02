"""Execution and SSA invariants of word-valued block arguments."""

import subprocess

import pytest

from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import
from deity_informant_emitc import emit
from llvm_irbridge import PRINT
from deity_informant_emitc import locations
from deity_informant.cgen import mlir, portable_units, portable_views


def _module(tools, source, helper=portable_views._join("pack")):
    text = tools.stream([("mlir-opt", *PRINT)], helper + "\n" + source)
    ops = dict(portable_units._partition(text, ["play"], None, False, relocatable=False))[None]
    code = portable_units._module(ops)
    return emit(code), mlir.Values(
        next(op for op in ops if op.prop("sym_name") == "play").regions[0]
    )


def _execute(tmp_path, result, driver):
    (tmp_path / "program.c").write_text(result.source + "\n#include <assert.h>\n" + driver)
    subprocess.run(
        [
            "gcc",
            "-std=c99",
            "-O2",
            "-Wall",
            "-Werror",
            "-fsanitize=undefined",
            "-fno-sanitize-recover",
            "program.c",
            "-o",
            "run",
        ],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )
    subprocess.run(["./run"], cwd=tmp_path, check=True, timeout=10)


LOOP = """
func.func private @write_pair(i8,i8)
func.func @play(%lo:i8,%hi:i8,%n:i8,%step:i16) -> i16 {
  %zero = arith.constant 0 : i8
  %one = arith.constant 1 : i8
  %eight = arith.constant 8 : i16
  %seed = func.call @pack(%lo,%hi) : (i8,i8) -> i16
  %skip = arith.cmpi eq,%n,%zero:i8
  cf.cond_br %skip,^exit(%hi,%lo:i8,i8),^loop(%lo,%n,%hi:i8,i8,i8)
^loop(%low:i8,%left:i8,%high:i8):
  %finish = arith.cmpi eq,%left,%zero:i8
  cf.cond_br %finish,^exit(%high,%low:i8,i8),^body
^body:
  %word = func.call @pack(%low,%high):(i8,i8)->i16 loc("words:81"("joined"))
  %sum = arith.addi %word,%step:i16 loc("advanced")
  %shift = arith.shrui %sum,%eight:i16
  %h = arith.trunci %shift:i16 to i8 loc("split_high")
  %l = arith.trunci %sum:i16 to i8 loc("split_low")
  %next = arith.subi %left,%one:i8
  cf.br ^loop(%l,%next,%h:i8,i8,i8)
^exit(%upper:i8,%lower:i8):
  func.call @write_pair(%lower,%upper):(i8,i8)->()
  return %seed:i16
}
"""


def test_loop_word_and_exit(tools, tmp_path):
    result, f = _module(tools, LOOP)
    _, header, body, end = f.blocks
    assert [t for _, t in header.args] == ["i16", "i8"]
    assert [t for _, t in end.args] == ["i16"]
    assert not any(op.name in ("func.call", "arith.trunci", "arith.shrui") for op in body.ops)
    assert sum(op.name == "arith.trunci" for op in end.ops) == 2
    assert '"words:81"' in locations.view_tags({None: result.source_map})
    assert any(
        '"joined"' in loc and '"advanced"' in loc
        for locs in result.source_map.values()
        for loc in locs
    )
    _execute(
        tmp_path,
        result,
        """
        static unsigned calls, value;
        void write_pair(uint8_t lo, uint8_t hi) {
            ++calls;
            value = lo | ((unsigned)hi << 8);
        }
        int main(void) {
            for (unsigned x=0;x<65536;++x) {
                uint8_t n = x ^ (x >> 8);
                uint16_t step = x * 3u;
                calls=0;
                assert(play(x,x>>8,n,step)==x);
                assert(calls==1 && value==(uint16_t)(x + n*(unsigned)step));
            }
        }
    """,
    )


DISPATCH = """
func.func @play(%v:i8,%x:i16,%y:i16) -> i16 {
  %bits = arith.constant 8:i16
  %sx = arith.shrui %x,%bits:i16
  %hx = arith.trunci %sx:i16 to i8
  %lx = arith.trunci %x:i16 to i8
  %sy = arith.shrui %y,%bits:i16
  %hy = arith.trunci %sy:i16 to i8
  %ly = arith.trunci %y:i16 to i8
  cf.switch %v:i8, [
    default:^common(%hx,%lx:i8,i8),
    1:^other(%lx:i8),
    2:^common(%hy,%ly:i8,i8)
  ]
^common(%hi:i8,%lo:i8):
  %word = func.call @pack(%lo,%hi):(i8,i8)->i16
  return %word:i16
^other(%a:i8):
  %r = arith.extui %a:i8 to i16
  return %r:i16
}
"""


def test_parallel_switch_edges(tools, tmp_path):
    result, f = _module(tools, DISPATCH)
    switch = f.blocks[0].ops[-1]
    assert switch.ints("operandSegmentSizes") == [1, 1, 2]
    assert switch.ints("case_operand_segments") == [1, 1]
    assert tuple(switch.types[0]) == ("i8", "i16", "i8", "i16")
    assert sum(op.name == "arith.trunci" for op in f.walk()) == 1
    assert "pack(" not in result.source
    _execute(
        tmp_path,
        result,
        """
        int main(void) {
            for (unsigned x=0;x<65536;++x) {
                assert(play(0,x,0)==x);
                assert(play(1,x,0)==(x&255));
                assert(play(2,0,x)==x);
            }
        }
    """,
    )


@pytest.mark.parametrize(
    "source",
    [
        DISPATCH.replace("%hy,%ly:", "%hx,%ly:"),
        DISPATCH.replace("constant 8:", "constant 7:"),
        DISPATCH.replace("@pack(%lo,%hi)", "@pack(%hi,%lo)"),
    ],
)
def test_unproven_edges_keep_both_bytes(tools, source):
    _, f = _module(tools, source)
    assert [t for _, t in f.blocks[1].args] == ["i8", "i8"]
    assert f.blocks[1].ops[0].name == "func.call"


def test_impure_join_is_not_removed(tools):
    helper = "func.func private @observe(i8)\n" + portable_views._join("pack").replace(
        "return %word", "func.call @observe(%low):(i8)->()\nreturn %word"
    )
    result, f = _module(tools, DISPATCH, helper)
    assert "observe(" in result.source
    assert any(op.name == "func.call" for op in f.walk())


def test_unavailable_seed(tools):
    source = LOOP.replace("  %seed = func.call @pack(%lo,%hi) : (i8,i8) -> i16\n", "")
    source = source.replace(
        "  return %seed", "  %seed = func.call @pack(%lo,%hi) : (i8,i8) -> i16\n  return %seed"
    )
    _, f = _module(tools, source)
    assert [t for _, t in f.blocks[1].args] == ["i8", "i8", "i8"]


def test_seed_formed_once_before_loop(tools, tmp_path):
    source = LOOP.replace("  %seed = func.call @pack(%lo,%hi) : (i8,i8) -> i16\n", "")
    source = source.replace("cf.cond_br %skip,^exit(%hi,%lo:i8,i8),", "cf.br ")
    source = source.replace(
        "  return %seed",
        "  %seed = func.call @pack(%lower,%upper) : (i8,i8) -> i16\n  return %seed",
    )
    result, f = _module(tools, source)
    assert [t for _, t in f.blocks[1].args] == ["i16", "i8"]
    assert [b.name for b in f.blocks for op in b.ops if op.prop("callee") == "@pack"] == [
        f.blocks[0].name
    ]
    _execute(
        tmp_path,
        result,
        """
        void write_pair(uint8_t lo,uint8_t hi) { (void)lo; (void)hi; }
        int main(void) {
            for (unsigned n=0; n<256; ++n)
                assert(play(254,255,n,7)==(uint16_t)(65534+7*n));
        }""",
    )


def test_straight_line_split_removed(tools):
    result, _ = _module(
        tools,
        """
    func.func @play(%x:i16) -> i16 {
        %bits = arith.constant 8:i16
        %s = arith.shrui %x,%bits:i16
        %hi = arith.trunci %s:i16 to i8
        %lo = arith.trunci %x:i16 to i8
        %sum = func.call @pack(%lo,%hi):(i8,i8)->i16
        return %sum:i16
    }
    """,
    )
    assert "pack(" not in result.source and "return mlir_arg0;" in result.source


def test_keep_shared_extraction(tools):
    result, fn = _module(
        tools,
        """
    func.func @play(%x:i16,%b:i1) -> i16 {
        %bits = arith.constant 8:i16
        %s = arith.shrui %x,%bits:i16
        %hi = arith.trunci %s:i16 to i8
        %lo = arith.trunci %x:i16 to i8
        %sum = func.call @pack(%lo,%hi):(i8,i8)->i16
        cf.cond_br %b,^one,^two
    ^one:
        %a = arith.extui %hi:i8 to i16
        return %a:i16
    ^two:
        %c = arith.extui %hi:i8 to i16
        %d = arith.addi %sum,%c:i16
        return %d:i16
    }
    """,
    )
    assert "pack(" not in result.source
    assert sum(op.name == "arith.trunci" for op in fn.walk()) == 1
    assert sum(op.name == "arith.shrui" for op in fn.walk()) == 1


def test_conditional_word_update(tools, tmp_path):
    result, fn = _module(
        tools,
        """
    func.func @play(%lo:i8,%hi:i8,%n:i8)->i16 {
        %bits = arith.constant 8:i16
        %step = arith.constant 259:i16
        %one = arith.constant 1:i8
        %zero = arith.constant 0:i8
        cf.br ^loop(%lo,%hi,%n:i8,i8,i8)
    ^loop(%a:i8,%b:i8,%k:i8):
        %skip = arith.cmpi eq,%k,%one:i8
        cf.cond_br %skip,^tail(%a,%b:i8,i8),^add
    ^add:
        %w = func.call @pack(%a,%b):(i8,i8)->i16
        %sum = arith.addi %w,%step:i16
        %s = arith.shrui %sum,%bits:i16
        %h = arith.trunci %s:i16 to i8
        %l = arith.trunci %sum:i16 to i8
        cf.br ^tail(%l,%h:i8,i8)
    ^tail(%x:i8,%y:i8):
        %j = arith.subi %k,%one:i8
        %done = arith.cmpi eq,%j,%zero:i8
        cf.cond_br %done,^exit,^loop(%x,%y,%j:i8,i8,i8)
    ^exit:
        %r = func.call @pack(%x,%y):(i8,i8)->i16
        return %r:i16
    }
    """,
    )
    loop, tail = fn.blocks[1], fn.blocks[3]
    assert [t for _, t in loop.args] == ["i16", "i8"]
    assert [t for _, t in tail.args] == ["i16"]
    assert not any(op.name == "arith.trunci" for op in fn.walk())
    _execute(
        tmp_path,
        result,
        """
    int main(void) {
        for(unsigned k=1;k<=256;++k)
            assert(play(253,255,(uint8_t)k)==(uint16_t)(65533+259*(k-1)));
    }
    """,
    )


def test_mixed_merge_anchors_repeated_join(tools, tmp_path):
    result, fn = _module(
        tools,
        """
    func.func @play(%x:i16,%b:i1,%c:i1,%lo:i8,%hi:i8)->i16 {
        %bits=arith.constant 8:i16
        %s=arith.shrui %x,%bits:i16
        %h=arith.trunci %s:i16 to i8
        %l=arith.trunci %x:i16 to i8
        cf.cond_br %b,^merge(%l,%h:i8,i8),^merge(%lo,%hi:i8,i8)
    ^merge(%a:i8,%d:i8):
        cf.cond_br %c,^one,^two
    ^one:
        %p=func.call @pack(%a,%d):(i8,i8)->i16
        return %p:i16
    ^two:
        %q=func.call @pack(%a,%d):(i8,i8)->i16
        %r=arith.addi %q,%x:i16
        return %r:i16
    }
    """,
    )
    assert [typ for _, typ in fn.blocks[1].args] == ["i16"]
    _execute(
        tmp_path,
        result,
        """
    int main(void) {
        for(unsigned k=0;k<65536;++k) {
            assert(play(k,true,true,97,2)==k);
            assert(play(k,false,true,97,2)==609);
            assert(play(k,true,false,97,2)==(uint16_t)(k+k));
            assert(play(k,false,false,97,2)==(uint16_t)(k+609));
        }
    }
    """,
    )


MASKED = """
func.func @play(%a:i8,%b:i8)->i16 {
    %bits=arith.constant 8:i16
    %mask=arith.constant 15:i8
    %limit=arith.constant 11:i8
    %x=func.call @pack(%a,%b):(i8,i8)->i16
    %s=arith.shrui %x,%bits:i16
    %hi=arith.trunci %s:i16 to i8
    %lo=arith.trunci %x:i16 to i8
    %h=arith.andi %hi,%mask:i8
    %hit=arith.cmpi eq,%h,%limit:i8
    cf.cond_br %hit,^limit,^join(%lo,%h:i8,i8)
^limit:
    cf.br ^join(%lo,%limit:i8,i8)
^join(%l:i8,%u:i8):
    %sum=func.call @pack(%l,%u):(i8,i8)->i16
    return %sum:i16
}
"""


def test_masked_merge_keeps_one_word(tools, tmp_path):
    result, fn = _module(tools, MASKED)
    assert [typ for _, typ in fn.blocks[-1].args] == ["i16"]
    mask = next(op for op in fn.walk() if op.name == "arith.andi")
    assert fn.const_of(mask.args[1]) == 4095
    _execute(
        tmp_path,
        result,
        """
        int main(void) {
            for(unsigned k=0;k<65536;++k)
                assert(play(k,k>>8)==(k&4095u));
        }
    """,
    )


@pytest.mark.parametrize(
    "source",
    [
        MASKED.replace("cmpi eq", "cmpi ne"),
        MASKED.replace("%lo,%limit:i8", "%lo,%a:i8"),
        MASKED.replace("%lo,%h:i8", "%a,%h:i8"),
        MASKED.replace("andi %hi", "andi %a"),
    ],
)
def test_mask_needs_proven_lanes(tools, source):
    _, fn = _module(tools, source)
    assert [typ for _, typ in fn.blocks[-1].args] == ["i8", "i8"]


def test_byte_extraction_keeps_one_table_site(tools):
    source = LOOP.replace(
        "@write_pair(%lower,%upper):(i8,i8)->()",
        '@write_pair(%lower,%upper):(i8,i8)->() loc("tables:17"("output"))',
    )
    result, f = _module(tools, source)
    tagged = [op for op in f.walk() if '"tables:17"' in op.where]
    assert len(tagged) == 1 and tagged[0].prop("callee") == "@write_pair"
    assert any('"lane"("output")' in op.where for op in f.walk() if op.name == "arith.trunci")
    locations = [loc for row in result.source_map.values() for loc in row]
    assert sum('"tables:17"' in loc for loc in locations) == 1


def test_conditional_entry_unconditional_header_pack(tools, tmp_path):
    result, f = _module(
        tools,
        """
    func.func @play(%lo:i8, %hi:i8, %n:i8) -> i16 {
        %zero=arith.constant 0:i8
        %one=arith.constant 1:i8
        %bits=arith.constant 8:i16
        %step=arith.constant 257:i16
        %skip=arith.cmpi eq,%n,%zero:i8
        cf.cond_br %skip,^empty,^loop(%lo,%hi,%n:i8,i8,i8)
    ^loop(%x:i8,%y:i8,%i:i8):
        %word=func.call @pack(%x,%y):(i8,i8)->i16
        %next=arith.addi %word,%step:i16
        %upper=arith.shrui %next,%bits:i16
        %h=arith.trunci %upper:i16 to i8
        %l=arith.trunci %next:i16 to i8
        %j=arith.subi %i,%one:i8
        %done=arith.cmpi eq,%j,%zero:i8
        cf.cond_br %done,^exit,^loop(%l,%h,%j:i8,i8,i8)
    ^empty:
        return %step:i16
    ^exit:
        return %next:i16
    }
    """,
    )
    assert [t for _, t in f.blocks[1].args] == ["i16", "i8"]
    assert [op.parent for op in f.walk() if op.prop("callee") == "@pack"] == [f.blocks[0]]
    _execute(
        tmp_path,
        result,
        """
    int main(void) {
        assert(play(1,255,0)==257);
        for(unsigned n=1;n<256;n++)
            assert(play(1,255,n)==(uint16_t)(65281+257*n));
    }
    """,
    )


@pytest.mark.parametrize("lower,signature", [("%p", ["i16"]), ("%l", ["i8", "i8"])])
def test_poison_pair_preserves_each_defined_lane(tools, lower, signature):
    source = DISPATCH.replace(
        "  cf.switch", "  %p = ub.poison : i8\n  %l = arith.constant 9:i8\n  cf.switch"
    ).replace("%hy,%ly:", f"%p,{lower}:")
    _, f = _module(tools, source)
    assert [t for _, t in f.blocks[1].args] == signature
    if lower == "%p":
        assert any(op.name == "ub.poison" and op.types[1] == ["i16"] for op in f.walk())


def test_literal_word_on_parallel_edge(tools, tmp_path):
    source = DISPATCH.replace(
        "  cf.switch",
        """  %literal_hi = arith.constant -1:i8
  %b = arith.constant -128:i8
  cf.switch""",
    ).replace("%hy,%ly:", "%literal_hi,%b:")
    result, f = _module(tools, source)
    assert [t for _, t in f.blocks[1].args] == ["i16"]
    _execute(
        tmp_path,
        result,
        """
        int main(void) {
            assert(play(0,257,0)==257);
            assert(play(2,0,0)==0xff80);
        }
    """,
    )
