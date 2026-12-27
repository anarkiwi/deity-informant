"""What one call does to each state byte, read from play as the body of an endless loop."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from awhbitahl import runfacts
from deity_informant import cgen
from deity_informant.cgen.playloop import Cell, kind

pytestmark = T.pytestmark

#: A position per voice in the pattern a table picks, back to its start at an end mark; the
#: voice is kept in memory over the read.
CURSOR = """
entry:  LDX #$02
voice:  STX $F0
        LDY pat,X
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        LDY pos,X
        LDA ($FB),Y
        STA $C000,X
        INY
        LDA ($FB),Y
        CMP #$FF
        BNE keep
        LDY #$00
keep:   TYA
        LDX $F0
        STA pos,X
        DEX
        BPL voice
        RTS
pos:    .byte 0,0,0
pat:    .byte 0,1,0
plo:    .byte lo(p0),lo(p1)
phi:    .byte hi(p0),hi(p1)
p0:     .byte 1,2,3,$FF
p1:     .byte 4,5,$FF
end:
"""
#: A word moved up or down by a rate between two bounds, the way kept in a flag.
SWEEP = """
entry:  LDA way
        BNE down
        LDA lo
        CLC
        ADC rate
        STA lo
        LDA hi
        ADC #$00
        STA hi
        CMP #$0E
        BNE out
        BEQ flip
down:   LDA lo
        SEC
        SBC rate
        STA lo
        LDA hi
        SBC #$00
        STA hi
        CMP #$08
        BNE out
flip:   LDA way
        EOR #$01
        STA way
out:    LDA lo
        STA $D402
        LDA hi
        STA $D403
        DEC tick
        BPL done
        LDA #$05
        STA tick
        LDA last
        STA rate
done:   RTS
lo:     .byte 0
hi:     .byte 9
way:    .byte 0
tick:   .byte 5
rate:   .byte 40
last:   .byte 60
end:
"""


def moves(prefix, tmp_path, src, calls=12, gotos=0):
    """``(labels, state_moves)`` of ``src``, which replays."""
    labels = T.assemble(src)[1]
    _, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0], calls), gotos)
    return labels, info["state_moves"]


def test_a_position_stepped_and_read_through_is_a_cursor(prefix, tmp_path):
    """Each voice's position is a cursor of one step and a restart, though the loop over the
    voices unrolls only once the index it keeps in memory is a value."""
    labels, got = moves(prefix, tmp_path, CURSOR)
    for voice in range(3):
        cell = got["cells"][labels["pos"] + voice]
        assert cell["role"] == "cursor" and cell["steps"] == [1] and cell["sets"] == [0], cell


def test_a_cursor_names_its_array(prefix):
    """With the run facts each voice's positions are one array, called for what they do."""
    img, labels, loaded = T.assemble(CURSOR)
    c, _, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        proof=runfacts.certify([bytes(img)], labels["entry"], [T.W.IO]),
    )
    assert info["arrays"] == {"pos0": labels["pos"]} and "pos0[v1] = " in c


@pytest.mark.parametrize(
    "cell, name",
    [
        (None, "array"),
        (Cell(sets={0}), "array"),
        (Cell(steps={1}, reads=True, regs={0xD401}), "pos"),
        (Cell(steps={-1}), "counter"),
        (Cell(flips={1}), "flag"),
        (Cell(rates={1}), "acc"),
        (Cell(rates={1, -1}), "sweep"),
        (Cell(rates={1, -1}, regs={0xD40A}), "pw_hi"),
        (Cell(carries={1}, regs={0xD416}), "cutoff_hi"),
        (Cell(rates={1}, regs={0xD400, 0xD402}), "acc"),
    ],
)
def test_an_array_is_called_after_what_its_bytes_do(cell, name):
    """A moved value goes by the one register it reaches, any other by its role."""
    assert kind(cell) == name


def test_a_word_moved_both_ways_is_a_sweep(prefix, tmp_path, monkeypatch):
    """Both bytes of the word are a sweep reaching their registers, the way a flag, the tempo
    a counter that starts again and the rate a byte loaded."""
    monkeypatch.setattr(T.W, "IO", (0xD400, 0xD800))
    labels, got = moves(prefix, tmp_path, SWEEP)
    cells = {n: got["cells"][labels[n]] for n in ("lo", "hi", "way", "tick", "rate")}
    assert cells["lo"]["role"] == cells["hi"]["role"] == "sweep"
    assert cells["lo"]["rates"] == cells["hi"]["carries"] == [-1, 1]
    assert cells["lo"]["regs"] == [0xD402] and cells["hi"]["regs"] == [0xD403]
    assert cells["way"]["role"] == "flag" and cells["way"]["flips"] == [1]
    assert cells["tick"]["role"] == "counter" and cells["tick"]["sets"] == [5]
    assert cells["rate"]["role"] == "latch" and cells["rate"]["loads"]
    assert got["roles"] == {"counter": 1, "flag": 1, "latch": 1, "sweep": 2}


def test_a_byte_an_indexed_store_may_reach_is_left_out(prefix, tmp_path):
    """Nothing is said of a byte a store at an index no loop fixes may write."""
    src = """
entry:  INC sure
        INC near
        LDA sure
        AND #$03
        TAX
        STA near,X
        RTS
sure:   .byte 0
near:   .byte 0,0,0,0
end:
"""
    labels, got = moves(prefix, tmp_path, src)
    assert labels["near"] not in got["cells"]
    assert got["cells"][labels["sure"]]["steps"] == [1]


VOICES = """
entry:  LDX #$02
voice:  LDA dir,X
        BNE down
        LDA lo,X
        CLC
        ADC rate,X
        STA lo,X
        LDA hi,X
        ADC #$00
        STA hi,X
        CMP #$0E
        BNE out
        BEQ flip
down:   LDA lo,X
        SEC
        SBC rate,X
        STA lo,X
        LDA hi,X
        SBC #$00
        STA hi,X
        CMP #$08
        BNE out
flip:   LDA dir,X
        EOR #$01
        STA dir,X
out:    LDA lo,X
        STA $C000,X
        LDA hi,X
        STA $C003,X
        DEX
        BPL voice
        RTS
lo:     .byte 0,0,0
hi:     .byte 9,10,11
dir:    .byte 0,1,0
rate:   .byte 40,50,60
end:
"""


def test_each_voices_high_byte_knows_its_low_one(prefix, tmp_path):
    """The byte the low one's carry and borrow move is its high byte in every voice."""
    labels, got = moves(prefix, tmp_path, VOICES, gotos=1)
    cells = [got["cells"][labels["hi"] + v] for v in range(3)]
    assert [c["lows"] for c in cells] == [[labels["lo"] + v] for v in range(3)]
    assert not any("tests" in c for c in cells)


@pytest.mark.parametrize(
    "step, limit, carry",
    [(1, "$00", True), (3, "$03", True), (3, "$04", False), (1, "$40", False)],
)
def test_only_the_carry_of_a_constant_step_joins_two_bytes(prefix, tmp_path, step, limit, carry):
    """A byte raised where the other's step passes its end is its high byte; one raised
    where that reaches any other value is stepped on a condition."""
    test = "BNE" if limit == "$00" or limit == "$40" else "BCS"
    labels, got = moves(
        prefix,
        tmp_path,
        f"""
entry:  LDA lo
        CLC
        ADC #${step:02X}
        STA lo
        CMP #{limit}
        {test} done
        INC hi
done:   LDA hi
        STA $C000
        RTS
lo:     .byte 0
hi:     .byte 0
end:
""",
    )
    high = got["cells"][labels["hi"]]
    assert high.get("lows") == ([labels["lo"]] if carry else None)
    assert high.get("carries") == ([1] if carry else None)
    assert high.get("steps") == (None if carry else [1])
    assert high.get("tests", False) is not carry


#: A song as long as a byte position reaches.
SONG = f"song:   .byte {','.join(str(k & 15) for k in range(256))}\n"

AMOUNT = """
entry:  LDA rate
        {amount}
        CLC
        ADC lo
        STA lo
        {carry} done
        INC hi
done:   LDA lo
        STA $C000
        LDA hi
        STA $C001
        INC rate
        RTS
lo:     .byte 0
hi:     .byte 0
rate:   .byte 40
more:   .byte 3
end:
"""


@pytest.mark.parametrize(
    "amount, carry, rates, joined",
    [
        ("NOP", "BCC", [1], True),
        ("CLC\n        ADC more", "BCC", [1], True),
        ("NOP", "CMP #$40\n        BCC", [1], False),
        ("EOR #$FF", "BCC", [-1], True),
    ],
)
def test_the_carry_of_a_computed_amount_joins_two_bytes(
    prefix, tmp_path, amount, carry, rates, joined
):
    """However the amount added is made, its carry moves the high byte and a comparison of
    the sum does not; an inverted amount is taken off."""
    src = AMOUNT.format(amount=amount, carry=carry)
    labels, got = moves(prefix, tmp_path, src)
    low, high = (got["cells"][labels[n]] for n in ("lo", "hi"))
    assert low["rates"] == rates and high["carries" if joined else "steps"] == [1]
    assert (high.get("lows"), high.get("tests")) == (
        ([labels["lo"]], None) if joined else (None, True)
    )


def test_state_a_long_loop_clears_is_still_seen(prefix, tmp_path):
    """A loop over every voice's state fixes each address it stores to, however many turns
    it takes, and the first call, the only one to clear, stays one of the loop's: the
    positions are cursors."""
    src = """
entry:  LDA again
        BEQ play
        LDX #$29
        LDA #$00
clear:  STA pos,X
        DEX
        BPL clear
        STA again
play:   LDY pos
        LDA song,Y
        STA $C000
        INC pos
        LDY pos+41
        LDA song,Y
        STA $C001
        INC pos+41
        RTS
again:  .byte 1
"""
    src += f"pos:    .byte {','.join('0' * 42)}\n{SONG}end:\n"
    labels, got = moves(prefix, tmp_path, src)
    for at in (labels["pos"], labels["pos"] + 41):
        cell = got["cells"][at]
        assert (cell["role"], cell["steps"]) == ("cursor", [1])


@pytest.mark.parametrize("voice", [0, 1, 2])
def test_a_position_stepped_on_a_condition_is_a_cursor(prefix, tmp_path, voice):
    """The step a comparison alone decides is a step of its constant, no carry."""
    src = """
entry:  LDX #$02
voice:  LDY pos,X
        LDA song,Y
        STA $C000,X
        DEC wait,X
        BPL held
        LDA #$02
        STA wait,X
        INC pos,X
held:   DEX
        BPL voice
        RTS
pos:    .byte 0,1,2
wait:   .byte 2,1,0
"""
    labels, got = moves(prefix, tmp_path, src + SONG + "end:\n")
    cell = got["cells"][labels["pos"] + voice]
    assert (cell["role"], cell["steps"]) == ("cursor", [1]) and "carries" not in cell
