"""Under what state a call makes each move, by what the calls of the program itself do."""

import itertools

import numpy as np
import pytest
from jennings.devices.mpu6502 import NativeMPU
from jennings.memory import NativeMemory

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_playloop import CURSOR, SWEEP, moves
from deity_informant.cgen import conditions, llvmopt, mlir, playloop

pytestmark = T.pytestmark

#: A tempo stepped, then tested, that starts again as a byte play leaves alone; a level moved the
#: way a sign says; bytes counted down to zero and left there by a loop, each of which that comes
#: to zero counts another up.
GATED = """
entry:  DEC tick
        BPL out
        LDA speed
        STA tick
        LDA way
        BMI down
        INC level
        BNE turn
down:   DEC level
turn:   LDA level
        AND #$03
        BNE out
        LDA way
        EOR #$80
        STA way
out:    LDX #$02
each:   LDA left,X
        BEQ skip
        DEC left,X
        BNE skip
        INC over
skip:   DEX
        BPL each
        LDA level
        STA $C000
        LDA over
        STA $C001
        RTS
tick:   .byte 2
speed:  .byte 1
way:    .byte 0
level:  .byte 1
over:   .byte 0
left:   .byte 9,4,200
end:
"""
#: A byte searched for by a loop whose turns no constant bounds, by a mark that ends the list, and
#: kept; the last one found is told by another that a list ended.
SEARCH = """
entry:  LDY from
look:   LDA list,Y
        BEQ none
        INY
        CMP want
        BNE look
        STY from
        STA held
        INC want
        LDA want
        AND #$03
        STA want
        JMP out
none:   LDY #$00
        STY from
        LDA ended
        EOR #$01
        STA ended
out:    LDA held
        STA $C000
        LDA ended
        STA $C001
        RTS
from:   .byte 0
want:   .byte 1
held:   .byte 0
ended:  .byte 0
list:   .byte 3,1,2,5,3,1,1,2,9,3,0
end:
"""


def term(t, ram):
    """Whether term ``t`` holds in ``ram``, None where that is not said."""
    if t is None:
        return None
    place, how, k, *rest = t
    if "cell" in place:
        x = ram[place["cell"]]
    elif "stream" in place:
        low, high = place["from"][0], place["from"][-1]
        if len(place["from"]) != 2 or place["at"] is None or high - low != 1:
            return None
        x = ram[(ram[low] + 256 * ram[high] + ram[place["at"]] + place["plus"]) & 0xFFFF]
    else:
        return None
    return {
        "==": x == k,
        "!=": x != k,
        "<": x < k,
        ">=": x >= k,
        "&": rest and x & k == rest[0],
    }[how]


def holds(when, ram):
    """Whether one of the alternatives ``when`` holds in ``ram``, None where one may."""
    ways = []
    for way in when:
        said = [term(t, ram) for t in way]
        ways.append(False if False in said else None if None in said else True)
    return True if True in ways else None if None in ways else False


def broken(row, address, was, now):
    """What is wrong with ``row`` for a call that finds memory ``was`` and leaves ``now``."""
    size, b, c = 256, was[address], now[address]
    if high := row.get("high"):
        size, b, c = 65536, b + 256 * was[high], c + 256 * now[high]
    fits, out = b == c, []
    for move in row["moves"]:
        ((how, k),) = ((k, v) for k, v in move.items() if k != "when")
        if (sure := holds(move["when"], was)) is False:
            continue
        want = {"set": k, "step": (b + k) % size, "flip": b ^ k}[how] if how in KNOWN else c
        fits |= want == c
        if sure and want != c:
            out.append(("did not", move))
    return out if fits else [*out, ("no move", b, c)]


KNOWN = ("set", "step", "flip")


@pytest.mark.parametrize(
    "src", [GATED, SWEEP, CURSOR, SEARCH], ids="gated sweep cursor search".split()
)
def test_every_call_moves_what_is_said_and_no_more(prefix, tmp_path, src):
    """Over the calls of the program, each move said to be made is, and no byte changes but by
    one that may be."""
    img, labels, _ = T.assemble(src)
    got = moves(prefix, tmp_path, src, gotos=None)[1]
    mpu = NativeMPU(memory=NativeMemory(bytes(img)))
    rows = [(int(a), r) for kind in ("cells", "words") for a, r in got[kind].items()]
    assert rows
    now, changed = [int(x) for x in mpu.memory[0:0x10000]], 0
    for _ in range(400):
        was = now
        mpu.run_to_rts(labels["entry"], 0, 10_000)
        now = [int(x) for x in mpu.memory[0:0x10000]]
        changed += was != now
        assert not [(a, x) for a, row in rows for x in broken(row, a, was, now)]
    assert changed > 100


def test_a_tempo_is_told_by_the_value_a_call_finds(prefix, tmp_path):
    """The test is of the byte stepped, the condition of the one there was: what starts it again
    is what no step is made under."""
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    tick = {"cell": labels["tick"]}
    ended = [[[tick, "==", 0]], [[tick, ">=", 129]]]
    assert got["cells"][labels["tick"]]["moves"] == [
        {"load": {"source": [labels["speed"]], "streams": []}, "when": ended},
        {"step": -1, "when": [[[tick, ">=", 1], [tick, "<", 129]]]},
    ]
    assert labels["speed"] not in got["cells"]
    down = next(m for m in got["cells"][labels["level"]]["moves"] if m.get("step") == -1)
    assert down["when"] == [[*way, [{"cell": labels["way"]}, "&", 128, 128]] for way in ended]


def test_a_byte_counted_down_to_zero_is_a_counter(prefix, tmp_path):
    """LLVM makes one saturating difference of the test and the step."""
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    for a in range(labels["left"], labels["left"] + 3):
        row = got["cells"][a]
        assert row["role"] == "counter" and row["moves"] == [
            {"set": 0, "when": [[[{"cell": a}, "==", 0]]]},
            {"step": -1, "when": [[[{"cell": a}, "!=", 0]]]},
        ]


def test_a_position_starts_again_by_the_byte_after_the_one_played(prefix, tmp_path):
    """The mark is read past the position the call found, through the pointer in zero page, from
    the arrays its two bytes were loaded from."""
    labels, got = moves(prefix, tmp_path, CURSOR)
    for at in range(labels["pos"], labels["pos"] + 3):
        set_, step = got["cells"][at]["moves"]
        (((place, *ends),),), (((same, *goes),),) = set_["when"], step["when"]
        assert (ends, goes) == (["==", 255], ["!=", 255]) and place == same
        assert place["stream"] == [0xFB, 0xFC] and (place["at"], place["plus"]) == (at, 1)
        assert place["from"] == [labels["plo"], labels["phi"]]


@pytest.mark.parametrize(
    "name, fn",
    {
        "usub.sat": lambda a, b: max(a - b, 0),
        "uadd.sat": lambda a, b: min(a + b, 255),
        "umin": min,
        "umax": max,
        "smin": lambda a, b: min(a, b, key=lambda x: x ^ 128),
        "smax": lambda a, b: max(a, b, key=lambda x: x ^ 128),
    }.items(),
)
def test_a_choice_llvm_makes_one_operation_of_is_read_as_one(prefix, name, fn):
    """What a call leaves in a byte is, for each value found, what the operation gives."""
    k = 200
    text = f"""
declare i8 @cell.7() memory(none)
declare i8 @llvm.{name}.i8(i8, i8)
define void @{llvmopt.MAIN}() {{
  %init.7 = call i8 @cell.7()
  br label %call
call:
  %x = phi i8 [ %init.7, %0 ], [ %y, %call ]
  %y = call i8 @llvm.{name}.i8(i8 %x, i8 {k - 256})
  br label %call
}}
"""
    loop = playloop._Loop(llvmopt.loops(text, prefix)[llvmopt.MAIN])
    cell = playloop.steps(loop)[7]
    assert not cell.loads
    said = playloop._moves(loop.paths, cell.moves)
    for x in range(256):
        ram = {7: x}
        makes = {
            m["set"] if "set" in m else x + m["step"] & 255 for m in said if holds(m["when"], ram)
        }
        assert (makes or {x}) == {fn(x, k)}, x


class Bare(conditions.Paths):
    """Conditions of places alone, those with a name but ``?``."""

    def __init__(self):  # pylint: disable=super-init-not-called
        self.bdd = conditions.cudd.BDD()
        self.always, self.never = self.bdd.true, self.bdd.false
        self.vars, self.place, self.tables, self.said, self.split = {}, {}, {}, {}, {}
        self.name = lambda place: {place[0]: place[1]} if place[0] != "?" else None

    def among(self, place, values):
        """The condition that ``place`` is one of ``values``."""
        return self._held(place, np.isin(np.arange(256), list(values)))


SETS = {
    "one": {7},
    "but one": set(range(256)) - {7},
    "below": set(range(9)),
    "above": set(range(9, 256)),
    "between": set(range(4, 99)),
    "bits": {x for x in range(256) if x & 0x31 == 0x11},
    "not bits": {x for x in range(256) if x & 3},
    "minus": set(range(128, 256)),
    "apart": {1, 2, 3, 77, 200},
}


@pytest.mark.parametrize("values", SETS.values(), ids=SETS)
def test_terms_hold_of_the_values_alone(values):
    """The terms of a set of values are true of each of them and of no other."""
    mask = sum(1 << x for x in values)
    when = [[[{"cell": 5}, *t] for t in way] for way in conditions.terms(mask)]
    assert {x for x in range(256) if holds(when, {5: x})} == values


@pytest.mark.parametrize("a, b", list(itertools.permutations(SETS, 2)))
def test_a_condition_is_written_as_what_it_is(a, b):
    """Two bytes' condition is written so that it holds of the pairs it does; joined with one of
    no name, what is sure stays so and the rest is marked."""
    paths = Bare()
    x, y = paths.among(("cell", 5), SETS[a]), paths.among(("cell", 6), SETS[b])
    odd = paths.unknown("odd")
    both, some = paths.spelled(x & ~y), paths.spelled(x | y & odd)
    for i, j in itertools.product(range(0, 256, 5), range(0, 256, 3)):
        ram = {5: i, 6: j}
        assert holds(both, ram) == (i in SETS[a] and j not in SETS[b])
        assert holds(some, ram) == (True if i in SETS[a] else None if j in SETS[b] else False)


def test_what_takes_too_many_alternatives_is_said_of_fewer_places():
    """A condition of more alternatives than are written is written with a place unsaid, and
    holds or may hold wherever it did."""
    paths = Bare()
    odd = [paths.among(("cell", a), {x for x in range(256) if x.bit_count() & 1}) for a in (5, 6)]
    when = paths.among(("cell", 7), {1}) & (odd[0] & ~odd[1] | ~odd[0] & odd[1])
    said = paths.spelled(when)
    assert len(said) <= conditions.MOST and all(None in way for way in said)
    assert holds(said, {5: 1, 6: 0, 7: 1}) is None and holds(said, {5: 1, 6: 0, 7: 2}) is False


def test_every_block_has_its_way():
    """The ways of a loop no call leaves, and the first block in it."""
    blocks = [mlir.Block(name=n) for n in "abc"]
    for block, to in zip(blocks, ("b", "c", "b")):
        block.ops.append(type("End", (), {"edges": lambda _, to=to: [(to, (), None)]})())
    graph, first = conditions.flow(blocks)
    assert first == "b" and set(graph.edges) == {("a", "b"), ("b", "c"), ("c", "b")}
