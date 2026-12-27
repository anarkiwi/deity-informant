"""Under what state a call makes each move, by what the calls of the program itself do."""

import gc
import itertools
import sys
from functools import reduce
from itertools import product
from operator import add, and_, eq, ge, lt, ne, or_, sub, xor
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

#: A count kept within a limit another byte holds, both of which a way in may have started again.
LIMIT = """
entry:  DEC tick
        BPL in
        LDA #$03
        STA tick
        LDX from
        LDA counts,X
        STA count
        LDA limits,X
        STA limit
        INX
        TXA
        AND #$03
        STA from
in:     LDA count
        CLC
        ADC #$03
        CMP limit
        BCC keep
        LDA limit
keep:   STA count
        STA $C000
        RTS
tick:   .byte 0
from:   .byte 0
count:  .byte 0
limit:  .byte 9
counts: .byte 1,7,4,20
limits: .byte 9,30,5,22
end:
"""
OPS = {"add": add, "sub": sub, "and": and_, "or": or_, "xor": xor}
OPS["shift"] = lambda x, k: x << k if k > 0 else x >> -k
#: Commands read until a note is: what one turn of the loop sets is there whatever the last one
#: found.
TURNS = """
entry:  LDX pos
next:   LDA song,X
        INX
        CMP #$04
        BCC rest
        CMP #$40
        BCC note
        CMP #$C0
        BCS over
        STA mode
        STA $C002
over:   STA $C001
        JMP next
note:   STA $C000
        INC mode
rest:   TXA
        AND #$07
        STA pos
        RTS
pos:    .byte 0
mode:   .byte 0
song:   .byte $81,$01,$C0,$90,$02,$03,$C1,$05,$04,$82,$07
end:
"""
#: A byte read at a position two flags each add one to, a pointer loaded from halves and moved on,
#: and a byte of an array read after the array is stored to.
VALUES = """
entry:  LDY #$00
        LDA ($FB),Y
        STA $C002
        LDA kept
        STA $C003
        LDA last
        STA $C004
        INC count
        LDA count
        AND #$03
        TAY
        LDX base
        LSR
        BCC one
        STA $C000
        INX
one:    LDA count
        AND #$04
        BEQ two
        STA $C001
        INX
two:    LDA data,X
        STA kept
        LDA lows,Y
        CLC
        ADC #$05
        STA $FB
        LDA highs,Y
        ADC #$00
        STA $FC
        LDA kept
        STA made,Y
        LDA made+2
        STA last
        RTS
count:  .byte 0
base:   .byte 1
kept:   .byte 0
last:   .byte 0
data:   .byte 9,8,7,6
lows:   .byte $F0,$FE,$10,$20
highs:  .byte $20,$20,$21,$21
made:   .byte 1,2,3,4
end:
"""
#: A byte of the state stored to by its address and read at an index, and one no store reaches.
FLAGS = """
entry:  LDA seen
        STA $C002
        LDA other
        STA $C003
        INC count
        LDA count
        AND #$01
        STA flags
        LDY voice
        LDA flags,Y
        STA seen
        STA $C000
        LDA rest,Y
        STA other
        STA $C001
        INY
        CPY #$03
        BCC on
        LDY #$00
on:     STY voice
        RTS
count:  .byte 0
voice:  .byte 0
seen:   .byte 0
other:  .byte 0
flags:  .byte 0,5,6
rest:   .byte 7,8,9
end:
"""
PROGRAMS = {
    "flags": FLAGS,
    "values": VALUES,
    "turns": TURNS,
    "limit": LIMIT,
    "gated": GATED,
    "sweep": SWEEP,
    "cursor": CURSOR,
    "search": SEARCH,
    "versus": VERSUS,
}


class Call:
    """The values each byte may have at each moment of a call that found ``ram``, None any."""

    def __init__(self, ram, known=(), loops=None):
        self.ram, self.made, self.known = ram, {}, known
        self.loops, self.turns = loops or {}, {}

    def at(self, a, n):
        """The values the byte at ``a`` may have once every move of it until ``n`` is made."""
        said = [v for m, v in self.made.get(a, ()) if m <= n]
        return said[-1] if said else {self.ram[a & 0xFFFF]}

    def each(self, fn, *parts):
        """The values ``fn`` has over those of ``parts``."""
        got = [self.value(p) for p in parts]
        return None if None in got else {fn(*xs) for xs in product(*got)}

    def value(self, v):
        """The values of ``v``, as a load says what it stores."""
        if isinstance(v, int):
            return {v}
        size = 1 << v.get("bits", 8)
        if "low" in v:
            return self.each(lambda x: x & 255, v["low"])
        if "high" in v:
            return self.each(lambda x: x >> 8 & 255, v["high"])
        if "word" in v:
            return self.each(lambda x, y: x + 256 * y, *v["word"])
        for how in OPS.keys() & v.keys():
            return self.each(lambda *xs, fn=OPS[how]: reduce(fn, xs) % size, *v[how])
        if "either" in v:
            got = [self.value(x) for x in v["either"]]
            return None if None in got else set().union(*got)
        return self.carried(v["turn"], v["carry"]) if "turn" in v else self.byte(v)

    def carried(self, *key):
        """The values the loop inside carries as ``key`` on any turn, None beyond a byte's."""
        if key in self.turns:
            return self.turns[key]
        one, was, now = self.loops[key[0]][key[1]], None, set()
        while was != now and now is not None:
            was = self.turns[key] = now
            got = [self.value(x) for x in one["from"] + one["next"]]
            now = None if None in got else set().union(*got)
            now = None if now is None or len(now) > 256 else now
        self.turns.pop(key)
        return now

    def byte(self, place):
        """The values the byte at ``place`` may have."""
        if "byte" in place:
            return self.each(lambda x: x + place["add"] & 255, place["byte"])
        if "cell" in place:
            if "seq" in place and self.known and place["cell"] not in self.known:
                return None
            return self.at(place["cell"], place.get("seq", 0))
        if place.get("at") is None or "seq" in place:
            return None
        at = place["at"] if isinstance(place["at"], dict) else {"cell": place["at"]}
        if "element" in place:
            low, plus = place["element"], place["plus"]
            return self.each(lambda x: self.ram[low + (x + plus) % 256 & 0xFFFF], at)
        low, *high = place["from"]
        if isinstance(low, dict) or high != [low + 1]:
            return None
        base = self.ram[low] + 256 * self.ram[low + 1] + place["plus"]
        return self.each(lambda x: self.ram[base + x & 0xFFFF], at)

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
            (how,) = m.keys() - {"seq", "when", "half"}
            if out is None or "half" in m:
                out = None
            elif how == "load":
                new = self.value(m[how]["value"]) if "value" in m[how] else None
                out = None if new is None else out | new
            elif how == "set":
                out = out | {m[how] % size}
            else:
                fn = {"step": add, "flip": xor}.get(how)
                out = out | {fn(x, m[how]) % size for x in was} if fn and was is not None else None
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
        call = Call(now, {a for at, _ in rows for a in at}, got["loops"])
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
    assert changed > 100 and (exact > 0) == (src not in (CURSOR, SEARCH))


def test_a_tempo_is_tested_as_it_was_stepped(prefix, tmp_path):
    """The step is made on every call, what starts the tempo again by the byte it left; a flag
    is tested as the call found it, a level as either way moved it."""
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    step, load = got["cells"][labels["tick"]]["moves"]
    stepped = {"cell": labels["tick"], "seq": step["seq"]}
    ended = [stepped, "in", 128, 255]
    assert (step["step"], step["when"]) == (-1, [[]]) and load["seq"] > step["seq"]
    speed = labels["speed"]
    assert load["load"] == {"source": [speed], "streams": [], "value": {"cell": speed}}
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
        self.memo, self.known, self.truth = {}, {}, {}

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


@pytest.mark.parametrize("seed", range(6))
def test_a_cube_is_of_no_place_it_can_do_without(seed):
    """Each cube of a cover holds only where the condition may, and no longer does with any of
    its places left out; together they hold wherever it must, but for what is left."""
    paths, rng = Bare(), np.random.default_rng(seed)
    try:
        sets = [paths.among(("cell", a), set(rng.choice(256, 90))) for a in range(5) for _ in "ab"]
        ways = [reduce(and_, (sets[i] for i in rng.choice(10, 4))) for _ in range(5)]
        low, high = paths.either(ways[:3]), paths.either(ways)
        cubes, left = paths.cover(low, high, 9)
        made = [[paths._is(p, m) for p, m in c.items()] for c in cubes]  # pylint: disable=W0212
        assert cubes and low <= paths.either(map(paths.both, made)) | left
        for cube in made:
            assert paths.both(cube) <= high
            for i in range(len(cube)):
                assert not paths.both(cube[:i] + cube[i + 1 :]) <= high
            del cube
        del sets, ways, low, high, left, made
    finally:
        paths.close()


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


def every_way(found, v, most):
    """``{value: condition}`` of the values without ways that ``v`` leads to by ``found`` in no
    more than ``most`` steps, each way followed by itself."""
    out, ways = {}, [(v, None)]
    for _ in range(most):
        ways = [(y, c if w is None else w & c) for x, w in ways for y, c in found[x]]
        for x, w in ways:
            if not found[x]:
                out[x] = out[x] | w if x in out else w
    return out


#: ``{value: ways}``: two loops, one in the other, each come to from outside.
AROUND = {"v": "ab", "a": "xc", "b": "ax", "c": "yb", "x": "", "y": ""}


def test_a_value_is_followed_round_every_turn():
    paths = Bare()
    try:
        found = {v: [(w, paths.unknown(v + w)) for w in ways] for v, ways in AROUND.items()}
        loop = object.__new__(playloop._Loop)  # pylint: disable=protected-access
        loop.paths = paths
        assert dict(loop.spread("v", found.get)) == every_way(found, "v", 9)
        del found
    finally:
        paths.close()


@pytest.mark.parametrize("most", (4, 12))
def test_what_is_kept_shorter_says_no_more_than_is_so(monkeypatch, most):
    monkeypatch.setattr(conditions, "NODES", most)
    paths = Bare()
    try:
        near = [paths.among(("cell", a), SETS[k]) for a, k in enumerate(("bits", "apart", "one"))]
        parts = [a & ~b for a, b in itertools.permutations(near, 2)]
        whole, gone, when = paths.either(parts), set(), paths.never
        while parts:
            when = paths.less(when | parts.pop(), gone, "sum")
        bit = paths.unknown((conditions.SHORT, "sum"))
        assert gone and whole <= paths.bdd.exist(bit.support, when)
        assert paths.bdd.forall(bit.support, when) <= whole
        del near, whole, when, bit
    finally:
        paths.close()


def test_what_two_turns_find_is_no_contradiction():
    """What has no name is of the turn it is found on; what has holds on every one."""
    paths = Bare()
    try:
        turn, x = paths.unknown((conditions.TURN, "b", 0, None)), paths.unknown("x")
        paths.turns &= turn
        named = paths.among(("cell", 1), {3})
        before = turn & ~x
        assert paths.beside(named & x, before) == paths.beside(before, named & x) == named & before
        assert paths.beside(x, ~x) == paths.never == paths.beside(before, ~named) & named
        kept = paths.less(before & named, set((before & named).support), "it")
        assert paths.beside(x, kept & ~x) == kept & ~x
        del turn, x, named, before, kept
    finally:
        paths.close()


def test_a_manager_outlives_the_conditions_collected_with_it(monkeypatch):
    """Conditions in a cycle with their unclosed paths go in no order, and none after the
    manager; a manager with none left goes at the next close."""
    said = []
    monkeypatch.setattr(sys, "unraisablehook", lambda what: said.append(str(what.exc_value)))
    paths = Bare()
    held = [paths.unknown("x"), paths]
    held.append(held)
    manager = id(paths.bdd)
    del paths, held
    gc.collect()
    assert manager in map(id, conditions._MANAGERS)
    Bare().close()
    assert not said and manager not in map(id, conditions._MANAGERS)


def test_a_load_says_what_it_stores(prefix, tmp_path):
    labels = T.assemble(VALUES)[1]
    got = moves(prefix, tmp_path, VALUES, gotos=None)[1]

    def said(row):
        return [(m["load"]["value"], len(m["when"])) for m in row["moves"]]

    data, count, base = (labels[x] for x in ("data", "count", "base"))
    at = [{"element": data, "at": base, "plus": k} for k in range(3)]
    kept = got["cells"][labels["kept"]]
    assert said(kept) == [(at[0], 1), (at[1], 2), (at[2], 1)]
    (stored,) = {m["seq"] for m in got["elements"][labels["made"]]["moves"]}
    last = {"cell": labels["made"] + 2, "seq": stored}
    assert said(got["cells"][labels["last"]]) == [(last, 1)]
    ((pointer, _),) = said(got["words"][0xFB])
    ram = T.assemble(VALUES)[0]
    for n in range(4):
        call = Call(ram)
        call.made[count] = [(1, {n})]
        low, high = (ram[labels[x] + n] for x in ("lows", "highs"))
        assert call.value(pointer) == {low + 256 * high + 5}


def test_a_position_a_loop_moves_is_said_by_where_it_starts(prefix, tmp_path):
    got = moves(prefix, tmp_path, TURNS, gotos=None)[1]
    labels = T.assemble(TURNS)[1]
    loads = [m["load"] for m in got["cells"][labels["mode"]]["moves"] if "load" in m]
    turns = [x["value"]["at"] for x in loads if x["value"].get("element") == labels["song"]]
    pos = {"add": [{"cell": labels["pos"]}, 1]}
    assert labels["pos"] in turns and {"turn": 1, "carry": 0, "from": [pos]} in turns
    (carried,) = got["loops"][1]
    at = {"turn": 1, "carry": 0, "from": [pos]}
    assert carried == {"from": [pos], "next": [{"add": [at, 1]}]}


def test_a_state_byte_read_at_an_index_is_read_as_stored(prefix, tmp_path):
    """A load at a byte's index finds what the call stored by address to what it may reach, and
    one that reaches no such byte what the call found."""
    got = moves(prefix, tmp_path, FLAGS, gotos=None)[1]
    labels = T.assemble(FLAGS)[1]
    seen, other = (
        [m["load"]["value"] for m in got["cells"][labels[n]]["moves"]] for n in ("seen", "other")
    )
    assert [(v["element"], "seq" in v) for v in seen] == [(labels["flags"], True)]
    assert [(v["element"], "seq" in v) for v in other] == [(labels["rest"], False)]
