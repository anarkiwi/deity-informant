"""Under what state a call makes each move, by what the calls of the program itself do."""

import itertools
from functools import reduce
from itertools import product
from operator import add, eq, ge, lt, ne, xor
from types import SimpleNamespace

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
#: A count compared with a tempo another byte holds, which changes when a third says so.
VERSUS = """
entry:  INC count
        LDA count
        CMP tempo
        BCC out
        LDA #$00
        STA count
        INC row
        LDA row
        AND #$07
        BNE out
        LDA tempo
        EOR #$05
        STA tempo
out:    LDA count
        STA $C000
        LDA row
        STA $C001
        RTS
count:  .byte 0
row:    .byte 0
tempo:  .byte 3
end:
"""

PROGRAMS = {"gated": GATED, "sweep": SWEEP, "cursor": CURSOR, "search": SEARCH, "versus": VERSUS}


class Call:
    """The values each byte may have at each moment of a call that found ``ram``, None any."""

    def __init__(self, ram):
        self.ram, self.made = ram, {}

    def at(self, a, n):
        """The values the byte at ``a`` may have once every move of it until ``n`` is made."""
        said = [v for m, v in self.made.get(a, ()) if m <= n]
        return said[-1] if said else {self.ram[a & 0xFFFF]}

    def byte(self, place):
        """The values the byte at ``place`` may have."""
        if "byte" in place:
            x = self.byte(place["byte"])
            return x and {v + place["add"] & 255 for v in x}
        if "cell" in place:
            return self.at(place["cell"], place.get("seq", 0))
        if place.get("at") is None:
            return None
        at = place["at"] if isinstance(place["at"], dict) else {"cell": place["at"]}
        index = self.byte(at)
        if index is None:
            return None
        if "element" in place:
            return {self.ram[place["element"] + (v + place["plus"]) % 256 & 0xFFFF] for v in index}
        low, *high = place["from"]
        if isinstance(low, dict) or high != [low + 1]:
            return None
        base = sum(self.ram[a] << 8 * n for n, a in enumerate(place["from"]))
        return {self.ram[base + v + place["plus"] & 0xFFFF] for v in index}

    def term(self, t):
        """Whether term ``t`` holds, None where that is not said."""
        if not isinstance(t, list):
            return None
        place, how, *k = t
        if (xs := self.byte(place)) is None:
            return None
        if how == "in":
            ways = {
                any((x - a) % 256 <= (b - a) % 256 for a, b in zip(k[::2], k[1::2])) for x in xs
            }
        elif how in ("&", "!&"):
            ways = {(x & k[0] == k[1]) == (how == "&") for x in xs}
        elif (ys := self.byte(k[0])) is None:
            return None
        else:
            fn = {"==": eq, "!=": ne, "<": lt, ">=": ge}[how]
            ways = {fn(x, y) for x in xs for y in ys}
        return ways.pop() if len(ways) == 1 else None

    def holds(self, when):
        """Whether one of the alternatives ``when`` holds, None where one may."""
        ways = []
        for way in when:
            said = [self.term(t) for t in way]
            ways.append(False if False in said else None if None in said else True)
        return True if True in ways else None if None in ways else False

    def make(self, at, n, made):
        """Make those of ``made`` that happen at ``n`` to the byte or word ``at``."""
        had = [self.at(a, n) for a in at]
        size = 256 ** len(at)
        was = (
            None
            if None in had
            else {sum(x << 8 * i for i, x in enumerate(h)) for h in product(*had)}
        )
        said = [(m, self.holds(m["when"])) for m in made]
        sure = [m for m, h in said if h]
        assert len(sure) < 2, sure
        out = set() if sure else was
        for m in sure or [m for m, h in said if h is None]:
            (how,) = m.keys() - {"seq", "when"}
            new = {"set": lambda x, k: k, "step": add, "flip": xor}.get(how)
            known = new and (how == "set" or was is not None) and out is not None
            out = out | {new(x, m[how]) % size for x in was or {0}} if known else None
        for i, a in enumerate(at):
            now = None if out is None else {x >> 8 * i & 255 for x in out}
            self.made.setdefault(a, []).append((n, now))


def holds(when, ram):
    """Whether one of the alternatives ``when`` holds in ``ram``, None where one may."""
    return Call(ram).holds(when)


@pytest.mark.parametrize("src", PROGRAMS.values(), ids=PROGRAMS)
def test_the_moves_in_order_are_what_a_call_does(prefix, tmp_path, src):
    """Making the moves of each call in order, from the state it found, leaves what the program
    does, call after call."""
    img, labels, _ = T.assemble(src)
    got = moves(prefix, tmp_path, src, gotos=None)[1]
    mpu = NativeMPU(memory=NativeMemory(bytes(img)))
    rows = [((int(a),), r) for a, r in got["cells"].items()]
    rows += [((int(a), r["high"]), r) for a, r in got["words"].items()]
    todo = {}
    for at, row in rows:
        for m in row["moves"]:
            todo.setdefault((m["seq"], at), []).append(m)
    now, exact, changed = [int(x) for x in mpu.memory[0:0x10000]], 0, 0
    for _ in range(300):
        call = Call(now)
        for (n, at), made in sorted(todo.items()):
            call.make(at, n, made)
        mpu.run_to_rts(labels["entry"], 0, 10_000)
        was, now = now, [int(x) for x in mpu.memory[0:0x10000]]
        for a in (a for at, _ in rows for a in at):
            may = call.at(a, len(img))
            assert may is None or now[a] in may, (a, was[a], now[a], may)
            exact += may == {now[a]}
            changed += was[a] != now[a]
    # Through a pointer or a loop the replay does not know what is read.
    assert changed > 100 and (exact > 0) == (src in (GATED, SWEEP, VERSUS))


def test_a_tempo_is_tested_as_it_was_stepped(prefix, tmp_path):
    """The step is made on every call, what starts the tempo again by the byte it left; a flag
    is tested as the call found it, a level as either way moved it."""
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    step, load = got["cells"][labels["tick"]]["moves"]
    stepped = {"cell": labels["tick"], "seq": step["seq"]}
    ended = [stepped, "in", 128, 255]
    assert (step["step"], step["when"]) == (-1, [[]]) and load["seq"] > step["seq"]
    assert load["load"] == {"source": [labels["speed"]], "streams": []}
    assert load["when"] == [[ended]] and labels["speed"] not in got["cells"]
    (flip,) = got["cells"][labels["way"]]["moves"]
    level = got["cells"][labels["level"]]["moves"]
    after = {"cell": labels["level"], "seq": max(m["seq"] for m in level) + 1}
    assert flip["flip"] == 128 and flip["when"] == [[ended, [after, "&", 3, 0]]]
    up = next(m for m in level if m.get("step") == 1)
    assert up["when"] == [[ended, [{"cell": labels["way"]}, "in", 0, 127]]]


def test_a_byte_counted_down_to_zero_is_a_counter(prefix, tmp_path):
    """LLVM makes one saturating difference of the test and the step."""
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    for a in range(labels["left"], labels["left"] + 3):
        row = got["cells"][a]
        step, stay = row["moves"]
        assert row["role"] == "counter" and (step["step"], stay["set"]) == (-1, 0)
        assert step["when"] == [[]] and stay["when"] == [[[{"cell": a}, "in", 0, 0]]]


def test_a_position_starts_again_by_the_byte_it_came_to(prefix, tmp_path):
    """The mark is read at the position as it was stepped, through the pointer in zero page, from
    the arrays its two bytes were loaded from."""
    labels, got = moves(prefix, tmp_path, CURSOR)
    for at in range(labels["pos"], labels["pos"] + 3):
        step, start = got["cells"][at]["moves"]
        (((place, *ends),),) = start["when"]
        assert (step["step"], step["when"], start["set"]) == (1, [[]], 0)
        assert ends == ["in", 255, 255] and place["stream"] == [0xFB, 0xFC]
        assert (place["at"], place["plus"]) == ({"cell": at, "seq": step["seq"]}, 0)
        assert place["from"] == [labels["plo"], labels["phi"]]


def test_a_value_a_way_passes_over_is_none_the_state_takes(prefix):
    """A byte stepped before it is chosen, on one way alone, is moved where it is chosen."""
    text = f"""
declare i8 @cell.7() memory(none)
declare i8 @cell.8() memory(none)
define void @{llvmopt.MAIN}() {{
  %init.7 = call i8 @cell.7()
  %init.8 = call i8 @cell.8()
  br label %call
call:
  %x = phi i8 [ %init.7, %0 ], [ %z, %out ]
  %w = phi i8 [ %init.8, %0 ], [ %v, %out ]
  %v = add i8 %w, 1
  %y = add i8 %x, 3
  %c = icmp ult i8 %v, 9
  br i1 %c, label %yes, label %out
yes:
  br label %out
out:
  %z = phi i8 [ %x, %call ], [ %y, %yes ]
  br label %call
}}
"""
    loop = playloop._Loop(llvmopt.loops(text, prefix)[llvmopt.MAIN], states=True)
    made = {a: playloop._moves(loop.paths, m) for a, m in playloop.moves(loop).items()}
    (each,), (some,) = made[8], made[7]
    assert (each["step"], each["when"], some["step"]) == (1, [[]], 3)
    assert some["when"] == [[[{"cell": 8, "seq": each["seq"]}, "in", 0, 8]]]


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
    loop = playloop._Loop(llvmopt.loops(text, prefix)[llvmopt.MAIN], states=True)
    said = playloop._moves(loop.paths, playloop.moves(loop)[7])
    for x in range(256):
        call = Call({7: x})
        for n in sorted({m["seq"] for m in said}):
            call.make((7,), n, [m for m in said if m["seq"] == n])
        assert call.at(7, len(said) + 9) == {fn(x, k)}, x


class Bare(conditions.Paths):
    """Conditions of places alone, those with a name but ``?``."""

    def __init__(self):  # pylint: disable=super-init-not-called
        self.begin(lambda place: {place[0]: place[1]} if place[0] != "?" else None)
        self.loop = SimpleNamespace(types={})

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
    when = [[[{"cell": 5}, *conditions.terms(mask)]]]
    assert {x for x in range(256) if holds(when, {5: x})} == values


@pytest.mark.parametrize("a, b", list(itertools.permutations(SETS, 2)))
def test_a_condition_is_written_as_what_it_is(a, b):
    """Two bytes' condition is written so that it holds of the pairs it does; joined with one of
    no name, what is sure stays so and the rest is marked."""
    paths = Bare()
    x, y = paths.among(("cell", 5), SETS[a]), paths.among(("cell", 6), SETS[b])
    odd = paths.unknown("odd")
    both, some = paths.spelled(x & ~y), paths.spelled(x | y & odd)
    for i, j in product(range(0, 256, 5), range(0, 256, 3)):
        ram = {5: i, 6: j}
        assert holds(both, ram) == (i in SETS[a] and j not in SETS[b])
        assert holds(some, ram) == (True if i in SETS[a] else None if j in SETS[b] else False)


def test_what_takes_too_many_alternatives_is_said_of_fewer_places():
    """A condition of more alternatives than are written is written with a place unsaid, which
    it is said to turn on, and holds or may hold wherever it did."""
    paths, at = Bare(), range(10, 16)
    odd = [paths.among(("cell", a), {x for x in range(256) if x.bit_count() & 1}) for a in at]
    said = paths.spelled(paths.among(("cell", 7), {1}) & reduce(lambda x, y: x & ~y | ~x & y, odd))
    assert len(said) <= conditions.MOST and sum(isinstance(way[-1], dict) for way in said)
    ram = dict.fromkeys(at, 0) | {7: 1}
    assert holds(said, ram | {10: 1}) is None and holds(said, ram | {10: 1, 7: 2}) is False


def test_two_bytes_are_compared_by_name(prefix, tmp_path):
    """A count that has come to a tempo kept in another byte is told by the two."""
    labels, got = moves(prefix, tmp_path, VERSUS, gotos=None)
    step, start = got["cells"][labels["count"]]["moves"]
    stepped, tempo = {"cell": labels["count"], "seq": step["seq"]}, {"cell": labels["tempo"]}
    assert (step["step"], step["when"], start["set"]) == (1, [[]], 0)
    assert start["when"] == [[[stepped, ">=", tempo]]]


def test_every_block_has_its_way():
    """The ways of a loop no call leaves, and the first block in it."""
    blocks = [mlir.Block(name=n) for n in "abc"]
    for block, to in zip(blocks, ("b", "c", "b")):
        block.ops.append(type("End", (), {"edges": lambda _, to=to: [(to, (), None)]})())
    graph, first = conditions.flow(blocks)
    assert first == "b" and set(graph.edges) == {("a", "b"), ("b", "c"), ("c", "b")}
