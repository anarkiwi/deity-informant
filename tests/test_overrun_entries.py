"""Overrun entries (darc-cyty's ``docs/extents.md``, *Overruns*; ``docs/cgen.md``, *Table
extents*): a read past a table reads on plainly into the bytes the original holds there, song
data, unchanging code, a variable or a self-modified operand, each of the last two mirrored into
the table wherever play stores it; a store past its object does nothing. Each replays exactly as
the original."""

import re

import pytest
from pycparser.c_generator import CGenerator

import test_cgen as T
import test_extents as TE
from test_certified import both
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import harness, printer

pytestmark = T.pytestmark

#: A table among the code a counter reads two past its entries, into the instruction after it.
CODE = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
rd:     LDA tab,X
        STA $C010
        INX
        CPX #5
        BNE keep
        LDX #0
keep:   STX cnt
        JMP more
tab:    .byte 1,2,3
more:   LDA cnt
        STA $C011
        RTS
cnt:    .byte 0
end:
"""
#: Three parallel tables among the code a counter reads two past their entries: the second's
#: reads reach the variable between it and the third, which play counts and sends.
VARIABLE = """
init:   LDA #0
        STA cnt
        STA tick
        RTS
play:   INC tick
        LDA tick
        STA $C001
        LDX cnt
        LDA lo,X
        STA $C000
rd:     LDA hi,X
        STA $C002
        LDA tail,X
        STA $C003
        JMP more
lo:     .byte 1,2,3
hi:     .byte 4,5,6
tick:   .byte 0
tail:   .byte 7,8,9
pad:    .byte 10,11
more:   INX
        CPX #5
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
end:
"""
#: Parallel tables among the code indexed by a byte an indexed store writes, masked to four
#: entries: the variable between the second and third is in the code's reach of the second's
#: reads, not the runs'.
SEQUENCED = """
init:   LDA #0
        STA tick
        STA cnt
        STA buf
        STA buf+1
        RTS
play:   INC tick
        LDA tick
        STA $C001
        LDY cnt
        TYA
        STA buf,Y
        LDA buf
        AND #3
        TAX
        LDA lo,X
        STA $C000
rd:     LDA hi,X
        STA $C002
        LDA tail,X
        STA $C003
        JMP more
lo:     .byte 1,2,3
hi:     .byte 4,5,6
tick:   .byte 0
tail:   .byte 7,8,9
pad:    .byte 10,11
more:   LDA cnt
        EOR #1
        STA cnt
        RTS
cnt:    .byte 0
buf:    .byte 0,0
end:
"""
#: A counter reads a table among the code one past its entries, into an immediate operand
#: play rewrites each call.
SMC = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
rd:     LDA tab,X
        STA $C010
        INX
        CPX #5
        BNE keep
        LDX #0
keep:   STX cnt
        TXA
        STA opnd+1
        JMP opnd
tab:    .byte 1,2,3
opnd:   LDA #0
        STA $C011
        RTS
cnt:    .byte 0
end:
"""
#: A counter stores itself one past an array, into the parallel table's entry holding the
#: same value, and reads both.
STORE = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
        TXA
wr:     STA arr,X
        LDA arr,X
        STA $C000
        LDA nxt,X
        STA $C001
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
arr:    .byte 7,7
nxt:    .byte 2,5
pad:    .byte 6
end:
"""


def lifted(prefix, src):
    """``(labels, img, c, info)`` of ``src`` lifted with its run facts."""
    labels, img, _, (c, _, info) = both(prefix, src)
    return labels, img, c, info


def entries(info, start):
    """The overrun entries of the extent object starting at ``start``."""
    [o] = [o for o in info["extents"]["objects"] if o["start"] == start]
    return o["entries"]


def exact(tmp_path, img, labels, c, info):
    """Whether both start states' replays make exactly the original's accesses, the
    accepted sites' hits aside."""
    return all(not got.differ for got in TE.attributed(tmp_path, img, labels, c, info))


def headers(info, pattern):
    """Whether ``pattern`` matches every state's header."""
    return all(re.search(pattern, h) for h in info["headers"].values())


def test_an_overrun_into_song_data_reads_the_next_tables_bytes(prefix, tmp_path):
    """Two parallel tables a counter reads one past their entries: the first's overrun entry
    is the second's first byte, the second's the byte after it, song data the views hold
    plainly; no site is a rule and the reads are plain."""
    labels, img, c, info = lifted(prefix, TE.PARALLEL)
    ahi, pad = labels["ahi"], labels["pad"]
    assert entries(info, labels["alo"]) == [[ahi, ahi, "data"]]
    assert entries(info, ahi) == [[pad, pad, "data"]]
    assert info["extents"]["counts"]["entries_data"] == 2 and not info["overruns"]
    assert re.search(r"io_write\(0xC000, table0\[R\d+\[0\]\]\)", T.body_of(c, "play"))
    assert headers(info, r"#define table0_LEN 4\b") and headers(info, r"table0_OVERRUN 0x03\b")
    assert exact(tmp_path, img, labels, c, info)


def test_an_overrun_into_unchanging_code_reads_its_instruction_bytes(prefix, tmp_path):
    """A table among the code read two past its entries reaches the instruction after it,
    code no run writes: the view holds its bytes as initial entries and reads them plainly."""
    labels, img, c, info = lifted(prefix, CODE)
    more = labels["more"]
    assert entries(info, labels["tab"]) == [[more, more + 1, "code"]]
    assert re.search(r"io_write\(0xC010, table0\[R\d+\[0\]\]\)", T.body_of(c, "play"))
    assert headers(info, r"#define table0_LEN 5\b") and headers(info, r"table0_OVERRUN 0x03\b")
    assert not re.search(r"table0\[.+\] =", c)
    assert exact(tmp_path, img, labels, c, info)


def test_an_overrun_into_a_variable_mirrors_it_at_its_store(prefix, tmp_path):
    """The second table's reads reach the variable after it, which the ``.c`` holds as a
    scalar of its own: where play stores it, a redundant assign writes its new value to the
    table's overrun entry, so the read past the table reads what the original reads."""
    labels, img, c, info = lifted(prefix, VARIABLE)
    hi, tick = labels["hi"], labels["tick"]
    assert entries(info, hi) == [[tick, tick, "variable"], [tick + 1, tick + 1, "data"]]
    assert info["extents"]["counts"]["entries_variable"] == 1 and not info["unmirrored"]
    body = T.body_of(c, "play")
    m = re.search(r"(S_\w+) = v\d+ \+ 1;\n  (table\d+)\[3\] = \1;", body)
    assert m and re.search(rf"io_write\(0xC002, {m[2]}\[R\d+\[0\]\]\)", body)
    assert headers(info, rf"#define {m[2]}_ORG 0x{hi:04X}\b")
    assert headers(info, rf"#define {m[2]} \(\(uint8_t \*\)")
    assert exact(tmp_path, img, labels, c, info)


def _no_view(_native):
    """``Module.mirror_view`` finding no region or held span for the table's view."""
    return lambda *_: None


def _past_ffff(native):
    """``Module.site_extent`` whose reach runs past $FFFF."""

    def site_extent(mod, f, o):
        got = native(mod, f, o)
        return None if got is None else (*got[:2], 0x10001)

    return site_extent


@pytest.mark.parametrize(
    "method, patched",
    [("mirror_view", _no_view), ("site_extent", _past_ffff)],
    ids=["no-view", "past-ffff"],
)
def test_a_load_with_no_span_to_mirror_into_is_unmirrored(prefix, monkeypatch, method, patched):
    """Where no region or held span holds the table's view (a layout whose regions split
    around the variable the reads reach), or a table load's reach runs past $FFFF, there is no
    span to mirror into: the store the table's reads see is recorded as unmirrored, never
    dropped, so a lift whose overrun reads would read a stale entry fails its checks, and no
    store is mirrored for it."""
    monkeypatch.setattr(printer.Module, method, patched(getattr(printer.Module, method)))
    labels, _, c, info = lifted(prefix, VARIABLE)
    assert info["unmirrored"]
    assert all(labels["play"] <= pc < labels["end"] for pc in info["unmirrored"])
    assert not re.search(r"table\d+\[3\] =", T.body_of(c, "play"))


def test_a_variable_no_proven_index_reaches_is_not_mirrored(prefix, tmp_path):
    """Parallel tables indexed by a byte an indexed store writes: the code alone lets the
    index reach the variable after the second, but the run facts bound it to the values
    stored there, so the second has no overrun entries and play's stores of the variable are
    not mirrored."""
    labels, img, c, info = lifted(prefix, SEQUENCED)
    assert entries(info, labels["hi"]) == []
    assert info["extents"]["counts"]["entries_variable"] == 0 and not info["unmirrored"]
    assert not re.search(r"table\d+\[3\] =", T.body_of(c, "play"))
    assert exact(tmp_path, img, labels, c, info)


def test_an_overrun_into_a_self_modified_operand_mirrors_its_patch(prefix, tmp_path):
    """A table among the code read two past its entries reaches the opcode after it, code,
    and the immediate operand play patches, self-modified: the patch is mirrored into the
    table where play makes it."""
    labels, img, c, info = lifted(prefix, SMC)
    opnd = labels["opnd"]
    assert entries(info, labels["tab"]) == [[opnd, opnd, "code"], [opnd + 1, opnd + 1, "smc"]]
    assert info["extents"]["counts"]["entries_smc"] == 1 and not info["unmirrored"]
    body = T.body_of(c, "play")
    assert re.search(r"(S_\w+) = v\d+;\n  table0\[4\] = \1;", body)
    assert headers(info, r"#define table0 \(\(uint8_t \*\)")
    assert exact(tmp_path, img, labels, c, info)


def test_a_store_outside_its_object_does_nothing(prefix, tmp_path):
    """A counter's store past its array is made only inside it: past it, into the parallel
    table's first entry, it does nothing, the one accepted site; as the original's store there
    writes the byte it holds, the replay is exact though the original's store is made."""
    labels, img, c, info = lifted(prefix, STORE)
    wr, arr = labels["wr"], labels["arr"]
    assert re.search(r"if \(R\d+\[0\] < array0_END\) \{\s*array0\[", T.body_of(c, "play"))
    assert headers(info, r"#define array0_END 0x02\b")
    assert [o["pc"] for o in harness.accepted(info)] == [wr]
    assert harness.accepted(info)[0]["ok"] == [[arr, arr + 1]]
    for got in TE.attributed(tmp_path, img, labels, c, info):
        assert got.hits == {wr: 3} and not got.differ


def _guard_holds(test, v):
    """Whether guard ``test`` over byte variable ``v`` holds as llvm-mos evaluates it (a
    16-bit ``int``, a ``uint16_t`` cast reducing modulo 2^16); True where there is none."""
    if test is None:
        return True
    src = CGenerator().visit(test.node).replace("(uint16_t) ", "0xFFFF & ")
    if "0xFFFF &" not in src:
        src = src.replace(" <= ", " & 0xFFFF <= ").replace(" >= ", " & 0xFFFF >= ")
    return bool(eval(src, {"v": v}))  # pylint: disable=eval-used


@pytest.mark.parametrize(
    "base, step, n, anchor, span, tests",
    [
        (0x1000 - 12, 0x31, 3, 0x1000, (0x1000, 0x1062), 1),
        (0x1000, 0x31, 3, 0x1000, (0x1000, 0x1062), 0),
        (0x1000, 0x31, 3, 0x1000, (0x1000, 0x1050), 1),
        (0x1000, 0x10, 4, 0x1000, (0x1010, 0x10FF), 1),
        (0x1000 - 12, 0x31, 3, 0x0F00, (0x1000, 0x1050), 1),
    ],
)
def test_a_mirror_guard_is_one_test_of_the_bound_that_can_fail(
    base, step, n, anchor, span, tests
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """A mirror into a table's overrun entries is guarded only where some address the
    certified runs give its store lies outside the span, by one comparison holding exactly
    where the address lies in it, the distance from the anchor wrapping as a 16-bit ``int`` does."""
    sub = printer.binary("*", printer.var("v", 8), printer.lit(step, 8), 16)
    if base != anchor:
        sub = printer.plus(printer.lit((base - anchor) & 0xFFFF, 16), sub)
    addrs = [(base + k * step) & 0xFFFF for k in range(n)]
    test = printer.CFunc.span_test(sub, anchor, span, addrs)
    assert (test is not None) == bool(tests)
    if test is not None:
        assert "&&" not in CGenerator().visit(test.node)
    for k, a in enumerate(addrs):
        assert _guard_holds(test, k) == (span[0] <= a <= span[1])


#: Per-voice state kept in three blocks among the code a stride apart, read and written by
#: indexed accesses whose index steps over the blocks: a data cell at each block's start, the
#: immediate operand of the block's instruction, which play runs to send it, and a mask the
#: code never writes. An absolute read names the third block's cell.
VOICES = """
init:   LDA #0
        STA cnt
        RTS
play:   INC cnt
        LDX #0
        JSR voice
        LDX #8
        JSR voice
        LDX #16
        JSR voice
        JSR op0
        JSR op1
        JSR op2
        LDA st2
        STA $C001
        RTS
voice:  LDA st0,X
        CLC
        ADC cnt
        STA st0,X
        AND #3
        BNE skip
        LDA op0+1,X
        ADC #2
        STA op0+1,X
skip:   LDA mask0,X
        AND st0,X
        STA $C000
        RTS
st0:    .byte 0
op0:    LDA #0
        STA $C010
        RTS
mask0:  .byte $FE
st1:    .byte 0
op1:    LDA #0
        STA $C011
        RTS
mask1:  .byte $FD
st2:    .byte 0
op2:    LDA #0
        STA $C012
        RTS
mask2:  .byte $FB
cnt:    .byte 0
end:
"""


def test_operand_state_in_blocks_needs_no_mirror_its_reads_never_see(prefix, tmp_path):
    """Per-voice state in a cell and an immediate operand of each of three blocks among the
    code, read across the blocks by indexed loads past the third block's named cell: the
    operands' loads read their promoted variables, not a view, and the masks' view reads
    only bytes play never stores, so no store is mirrored and none is unmirrored; the
    replay is exact."""
    labels, img, c, info = lifted(prefix, VOICES)
    clamped = {d["site"] for d in info["extents"]["clamps"] if d["clamped"]}
    voice = labels["voice"]
    assert {f"R${voice + 14:04X}", f"R${voice + 22:04X}"} <= clamped
    assert not info["unmirrored"]
    assert re.search(r"V\d+_f02\[v1 / 8\] = ", c)
    assert re.search(r"table\d+\[v1\] & V\d+_f00\[v1 / 8\]", c)
    assert not re.search(r"table\d+\[[^]]+\] =", c)
    assert exact(tmp_path, img, labels, c, info)
