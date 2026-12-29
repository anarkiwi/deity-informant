"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

In the loop :func:`llvmopt.endless` shows, every state byte, or word of two, is a value its head
takes, so what the way back passes for it is what one call makes of it; :func:`steps` reads that
off.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from typing import NamedTuple

import networkx as nx

from . import llvmopt, mlir
from .arithmetic import CASTS, SHIFTS, Forms
from .carries import SUMS, is_truth
from .func import is_write
from .llvmopt import CELL

SID = range(0xD400, 0xD419)
#: The registers' names by offset from a voice's first, then from the chip's.
REGISTERS = dict(enumerate(("freq_lo", "freq_hi", "pw_lo", "pw_hi", "ctrl", "ad", "sr"))) | {
    21: "cutoff_lo",
    22: "cutoff_hi",
    23: "res_filt",
    24: "mode_vol",
}
#: What an array of a role is called where that is not the role.
KINDS = {"cursor": "pos", "accumulator": "acc"}

#: The operations whose result is one of their operands, or one of all but the first.
CHOICES = ("arith.select", "llvm.freeze")
#: The index of a ``getelementptr`` that an operand gives.
DYNAMIC = -(1 << 31)
#: Those that join two halves of a word.
JOINS = ("arith.addi", "arith.ori")
#: Those a bit of whose result is, carries aside, the same bit of an operand.
KEEP = {*CASTS, *CHOICES, *SUMS, "arith.extsi", "arith.ori", "arith.xori", "arith.andi"}


class High(NamedTuple):
    """The high byte of a word."""

    word: str


class Join(NamedTuple):
    """A word of two bytes."""

    high: object
    low: object


@dataclass
class Cell:
    """What calls do to one state byte, or to the word it is a half of.

    ``steps`` are the constants added, on every call or on a condition, ``rates`` the signs of
    other amounts added, ``flips`` and ``sets`` the constants exclusive-ored and stored;
    ``tests``: a comparison decides a step; ``loads``: any other value is stored; ``reads``: a
    read's address takes it, ``base``: the whole word; ``regs``: the SID registers it reaches;
    ``word``: the addresses of the low and the high byte of the word; ``apart``: some moves are
    of its bytes one by one, the high one's in units of 256;
    ``after``: the values a call may leave a byte of constants, by the one it finds;
    ``by`` and ``source``: the addresses of the state bytes and arrays the other amounts, and
    what is loaded, are computed from."""

    steps: set = field(default_factory=set)
    rates: set = field(default_factory=set)
    flips: set = field(default_factory=set)
    sets: set = field(default_factory=set)
    loads: bool = False
    reads: bool = False
    regs: set = field(default_factory=set)
    tests: bool = False
    word: tuple = ()
    base: bool = False
    apart: bool = False
    after: dict = field(default_factory=dict)
    by: set = field(default_factory=set)
    source: set = field(default_factory=set)
    operations: set = field(default_factory=set)
    reloads: set = field(default_factory=set)

    @property
    def bits(self):
        """The width of what moves."""
        return 16 if self.word else 8

    @property
    def finite(self):
        """Whether a byte only ever holds constants once one is stored."""
        return bool(self.sets) and not (self.word or self.loads or self.steps or self.rates)

    @property
    def role(self):
        """What the byte or word is by how it moves: ``cursor`` where a read goes through what
        constants step, or anything steps one way through memory, ``sweep`` where a variable
        amount moves it both ways."""
        ways = {k > 0 for k in self.steps | self.rates}
        if self.base and len(ways) == 1:
            return "cursor"
        if self.rates:
            return "sweep" if len(ways) == 2 else "accumulator"
        if self.steps:
            return "cursor" if self.reads else "counter"
        return "flag" if self.flips else "latch"


def _head(blocks):
    """The first block in a loop, of all if none."""
    graph = nx.DiGraph((b.name, s) for b in blocks for s, *_ in b.ops[-1].edges())
    graph.add_nodes_from(b.name for b in blocks)
    turns = set().union(*(c for c in nx.strongly_connected_components(graph) if len(c) > 1))
    turns |= set(nx.nodes_with_selfloops(graph))
    order = list(nx.dfs_postorder_nodes(graph, blocks[0].name))[::-1]
    return next((b for b in order if b in turns), order[0])


class _Loop(mlir.Values):
    """SSA values carried between calls of the endless play loop."""

    def __init__(self, blocks):
        super().__init__(blocks)
        self.passed = {a: [o.args[i] for o, i, _ in ways] for a, ways in self.arg_src.items()}
        head = _head(blocks)
        taken = {a: vs for a, vs in self.passed.items() if self.arg_block[a].name == head}
        starts = ((a, self.start(v)) for a, vs in taken.items() for v in vs)
        #: ``{value of the loop's head: (address, ...)}`` of the state bytes, a word's low first.
        self.cells = {a: at for a, at in starts if at}
        self.forms = {bits: Forms(self, bits) for bits in (8, 16)}
        self.making, self.through = {}, {}

    def width(self, v):
        """The bits of integer ``v``, 0 where it is none."""
        if isinstance(v, (High, Join)):
            return 16 if isinstance(v, Join) else 8
        bits = self.types[v][1:]
        return int(bits) if bits.isdigit() else 0

    @staticmethod
    def callee(d):
        """The function operation ``d`` calls, or ""."""
        return (d.prop("callee") or "").strip('@"') if d and d.name == "llvm.call" else ""

    def start(self, v):
        """The addresses whose bytes ``v`` starts as, or ()."""
        name = self.callee(self.defs.get(v))
        return tuple(map(int, name[len(CELL) :].split("."))) if name.startswith(CELL) else ()

    def picked(self, x):
        """The values one of which ``x`` is, chosen by an edge or a condition, or ()."""
        v = x.word if isinstance(x, High) else x
        d, ways = self.defs.get(v), () if v in self.cells else self.passed.get(v, ())
        if d is not None and d.name in CHOICES:
            ways = d.args[d.name == "arith.select" :]
        return ways if v is x else [High(w) for w in ways]

    def back(self, v, through):
        """The values ``v`` leads back to, through choices and what ``through`` gives of one;
        those with neither, and the state's."""
        seen, todo, out = set(), [v], []
        while todo:
            if (v := todo.pop()) in seen:
                continue
            seen.add(v)
            more = through(v) if isinstance(v, Join) else self.picked(v) or through(v)
            todo += more
            if not more:
                out.append(v)
        return out

    def ends(self, v, bits=8):
        """The values ``v`` may be modulo 2 ** ``bits``: words through the joins of the bytes
        one is split into (:meth:`whole`), bytes through the halves of words (:meth:`half`)."""
        return self.back(v, self.half if bits == 8 else self.wide)

    def pointed(self, o):
        """``(state, made, terms, constant)`` of the pointer access ``o`` goes through: the
        addresses of the state word it is, or the bytes it is made of, and what is added to it;
        None where it goes through none."""
        if id(o) not in self.through:
            self.through[id(o)] = self._pointed(o)
        return self.through[id(o)]

    def held(self, v):
        """Addresses held by an incoming value."""
        return self.cells.get(v) or self.start(v)

    def _pointed(self, o):
        terms, k = self.address(o.args[0])
        wide = self.forms[16]
        whole = [x for x, n in terms if n == 1 and len(self.held(x)) == 2]
        shifted = [
            (x, d.args[0])
            for x, n in terms
            if n == 1 and (d := self.defining(x, SHIFTS[0])) and self.const_of(d.args[1]) == 8
        ]
        if len(whole) == 1:
            return self.held(whole[0]), (), terms - {(whole[0], 1)}, k & 0xFFFF
        if len(shifted) != 1:
            return None
        high, made = shifted[0]
        rest = terms - {(high, 1)}
        for d in map(self.defs.get, self.makes(o.args[0])):
            if d and d.name in JOINS and self.width(d.res[0]) == 16 and (p := self.parts(d)):
                if wide.of(p[0]) == wide.of(high) and (low := self.address(p[1]))[0] <= rest:
                    return (), (made, p[1]), rest - low[0], k - low[1] & 0xFFFF
        return (), (made,), rest, k & 0xFFFF

    def const_of(self, v):
        """The value of constant ``v``, or None."""
        if isinstance(v, High):
            k = self.const_of(v.word)
            return None if k is None else k >> 8 & 255
        return v if isinstance(v, int) else super().const_of(v)

    def wide(self, v):
        """What word ``v`` is computed as with nothing added, or ()."""
        d = self.defs.get(v)
        if d is not None and d.name in CASTS:
            return d.args if min(map(self.width, (d.args[0], d.res[0]))) >= 16 else ()
        return self.whole(d) if d is not None else ()

    def half(self, x):
        """The one value whose low byte is that of ``x``, or is byte :class:`High` ``x``, by the
        operation computing it, in a list, or ()."""
        high = isinstance(x, High)
        d = self.defs.get(x.word if high else x)
        if d is None or not d.name.startswith("arith.") or len(d.args) not in (1, 2):
            return ()
        v, k = d.args[0], self.const_of(d.args[-1])
        if d.name in CASTS:
            return [v] if not high and self.width(v) >= 8 and self.width(d.res[0]) >= 8 else ()
        if d.name == "arith.andi" and k is not None:
            kept = (k >> 8 if high else k) & 255
            return [High(v) if high else v] if kept == 255 else ()
        if d.name in SHIFTS and k == 8 and self.width(v) == 16:
            up = d.name == SHIFTS[0]
            return () if up != high else [v] if high else [High(v)]
        if d.name in JOINS and (parts := self.parts(d)):
            return [High(parts[0]) if high else parts[1]]
        return ()

    def parts(self, d):
        """``(high, low)`` operands of sum ``d`` where the first has no low byte and the
        second no other, else None."""
        for high, low in (d.args, d.args[::-1]):
            if self.within(high, SHIFTS[0], 0xFF00) and self.within(low, SHIFTS[1], 0xFF):
                return high, low
        return None

    def within(self, v, shift, mask):
        """Whether whatever word ``v`` may be has no bit outside ``mask``, one byte, the one a
        ``shift`` by 8 leaves."""

        def fits(x):
            d, k = self.defs.get(x), self.const_of(x)
            if d is None or k is not None:
                return k is not None and not k & 0xFFFF & ~mask
            if d.name == CASTS[1]:
                return mask == 0xFF and self.width(d.args[0]) <= 8
            k = self.const_of(d.args[-1]) if d.name in (shift, "arith.andi") else None
            return k == 8 if d.name == shift else k is not None and not k & 0xFFFF & ~mask

        return all(map(fits, self.back(v, lambda x: ())))

    def whole(self, d):
        """The words whose halves the sum ``d`` joins again, through the choices that pick both
        alike, constants, and the :class:`Join` of any other bytes."""
        halves = self.parts(d) if d.name in JOINS and self.width(d.res[0]) == 16 else None
        return () if halves is None else self.words(High(halves[0]), halves[1])

    def words(self, *halves):
        """Values reconstructed by matching both incoming edges of a byte pair."""

        def pair(halves):
            return Join(*map(self.plain, halves))

        def made(x):
            j, k = map(self.const_of, x)
            if x.high == High(x.low):
                return x.low
            return x if None in (j, k) else (j & 255) << 8 | k & 255

        def alike(x):
            return [] if made(x) is not x else list(map(pair, self.alike(*x)))

        return list(dict.fromkeys(map(made, self.back(pair(halves), alike))))

    def plain(self, x):
        """Byte ``x`` as :meth:`half` finds it, up to a choice."""
        while not self.picked(x) and (more := self.half(x)):
            x = more[0]
        return x

    def alike(self, *pair):
        """The pairs of values the values ``pair`` are, chosen together: by one block's edges
        or one condition."""
        a, b = (x.word if isinstance(x, High) else x for x in pair)
        ways = list(map(self.picked, pair))
        if not all(ways):
            return []
        if a in self.passed and self.arg_block[a] is self.arg_block.get(b):
            return list(zip(*ways))
        c, d = (self.defining(v, "arith.select") for v in (a, b))
        return list(zip(*ways)) if c and d and c.args[0] == d.args[0] else []

    def makes(self, v):
        """``{value: bits}``: the bits of it that bits of ``v`` are, carries aside, or are
        computed from, with no read or comparison between."""
        if v in self.making:
            return self.making[v]
        self.making[v] = self.demands((v,))
        return self.making[v]

    def demands(self, roots):
        """Union of operand bits needed by any root. Each transfer distributes over bitwise OR."""
        seen = {}
        todo = [(v, -1) for v in roots]
        while todo:
            v, bits = todo.pop()
            bits &= (1 << (self.width(v) or 64)) - 1
            if not bits & ~seen.get(v, 0):
                continue
            seen[v] = bits = bits | seen.get(v, 0)
            d = self.defs.get(v)
            if v in self.passed and v not in self.cells:
                todo += [(x, bits) for x in self.passed[v]]
            elif d is not None and d.name not in ("llvm.load", "llvm.call", "arith.cmpi"):
                todo += [(x, self.asked(d, x, bits)) for x in d.args[d.name == "arith.select" :]]
        return seen

    def origins(self, v, own):
        """The addresses of the state and of the arrays, by what an index adds to, that ``v`` is
        computed from, but for ``own``; none for a read through a pointer."""
        mine = {x.word if isinstance(x, High) else x for j in own for x in _halves(j)}
        out = set()
        for x in {x.word if isinstance(x, High) else x for x in _halves(v)}:
            for a in self.makes(x).keys() - mine if isinstance(x, str) else ():
                if at := self.cells.get(a) or self.start(a):
                    out.add(at[0])
                elif (d := self.defs.get(a)) and (
                    d.name == "llvm.load" or self.callee(d).startswith("__ld.M")
                ):
                    if not self.pointed(d):
                        out.add(self.address(d.args[0])[1])
        return out - {0}

    def sounds(self):
        """``(register, makes)`` of each write to a SID register."""
        for o in self.walk():
            if self.callee(o).startswith("io_write") and (reg := self.base(o.args[0])) in SID:
                yield reg, self.makes(o.args[1])

    def address(self, v):
        """The sum pointer or address ``v`` is into the program's memory, modulo 65536."""
        if (d := self.defining(v, "llvm.getelementptr")) is None:
            if self.defining(v, "llvm.mlir.addressof"):
                return frozenset(), 0
            terms, k = self.forms[16].of(v)
            wide = ((self.defining(x, CASTS[1]), x, n) for x, n in terms)
            return frozenset((d.args[0] if d else x, n) for d, x, n in wide), k
        parts = [self.address(a) for a in d.args]
        fixed = [k for k in d.ints("rawConstantIndices") if k != DYNAMIC]
        k = sum(fixed) + sum(k for _, k in parts)
        return self.forms[16].total([t for terms, _ in parts for t in terms], k)

    def asked(self, d, x, bits):
        """The bits of operand ``x`` of ``d`` its result's ``bits`` are."""
        k = self.const_of(d.args[1]) if d.name in (*SHIFTS, "arith.andi") else None
        if d.name == "arith.andi" and k is not None:
            bits &= k
        elif d.name in SHIFTS and k is not None:
            bits = bits >> k if d.name == "arith.shli" else bits << k
        elif d.name not in KEEP:
            return -1
        return bits

    def base(self, address):
        """The constant ``address`` is or adds, last, to an index, or None."""
        d = self.defining(address, "arith.addi")
        k = self.const_of(d.args[1] if d else address)
        return None if k is None else k & 0xFFFF

    def amounts(self, v, forms):
        """Constants and signs of variable amounts affecting a recurrence."""
        if is_truth(self, v):
            return {0, 1}, set()
        ks, signs = set(), set()
        for x in self.ends(v, forms.bits):
            terms, k = forms.of(x)
            if not terms:
                ks.add(k)
            for y, n in terms:
                signs.add(1 if signed(n, forms) > 0 else -1)
                if self.defining(y, "arith.extsi"):
                    signs.update((1, -1))
        return ks, signs

    def update(self, cell, own, v):
        """Classify an incoming value relative to the previous iteration."""
        if not isinstance(v, Join):
            self.moved(cell, v, self.forms[cell.bits], own, 1)
            return
        cell.apart = True
        had = [x if isinstance(x, Join) else Join(High(x), x) for x in own]
        for scale, k in ((256, 0), (1, 1)):
            for x in self.ends(v[k]):
                self.moved(cell, x, self.forms[8], {j[k] for j in had}, scale)

    def loaded(self, cell, v, own):
        """Collect sources and whole-value operations without duplicating control flow."""
        cell.loads = True
        cell.source.update(self.origins(v, own))
        if isinstance(v, int):
            cell.reloads.add("constant")
            return
        if isinstance(v, Join) or cell.apart:
            cell.reloads.add("unknown")
            return
        op = self.defs.get(v)
        if op and (op.name == "llvm.load" or self.callee(op).startswith("__ld.M")):
            cell.reloads.add(
                "stream" if self.pointed(op) else "table" if self.address(op.args[0])[0] else "copy"
            )
        elif v in self.cells and v not in own:
            cell.reloads.add("copy")
        elif update := self.operation(v, own, cell.bits):
            cell.operations.add(update)
        else:
            cell.reloads.add("unknown")

    def operation(self, v, own, bits):
        """Unary recurrences with a constant operand, including masked strides."""
        if self.width(v) != bits:
            return None
        d = self.defs.get(v)
        if not d or len(d.args) != 2:
            return None
        x, y = d.args
        if d.name == "arith.subi" and self.const_of(x) == 0 and y in own:
            return "negate", 0
        k = self.const_of(y)
        if k is None:
            return None
        size = 1 << bits
        if d.name == "arith.andi" and x not in own:
            radix = k % size + 1
            terms, offset = self.forms[bits].of(x)
            if (
                radix > 1
                and not radix & (radix - 1)
                and len(terms) == 1
                and any((a, 1) in terms for a in own)
            ):
                delta = (offset + radix // 2) % radix - radix // 2
                if delta:
                    return "step", delta, radix
        if x not in own and (not (ends := self.ends(x, bits)) or not set(ends).issubset(own)):
            return None
        if d.name in SHIFTS:
            return "shift", k if d.name == SHIFTS[0] else -k
        if d.name == "arith.andi":
            return "clear", ~k % size
        if d.name == "arith.ori":
            return "set_bits", k % size
        return None

    def moved(self, cell, v, forms, own, scale):
        """Classify changes to a byte or a digit of a word."""
        if v in own:
            return
        d, (terms, k) = self.defs.get(v), forms.of(v)
        if not terms and scale == 1 and forms.bits == cell.bits:
            cell.sets.add(k)
            return

        def mine(x):
            return not own.isdisjoint(self.ends(x, forms.bits))

        if d and d.name == "arith.xori" and mine(d.args[0]):
            if (flip := self.const_of(d.args[1])) is not None:
                cell.flips.add((flip & forms.ones) * scale)
                for x in self.ends(d.args[0], forms.bits):
                    if x not in own and (self.const_of(x) is None or forms.bits != cell.bits):
                        self.loaded(cell, x, own)
                return
        kept = [t for t in terms if t[1] == 1 and mine(t[0])]
        if len(kept) != 1 or len(terms) == 1 and not k:
            self.loaded(cell, v, own)
            return
        ways, moved = {k}, set()
        for x, n in terms - set(kept):
            if forms.bits == 8 and self.width(x) == 16 and self.within(x, SHIFTS[0], 0xFF00):
                continue
            ks, signs = self.amounts(x, forms)
            ways = {w + n * j for w in ways for j in ks}
            if signs:
                moved.update(s if signed(n, forms) > 0 else -s for s in signs)
                cell.by.update(self.origins(x, own))
            cell.tests |= is_truth(self, x)
        for x in self.ends(kept[0][0], forms.bits):
            if x in own:
                continue
            j = self.const_of(x)
            if moved or j is None or forms.bits < cell.bits:
                self.loaded(cell, x, own)
            if j is not None and forms.bits == cell.bits:
                cell.sets.update((j + w) & forms.ones for w in ways)
        cell.rates.update(moved)
        cell.steps |= {signed(w, forms) * scale for w in ways} - {0}


def _halves(v):
    """The values ``v`` holds: a :class:`Join`'s two, else itself."""
    return v if isinstance(v, Join) else (v,)


def signed(k, forms):
    """``k`` modulo 2 ** ``forms.bits``, nearest zero."""
    half = forms.ones + 1 >> 1
    return (k + half & forms.ones) - half


def steps(loop):
    """``{address: Cell}`` of the state bytes of the :class:`_Loop` ``loop``, each half of a
    word with the word's moves and the registers it reaches itself."""
    if not loop.cells:
        return {}
    out = {a: Cell(word=at if len(at) > 1 else ()) for a, at in loop.cells.items()}
    regs = {}
    for head, cell in out.items():
        for o, i, _ in loop.arg_src[head]:
            if not loop.start(o.args[i]):
                for end in loop.ends(o.args[i], loop.width(head)):
                    loop.update(cell, {head}, end)
    for o in loop.walk():
        callee = loop.callee(o)
        if o.name == "llvm.load" or callee.startswith("__ld."):
            made = loop.makes(o.args[0])
            for c in made.keys() & loop.cells.keys():
                out[c].reads = True
                out[c].base |= loop.width(c) == 16 and made[c] & 0xFFFF == 0xFFFF
    for reg, made in loop.sounds():
        for c in made.keys() & loop.cells.keys():
            for k, a in enumerate(loop.cells[c]):
                if made[c] >> 8 * k & 255:
                    regs.setdefault(a, set()).add(reg)
    return {a: replace(out[c], regs=regs.get(a, set())) for c, at in loop.cells.items() for a in at}


def elements(loop):
    """``{(address, ...): Cell}`` of the arrays stored to at an index, by the address the index
    adds to: what a value stored is to the one its element held when read. Two arrays whose
    elements at one index are read as a word are one of words, the low bytes' first."""
    place, reads, stores, pairs, out = {}, {}, {}, {}, {}
    for o in loop.walk():
        callee = loop.callee(o)
        if callee.startswith("__ld.M") or o.name == "llvm.load":
            place[o.res[0]] = at = loop.address(o.args[0])
            reads.setdefault(at, []).append(o.res[0])
        elif callee.startswith("__st.M") or o.name == "llvm.store":
            stores[(id(loop.where[id(o)][0]), *loop.address(o.args[1]))] = o.args[0]
    for o in loop.walk():
        for w in loop.whole(o) if o.res and place else ():
            high, low = (place.get(x) for x in w) if isinstance(w, Join) else (None, None)
            if high and low and high[0] == low[0] != frozenset():
                pairs[low[1]] = high[1]
    lows = {h: l for l, h in pairs.items()}
    for (block, terms, k), v in stores.items():
        low = lows.get(k, k)
        high = pairs.get(low)
        paired = high is not None and {(block, terms, x) for x in (low, high)} <= stores.keys()
        if not terms or paired and k == high:
            continue
        word = () if high is None else (low, high)
        cell = out.setdefault(word or (k,), Cell(word=word))
        had = reads.get((terms, k), [])
        if paired:
            had = [Join(h, l) for h in reads.get((terms, high), ()) for l in had]
            for w in loop.words(stores[block, terms, high], v):
                for end in [w] if isinstance(w, Join) else loop.ends(w, 16):
                    loop.update(cell, set(had), end)
        else:
            cell.apart = bool(word)
            for end in loop.ends(v):
                loop.moved(cell, end, loop.forms[8], set(had), 256 if k == high else 1)
    _element_uses(loop, place, out)
    return out


def _element_uses(loop, place, arrays):
    """Mark array values that feed read addresses or SID register data, including word halves."""
    if not arrays:
        return
    fields = {}
    for at, cell in arrays.items():
        for k in at:
            fields.setdefault(k, []).append(cell)
    loads = {v: fields[k] for v, (terms, k) in place.items() if terms and k in fields}
    if not loads:
        return
    addresses = loop.demands(loop.defs[v].args[0] for v in place)
    for x in addresses.keys() & loads.keys():
        for cell in loads[x]:
            cell.reads = True
    for reg, made in loop.sounds():
        for x in made.keys() & loads.keys():
            for cell in loads[x]:
                cell.regs.add(reg)


def analyse(text, entry, reach, prefix, *, stores=None, fixed=None):
    """:func:`steps` of the loop calling ``entry`` of LLVM IR ``text``
    (:func:`llvmopt.endless`); empty where it does not flatten to one."""
    text = llvmopt.endless(text, entry, reach, prefix, stores, fixed=fixed)
    if text is None:
        return {}, {}
    loop = _Loop(llvmopt.loops(text, prefix)[llvmopt.MAIN])
    cells, arrays = steps(loop), elements(loop)
    follow(cells, text, prefix)
    return cells, arrays


def follow(cells, text, prefix):
    """Find what may follow each value of the bytes of ``cells`` only constants are stored in
    or flip: the constants a call entered with it leaves, whatever the other bytes are; none of
    a byte a call may leave anything else in."""
    finite = {a: c for a, c in cells.items() if c.finite}
    todo = {(a, k & 255) for a, c in finite.items() for k in c.sets}
    while todo:
        ways = sorted(todo)
        for (a, k), known in zip(ways, _left(ways, text, prefix)):
            finite[a].after[k] = known
        unknown = {a for a, c in finite.items() if None in set().union(*c.after.values())}
        for a in unknown:
            finite.pop(a).after = {}
        todo = {
            (a, x) for a, _ in ways if a in finite for x in set().union(*finite[a].after.values())
        }
        todo = {(a, k) for a, k in todo if k not in finite[a].after}


def _left(ways, text, prefix):
    """What a call of the loop ``text`` may leave in the byte at ``a`` it finds ``k`` in, for
    each ``(a, k)`` of ``ways``: constants, and None for anything else."""
    copies, rest = llvmopt.entered(text, ways, prefix)
    out = [llvmopt.left(copy) for copy in copies]
    if joined := [n for n, known in enumerate(out) if known is None]:
        blocks = llvmopt.loops(rest + "".join(copies[n] for n in joined), prefix)
        for n in joined:
            loop = _Loop(blocks[f"{llvmopt.MAIN}.{n}"])
            calls = (o for o in loop.walk() if loop.callee(o) == "next")
            ends = (loop.const_of(e) for o in calls for e in loop.ends(o.args[0]))
            out[n] = {None if x is None else x & 255 for x in ends}
    return out


def register(address):
    """The SID register shared by the corresponding offsets of each voice."""
    offset = address - SID[0]
    return REGISTERS[offset if offset >= 21 else offset % 7]


def kind(cell):
    """What an array is called after its first byte ``cell``: a value moved on its way to a
    SID register after the register, else its role; ``array`` where nothing is known of it."""
    if cell is None:
        return "array"
    regs = {register(r) for r in cell.regs}
    if cell.role in ("sweep", "accumulator") and len(regs) == 1:
        return regs.pop()
    return KINDS.get(cell.role, cell.role)


def _inputs(f, v, row):
    """Immediate sources of stores, looking through block arguments."""
    todo, seen = [v], set()
    while todo:
        x = todo.pop()
        if x in seen:
            continue
        seen.add(x)
        d = f.defs.get(x)
        if x in f.arg_src:
            todo.extend(o.args[i] for o, i, _ in f.arg_src[x])
        elif d is None:
            row["inputs"].add("parameter")
        elif d.name == "arith.constant":
            row["inputs"].add("literal")
            row["sets"].add(f.const_of(x) & 255)
        elif d.name == "memref.load":
            if d.args[-2] == f.symbols:
                row["inputs"].add("symbol")
            elif (at := f.const_of(f.address(d))) is None:
                row["inputs"].add("indexed")
            else:
                row["inputs"].add("copy")
                row["source"].add(at & 65535)
        elif d.name == "func.call":
            row["inputs"].add("io" if d.prop("callee") == "@io_read" else "result")
        elif d.name.startswith("arith."):
            row["inputs"].add("computed")


def _uses(f, x, feeds, regs):
    """Record direct sinks and return the values carrying x further."""
    todo = []
    for o in dict.fromkeys(f.users.get(x, ())):
        if id(o) in f.dropped:
            continue
        if o.name.startswith("arith."):
            if o.name == "arith.select" and o.args[0] == x:
                feeds.add("predicate")
            else:
                todo.extend(o.res)
        elif o.name.startswith("cf."):
            if o.name != "cf.br" and o.args[0] == x:
                feeds.add("predicate")
            todo.extend(f.forwarded_args(o, x))
        elif o.name in ("memref.load", "memref.store"):
            if o.args[-1] == x:
                feeds.add("selector")
            if o.name == "memref.store" and o.args[0] == x:
                feeds.add("store_data")
        elif o.name == "func.return":
            feeds.add("result")
        elif o.name == "func.call":
            if o.prop("callee") not in ("@io_write", "@io_read"):
                feeds.add("argument")
            elif o.args[0] == x:
                feeds.add("io_selector")
            else:
                feeds.add("io_data")
                at = f.const_of(o.args[0])
                if at is not None and at & 65535 in SID:
                    regs.add(at & 65535)
    return todo


def _feeds(f, v, row):
    """Solve sink reachability on the unexplored SSA subgraph, including cycles."""
    parents, todo = defaultdict(set), [v]
    while todo:
        x = todo.pop()
        if x in f.sinks:
            continue
        f.sinks[x] = (set(), set())
        for child in _uses(f, x, *f.sinks[x]):
            parents[child].add(x)
            todo.append(child)
    pending = dict.fromkeys(parents)
    while pending:
        x, _ = pending.popitem()
        feeds, regs = f.sinks[x]
        for parent in parents[x]:
            roles, addresses = f.sinks[parent]
            if not (feeds <= roles and regs <= addresses):
                roles.update(feeds)
                addresses.update(regs)
                if parent in parents:
                    pending[parent] = None
    row["feeds"].update(f.sinks[v][0])
    row["regs"].update(f.sinks[v][1])


def scalar_roles(mod):
    """SSA evidence for promoted scalars without a loop-carried state move."""
    missing = set(mod.state.scalars).difference(mod.calls_do, mod.frame)
    return _roles(mod.funcs, {("s", a): int(a) for a in missing})


def field_roles(mod):
    """Group promoted accesses to one field under the address of its first element."""
    known = set(mod.calls_do).union(*mod.elements_do)
    fields = {
        ("v", s, d): a
        for s, (bases, offsets) in enumerate(mod.state.structs)
        for d in offsets
        if (a := (int(bases[0]) + int(d)) & 65535) not in known
    }
    return _roles(mod.funcs, fields)


def _roles(funcs, missing):
    """Collect sources and sinks per promoted location across functions and copies."""
    if not missing:
        return {}
    rows = defaultdict(lambda: defaultdict(set))
    for f in funcs:
        for key, place in f.promoted.items():
            if (a := missing.get(place[:3])) is None or key in f.dropped:
                continue
            block, i = f.where[key]
            o, row = block.ops[i], rows[a]
            _flow(f, o, row)
    return _summarize(rows)


def _flow(f, op, row):
    if op.name == "memref.store":
        _inputs(f, op.args[0], row)
    elif op.name == "func.call" and op.prop("callee") == "@io_write":
        _inputs(f, op.args[1], row)
    else:
        _feeds(f, op.res[0], row)


def operation_role(f, op):
    """The role of one operation from its own SSA sources or sinks."""
    row = defaultdict(set)
    _flow(f, op, row)
    return _role(row)


def _role(row):
    feeds = row["feeds"]
    roles = feeds or row["inputs"]
    return "_".join(sorted(roles)) + ("_store" if roles and not feeds else "")


def access_roles(mod, *, dispatched=False):
    """Value sources and uses for certified writable bytes outside promoted state.

    Compute dataflow once per operation. Only its data slot contributes, so
    an indirect load does not attribute the loaded value to the pointer.
    """
    if mod.proof is None:
        return {}
    rows = defaultdict(lambda: defaultdict(set))
    wanted = {
        a
        for (_, write), at in mod.proof.accesses.items()
        if write or dispatched
        for a in at
        if not mod.mem.vol[a]
    }
    wanted.difference_update(mod.state.at, mod.calls_do, *mod.elements_do)
    for pc, write in mod.proof.accesses:
        if not write and mod.access.modes(pc) <= {"indx", "indy"}:
            for i in (0, 1):
                for a in (mod.proof.slots or {}).get((pc, False, i), ()):
                    if a in wanted:
                        rows[int(a)]["feeds"].add("pointer")
    for f in mod.funcs:
        for op, _, _ in f.accesses():
            if id(op) in f.dropped:
                continue
            targets = set()
            for pc in mod.copies_of(f.name, op.pc):
                targets.update(mod.own_accesses(pc, is_write(op)))
            targets &= wanted
            if targets:
                row = defaultdict(set)
                _flow(f, op, row)
                for addr in targets:
                    for key, values in row.items():
                        rows[int(addr)][key].update(values)
    return _summarize(rows)


def _summarize(rows):
    out = {}
    for a, row in sorted(rows.items()):
        if role := _role(row):
            out[a] = {k: sorted(v) for k, v in row.items() if v}
            out[a]["role"] = role
    return out


def info(cells, arrays, *, extra=None, fields=None):
    """``info["state_moves"]``: how many state bytes and words have each role, and by address
    the role of each byte, or by its low byte's of each word, and what :class:`Cell` holds;
    the same of an element of each of ``arrays`` (:func:`elements`). Include SSA-only roles of
    additional scalars
    (``extra``) and ``fields`` without loop-carried updates."""

    def row(c, regs):
        held = {k: v for k, v in vars(c).items() if v and k != "word"} | {"regs": regs}
        if c.after:
            held["after"] = {k: sorted(v) for k, v in sorted(c.after.items())}
        if c.word:
            held["high"] = c.word[1]
        held = {k: sorted(v) if isinstance(v, set) else v for k, v in held.items() if v}
        return {"role": c.role} | held

    out = {"cells": dict(extra or {}), "words": {}}
    for a, c in sorted(cells.items()):
        if not c.word:
            out["cells"][a] = row(c, c.regs)
        elif a == c.word[0]:
            out["words"][a] = row(c, c.regs | cells[c.word[1]].regs)
    roles = Counter(r["role"] for rows in out.values() for r in rows.values())
    out["elements"] = (fields or {}) | {at[0]: row(c, c.regs) for at, c in sorted(arrays.items())}
    return {"roles": dict(sorted(roles.items())), **out}
