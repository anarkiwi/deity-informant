"""What one call does to each state byte, read from play as the body of an endless loop."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from awhbitahl import runfacts
from deity_informant import cgen
from deity_informant.cgen import llvmopt, mlir, playloop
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
    assert info["arrays"] == {"pos0": labels["pos"]} and "pos0[v1] =" in c


@pytest.mark.parametrize(
    "cell, name",
    [
        (None, "array"),
        (Cell(sets={0}), "latch"),
        (Cell(steps={1}, reads=True, regs={0xD401}), "pos"),
        (Cell(steps={-1}), "counter"),
        (Cell(flips={1}), "flag"),
        (Cell(rates={1}), "acc"),
        (Cell(rates={1, -1}), "sweep"),
        (Cell(rates={1, -1}, regs={0xD40A}), "pw_hi"),
        (Cell(rates={1}, regs={0xD416}), "cutoff_hi"),
        (Cell(rates={1}, regs={0xD400, 0xD402}), "acc"),
    ],
)
def test_an_array_is_called_after_what_its_bytes_do(cell, name):
    """A moved value goes by the one register it reaches, any other by its role."""
    assert kind(cell) == name


def test_a_word_moved_both_ways_is_a_sweep(prefix, tmp_path, monkeypatch):
    """The word is one sweep reaching both registers, the way a flag, the tempo a counter
    that starts again and the rate a byte loaded."""
    monkeypatch.setattr(T.W, "IO", (0xD400, 0xD800))
    labels, got = moves(prefix, tmp_path, SWEEP)
    cells = {n: got["cells"][labels[n]] for n in ("way", "tick", "rate")}
    assert got["words"] == {
        labels["lo"]: {
            "role": "sweep",
            "rates": [-1, 1],
            "by": [labels["rate"]],
            "high": labels["hi"],
            "regs": [0xD402, 0xD403],
        }
    }
    assert cells["way"]["role"] == "flag" and cells["way"]["flips"] == [1]
    assert cells["tick"]["role"] == "counter" and cells["tick"]["sets"] == [5]
    assert cells["rate"]["role"] == "latch" and cells["rate"]["loads"]
    assert got["roles"] == {"counter": 1, "flag": 1, "latch": 1, "sweep": 1}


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


def test_each_voices_two_bytes_are_a_word(prefix, tmp_path):
    """The byte the low one's carry and borrow move is its high byte in every voice."""
    labels, got = moves(prefix, tmp_path, VOICES, gotos=1)
    assert {lo: w["high"] for lo, w in got["words"].items()} == {
        labels["lo"] + v: labels["hi"] + v for v in range(3)
    }
    assert all(w["rates"] == [-1, 1] and "tests" not in w for w in got["words"].values())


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
    if carry:
        word = got["words"][labels["lo"]]
        assert (word["high"], word["steps"]) == (labels["hi"], [step]) and "tests" not in word
    else:
        high = got["cells"][labels["hi"]]
        assert high["steps"] == [1] and high["tests"] and not got["words"]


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
        ("EOR #$FF", "BCC", [-1], False),
    ],
)
def test_the_carry_of_a_computed_amount_joins_two_bytes(
    prefix, tmp_path, amount, carry, rates, joined
):
    """An amount and its carry move a word, a comparison of the sum only the high byte. An
    inverted amount is taken off its byte, whose carry the C keeps apart from the high one."""
    src = AMOUNT.format(amount=amount, carry=carry)
    labels, got = moves(prefix, tmp_path, src)
    if joined:
        word = got["words"][labels["lo"]]
        assert (word["high"], word["rates"]) == (labels["hi"], rates) and "tests" not in word
    else:
        low, high = (got["cells"][labels[n]] for n in ("lo", "hi"))
        assert low["rates"] == rates and high["steps"] == [1] and high["tests"]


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


def test_a_pointer_moved_on_by_a_record_is_a_cursor(prefix, tmp_path):
    """The word a read goes through, stepped by one constant and started again at the end of
    its song, is one cursor."""
    src = """
entry:  LDY #$00
        LDA (ptr),Y
        STA $C000
        INY
        LDA (ptr),Y
        STA $C001
        LDA ptr
        CLC
        ADC #$03
        STA ptr
        BCC near
        INC ptr+1
near:   LDY #$00
        LDA (ptr),Y
        BNE done
        LDA #lo(song)
        STA ptr
        LDA #hi(song)
        STA ptr+1
done:   RTS
ptr     = $FB
"""
    src = src.replace("ptr     = $FB\n", "").replace("ptr", "$FB").replace("$FB+1", "$FC")
    song = "song:   .byte 1,2,3,4,5,6,7,8,9,0,0,0\nend:\n"
    start = "entry:  LDA $FC\n        BNE play\n        LDA #lo(song)\n        STA $FB\n"
    start += "        LDA #hi(song)\n        STA $FC\nplay:"
    src = src.replace("entry:", start) + song
    labels, got = moves(prefix, tmp_path, src)
    word = got["words"][0xFB]
    assert (word["role"], word["high"], word["steps"]) == ("cursor", 0xFC, [3])
    assert word["base"] and labels["song"] in word["sets"]


#: A pitch a note's two bytes start, slid by a rate until the note ends.
SLIDE = """
entry:  DEC wait
        BPL slide
        LDA #$04
        STA wait
        LDY note
        LDA low,Y
        STA lo
        LDA high,Y
        STA hi
        JMP out
slide:  LDA way
        BNE down
        LDA lo
        CLC
        ADC rate
        STA lo
        LDA hi
        ADC #$00
        STA hi
        JMP out
down:   LDA lo
        SEC
        SBC rate
        STA lo
        LDA hi
        SBC #$00
        STA hi
out:    LDA lo
        STA $C000
        LDA hi
        STA $C001
        RTS
lo:     .byte 0
hi:     .byte 9
way:    .byte 1
wait:   .byte 0
rate:   .byte 40
note:   .byte 1
low:    .byte 3,130
high:   .byte 4,5
end:
"""


@pytest.mark.parametrize(
    "test",
    [
        "BEQ go",
        "LDA lo\n BNE go\n LDA hi\n BEQ done",
        "LDA hi\n BNE go\n LDA lo\n BEQ done",
        "LDA lo\n BNE go\n LDA hi\n CMP #$80\n BEQ done",
        "LDA hi\n CMP #$7C\n BNE go\n LDA lo\n BEQ done",
        "LDA lo\n ORA hi\n BEQ done",
        "LDA hi\n AND #$7F\n ORA lo\n BEQ done",
    ],
    ids=["none", "low-high", "high-low", "sign", "exponent", "both", "both-but-sign"],
)
def test_a_word_loaded_or_moved_is_one_value(prefix, tmp_path, test):
    """The halves of the slide, joined after the choice of the slid word, a note's bytes or the
    word as it was, are read as the word again, whatever test of its bits follows."""
    sound = SLIDE[SLIDE.index("out:") + 8 : SLIDE.index("        RTS")]
    src = SLIDE.replace(sound, f"{test}\ngo:     LDA #$01\n STA $C002\n")
    src = src.replace("entry:", f"entry:  {sound}").replace("LDA way\n", "LDA way\n BMI out\n")
    labels, got = moves(prefix, tmp_path, src.replace("        RTS", "done:   RTS"))
    word = got["words"][labels["lo"]]
    assert (word["role"], word["rates"], word["loads"]) == ("sweep", [-1, 1], True)
    assert word["high"] == labels["hi"]


def test_a_word_whose_bytes_also_move_one_by_one(prefix, tmp_path):
    """A step of the high byte alone counts in units of 256, a rate taken off the low one
    alone as one of the word."""
    src = """
entry:  LDA way
        BEQ word
        LDA lo
        SEC
        SBC rate
        STA lo
        DEC hi
        JMP out
word:   LDA lo
        CLC
        ADC rate
        STA lo
        LDA hi
        ADC #$00
        STA hi
out:    LDA lo
        STA $C000
        LDA hi
        STA $C001
        LDA way
        EOR #$01
        STA way
        RTS
lo:     .byte 0
hi:     .byte 0
way:    .byte 0
rate:   .byte 9
end:
"""
    labels, got = moves(prefix, tmp_path, src)
    word = got["words"][labels["lo"]]
    assert word["apart"] and "loads" not in word
    assert (word["rates"], word["steps"]) == ([-1, 1], [-256])


def test_each_half_of_a_word_reaches_its_own_register(prefix, monkeypatch):
    """A half of a voice's pulse width reaches its register and not the other half's, and the
    arrays are called for them."""
    monkeypatch.setattr(T.W, "IO", (0xD400, 0xD800))
    seen, real = [], playloop.info
    monkeypatch.setattr(
        playloop, "info", lambda cells, *a, **kw: seen.append(cells) or real(cells, *a, **kw)
    )
    src = VOICES.replace("out:    LDA lo,X", "out:    LDY regs,X\n        LDA lo,X")
    src = src.replace("STA $C000,X", "STA $D402,Y").replace("STA $C003,X", "STA $D403,Y")
    src = src.replace("end:", "regs:   .byte 0,7,14\nend:")
    assert "$C0" not in src
    img, labels, loaded = T.assemble(src)
    _, _, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        proof=runfacts.certify([bytes(img)], labels["entry"], [T.W.IO]),
    )
    for voice in range(3):
        halves = [seen[0][labels[n] + voice].regs for n in ("lo", "hi")]
        assert halves == [{0xD402}, {0xD403}]
    names = {at: name for name, at in info["arrays"].items()}
    assert (names[labels["lo"]], names[labels["hi"]]) == ("pw0_lo", "pw0_hi")


#: A song that plays until a byte of it ends it, is silenced by one call and stays stopped.
STOPPING = """
entry:  LDA state
        BMI over
        BNE hush
        LDX pos
        INC pos
        LDA song,X
        STA $C000
        CMP #$FF
        BNE done
        LDA #$40
        STA state
        RTS
hush:   LDA #$00
        STA $C001
        LDA #$80
        STA state
over:   LDA flip
        EOR #$01
        STA flip
        BNE done
        LDA #$02
        STA other
done:   LDA other
        STA $C002
        RTS
state:  .byte 0
pos:    .byte 0
flip:   .byte 0
other:  .byte 0
song:   .byte 1,2,3,$FF
end:
"""


def test_what_may_follow_each_state(prefix, tmp_path):
    """The constants a call may leave in a byte for each it stores or finds by a comparison;
    none said of a byte that is stepped."""
    labels, got = moves(prefix, tmp_path, STOPPING)
    cells = got["cells"]
    assert cells[labels["state"]]["after"] == {0: [0, 0x40], 0x40: [0x80], 0x80: [0x80]}
    assert cells[labels["other"]]["after"] == {2: [2]}
    assert "after" not in cells[labels["pos"]]


def test_states_taken_in_turn(prefix, tmp_path):
    """Three states taken in turn each time a counter runs out, back to the first: each may
    stay or go to its next alone."""
    src = """
entry:  DEC wait
        BPL done
        LDA #$02
        STA wait
        LDA state
        BEQ one
        CMP #$01
        BEQ two
        LDA #$00
        BEQ set
one:    LDA #$01
        BNE set
two:    LDA #$05
set:    STA state
        STA $C000
done:   RTS
state:  .byte 0
wait:   .byte 0
end:
"""
    labels, got = moves(prefix, tmp_path, src, 24)
    after = got["cells"][labels["state"]]["after"]
    assert after == {0: [0, 1], 1: [1, 5], 5: [0, 5]}


#: The pulse width of the instrument a voice plays, swept in the instrument itself between two
#: bounds of its high byte, whose top bits are kept clear.
INSTRUMENT = """
entry:  LDX #$01
voice:  LDY plays,X
        LDA way,X
        BNE down
        LDA wide,Y
        CLC
        ADC rate,Y
        STA wide,Y
        LDA high,Y
        ADC #$00
        AND #$0F
        STA high,Y
        CMP #$0E
        BNE out
        INC way,X
        BNE out
down:   LDA wide,Y
        SEC
        SBC rate,Y
        STA wide,Y
        LDA high,Y
        SBC #$00
        AND #$0F
        STA high,Y
        CMP #$08
        BNE out
        DEC way,X
out:    LDA wide,Y
        STA $D402
        LDA high,Y
        STA $D403
        LDA #$07
        STA last,Y
        DEX
        BPL voice
        INC plays
        LDA plays
        AND #$03
        STA plays
        RTS
plays:  .byte 0,2
way:    .byte 0,1
wide:   .byte 0,1,2,3
high:   .byte 9,10,11,12
rate:   .byte 40,50,60,70
last:   .byte 0,0,0,0
end:
"""


def test_an_element_an_index_picks_is_swept(prefix, tmp_path, monkeypatch):
    """No byte of the instruments has a constant address, but what is stored is what the same
    element held, moved both ways: a sweep of words, and beside it an array only stored to."""
    monkeypatch.setattr(T.W, "IO", (0xD400, 0xD800))
    labels, got = moves(prefix, tmp_path, INSTRUMENT, gotos=None)
    found = got["elements"]
    assert found.keys() == {labels["wide"], labels["last"]}
    wide = found[labels["wide"]]
    assert (wide["role"], wide["rates"], wide["high"]) == ("sweep", [-1, 1], labels["high"])
    assert wide["regs"] == [0xD402, 0xD403] and wide["by"] == [labels["rate"]]
    last = found[labels["last"]]
    assert (last["role"], last["sets"]) == ("latch", [7])
    assert last["sets"] == [7]


def test_a_store_at_another_index_is_no_update(prefix, tmp_path):
    """The sum of what one element holds is loaded, not added, where another takes it."""
    src = """
entry:  INC at
        LDA at
        AND #$03
        TAX
        LDA data,X
        CLC
        ADC #$02
        INX
        STA data,X
        STA $C000
        RTS
at:     .byte 0
data:   .byte 0,0,0,0,0
end:
"""
    labels, got = moves(prefix, tmp_path, src)
    found = got["elements"][labels["data"] + 1]
    assert (found["role"], found["loads"]) == ("latch", True) and "steps" not in found


@pytest.mark.parametrize(
    "made, want",
    [
        ("", {5}),
        ("%x = select i1 %c, i8 3, i8 -1", {3, 255}),
        ("%x = phi i8 [ 1, %a ], [ %y, %b ]\n  %y = freeze i8 2", {1, 2}),
        ("%x = phi i8 [ 1, %a ], [ %x, %b ]", {1}),
        ("%x = trunc i16 %y to i8\n  %y = select i1 %c, i16 258, i16 7", {2, 7}),
        ("%x = trunc i16 %y to i8\n  %y = and i16 %z, 255\n  %z = zext i8 4 to i16", {4}),
        ("%x = trunc i16 %y to i8\n  %y = and i16 %z, 15", {None}),
        ("%x = zext i1 %c to i8", {None}),
        ("%x = load i8, ptr %p, align 1", {None}),
        ("%x = tail call i8 @io_read(i64 1)", {None}),
        ("%x = add i8 %y, 1", {None}),
        ("%x = phi i8 [ %init.7, %a ], [ 1, %b ]\n  %init.7 = call i8 @cell.7()", {None}),
        ("%x = trunc i16 %y to i8\n  %y = lshr i16 %z, 8", None),
        ("%x = trunc nuw i16 %y to i8\n  %y = or disjoint i16 %z, %w", None),
    ],
)
def test_what_a_call_leaves_is_read_through_choices_and_casts(made, want):
    copy = f"define void @f() {{\n  {made}\n  call void @next(i8 {'%x' if made else 5})\n}}\n"
    assert llvmopt.left(copy) == want


def test_a_copy_read_as_text_is_as_one_imported(prefix, tmp_path, monkeypatch):
    """The import read where a word is joined finds what the text gives."""
    for src in (STOPPING, SWEEP, CURSOR):
        _, got = moves(prefix, tmp_path, src)
        with monkeypatch.context() as patch:
            patch.setattr(llvmopt, "left", lambda copy: None)
            assert moves(prefix, tmp_path, src)[1] == got


def test_store_with_a_gap_preserves_the_counter_in_it(prefix):
    """The indexed store alternates between the two bytes flanking a counter."""
    src = """
entry:  INC tick
        LDA tick
        AND #2
        TAX
        STA first,X
        LDA tick
        STA $C000
        RTS
first:  .byte 0
tick:   .byte 0,0
end:
"""
    img, labels, loaded = T.assemble(src)
    entry = labels["entry"]
    proof = runfacts.certify([bytes(img)], entry, [T.W.IO])
    _, _, info = cgen.translate(
        img, [(entry, "entry")], [T.W.IO], loaded=loaded, prefix=prefix, proof=proof
    )
    assert info["state_moves"]["cells"][labels["tick"]]["steps"] == [1]


@pytest.mark.parametrize(
    "change, operation",
    [
        ("ASL A", ("shift", 1)),
        ("LSR A", ("shift", -1)),
        ("CLC\n        ADC #3\n        AND #15", ("step", 3, 16)),
    ],
)
def test_carried_operations(prefix, tmp_path, change, operation):
    """The actual loop supplies an operation summary without reconstructing paths."""
    src = f"""
entry:  LDA phase
        {change}
        STA phase
        STA $C000
        RTS
phase:  .byte $57
end:
"""
    labels, report = moves(prefix, tmp_path, src)
    assert report["cells"][labels["phase"]]["operations"] == [operation]


def test_masked_reload(prefix, tmp_path):
    """An externally reloaded byte can have the same bits cleared repeatedly."""
    labels, report = moves(
        prefix,
        tmp_path,
        """
entry:  LDX phase
        STX $C001
        LDA $C002
        BNE store
        TXA
        AND #$F0
store:  STA phase
        STA $C000
        RTS
phase:  .byte $57
end:
""",
    )
    row = report["cells"].get(labels["phase"])
    assert row and "operations" in row, report
    assert row["operations"] == [("clear", 15)]
    assert row["reloads"] == ["unknown"]


def test_shared_address_demands():
    """Two address masks overlap on the same load, which terminates the backward slice."""
    fn = mlir.parse(""""func.func"() <{function_type = (!llvm.ptr) -> (), sym_name = "play"}> ({
        ^bb0(%p: !llvm.ptr):
        %v = "llvm.load"(%p) : (!llvm.ptr) -> i8
        %a = "arith.constant"() <{value = 7 : i8}> : () -> i8
        %b = "arith.constant"() <{value = 12 : i8}> : () -> i8
        %x = "arith.andi"(%v, %a) : (i8, i8) -> i8
        %y = "arith.andi"(%v, %b) : (i8, i8) -> i8
        "func.return"() : () -> ()
        }) : () -> ()""")
    loop = playloop._Loop(fn.regions[0])
    made = loop.demands(["%x", "%y"])
    assert made["%v"] == 15 and "%p" not in made
    assert loop.makes("%x")["%v"] == 7
