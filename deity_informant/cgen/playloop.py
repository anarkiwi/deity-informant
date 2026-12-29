"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

In the loop :func:`llvmopt.endless` shows, every state byte, or word of two, is a value its head
takes, so what the way back passes for it is what one call makes of it; :func:`steps` reads that
off.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import NamedTuple

import networkx as nx
import numpy as np

from . import conditions, llvmopt, mlir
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
#: What :meth:`_Loop.value` calls each operation, and the parts it is written in.
COMPUTES = {
    f"arith.{how}": name
    for how, name in (
        ("addi", "add"),
        ("subi", "sub"),
        ("andi", "and"),
        ("ori", "or"),
        ("xori", "xor"),
        ("shli", "shift"),
        ("shrui", "shift"),
    )
}
ROOM = 64
#: When what a call leaves is, in :attr:`_Loop.order`.
END = "end"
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


class Stream(NamedTuple):
    """A read through a pointer: the addresses of the pointer's two bytes, () unknown, the state
    and arrays they are ``filled`` from, the address of the byte added as a position and the
    constant added, ``index`` whether there is any such byte, and the address of the read."""

    pointer: tuple
    filled: tuple
    at: int | None
    plus: int
    index: bool
    pc: int | None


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
    what is loaded, are computed from; ``moves``: the condition (:mod:`conditions`) of each
    move, ``(kind, value)``, a load's value the :class:`Stream` reads and the ``source`` of it."""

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
    moves: dict = field(default_factory=dict)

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


class _Forms(Forms):
    """The sums of a :class:`_Loop`, of the values its state takes on the way."""

    def of(self, v):
        """:meth:`total` of value ``v``."""
        if self.f.stops(v):
            return frozenset({(v, 1)}), 0
        return self.read(v) if v == self.f.root else super().of(v)


class _Loop(mlir.Values):
    """The loop of the blocks :func:`llvmopt.endless` gives; with ``states``, by what a call
    makes of its state in turn (:meth:`_states`), not by what it found."""

    def __init__(self, blocks, pointers=None, states=False, reach=None):
        super().__init__(blocks)
        self.pointers, self.spans = pointers or {}, reach or {}
        self.passed = {a: [o.args[i] for o, i, _ in ways] for a, ways in self.arg_src.items()}
        head = conditions.flow(blocks)[1]
        taken = {a: vs for a, vs in self.passed.items() if self.arg_block[a].name == head}
        starts = ((a, self.start(v)) for a, vs in taken.items() for v in vs)
        #: ``{value of the loop's head: (address, ...)}`` of the state bytes, a word's low first.
        self.cells = {a: at for a, at in starts if at}
        #: The value whose making is read; ``{state byte or word: {value: when it is}}``, and
        #: ``{value: ((address, ...), when it is)}``.
        self.part, self.root, self.made, self.states = None, None, {a: {} for a in self.cells}, {}
        self.forms = {bits: _Forms(self, bits) for bits in (8, 16)}
        #: The index of the element whose moves are read.
        self.stores, self.through, self.index = {}, {}, None
        #: ``{(value, the one whose making is read): :meth:`makes`}``.
        self.making = {}
        #: ``[(store, the addresses it may write)]``.
        self.writes = []
        for o in self.walk():
            if o.name == "llvm.store" or self.callee(o).startswith("__st.M"):
                self.stores.setdefault(self.address(o.args[1])[1], []).append(o)
                self.writes.append((o, self.span(o, *o.args[::-1])))
        #: ``{name of the first block of a loop inside: when a turn of it starts}``.
        self.order, self.now, self.turn, self.moments = {}, None, {}, []
        #: ``{when a turn of a loop inside starts: {value it carries to the next: its number}}``.
        self.carried = {}
        if states:
            self._states(blocks)

    def stops(self, v):
        """Whether ``v`` is a value the state takes, but for the one whose making is read."""
        return v in self.states and v != self.root

    def _states(self, blocks):
        """Learn the values each byte and word of the state takes in a call: those it is made
        of, by choices, steps and flips, that no way from where one is made passes over for one
        before it. ``order``: ``{value or id of a store: when it is}``."""
        graph, first = conditions.flow(blocks)
        order = list(nx.dfs_postorder_nodes(graph, first))[::-1]
        rank = {name: i for i, name in enumerate(order)}
        graph.remove_edges_from([(b, first) for b in order if first in graph.succ[b]])
        after = conditions.after(graph, rank)
        end = len(rank), 0

        def at(v):
            if v in self.arg_block:
                return rank.get(self.arg_block[v].name, -1), -1
            block, i = self.where[id(self.defs[v])]
            return rank.get(block.name, -1), i

        def leads(p, q):
            """Whether a call that has come to ``p`` may come to ``q`` after."""
            return p[0] == q[0] and p[1] < q[1] or bool(after.get(order[p[0]], 0) >> q[0] & 1)

        places = {}
        for head, cell in self.cells.items():
            made = self._made(head, rank, at)
            kept = {
                v: at(v)
                for v in made
                if at(v)[0] >= 0 and not after.get(order[at(v)[0]], 0) >> at(v)[0] & 1
            }
            uses = [(x, use) for ways in made.values() for x, use in ways]
            ends = [(o, i) for o, i, _ in self.arg_src[head] if not self.start(o.args[i])]
            uses += [
                (o.args[i], (rank[self.where[id(o)][0].name], len(self.types))) for o, i in ends
            ]
            while over := _passed(made, kept, head, uses, leads):
                for v in over:
                    del kept[v]
            for v, p in kept.items():
                self.made[head][v] = places[v] = p
                self.states.setdefault(v, (cell, p))
        for ops in self.stores.values():
            places |= {
                id(o): (rank.get(self.where[id(o)][0].name, -1), self.where[id(o)][1]) for o in ops
            }
        heads = {s: (rank[s], -1) for b, s in graph.edges if rank.get(b, -1) >= rank[s]}
        turns = {*places.values(), *heads.values(), end}
        turns = {p: n for n, p in enumerate(sorted(turns), 1)}
        self.turn = {name: turns[p] for name, p in heads.items()}
        self.moments = sorted(turns)
        self.order = {v: turns[p] for v, p in places.items()} | {END: turns[end]}
        self.states = {v: (cell, turns[p]) for v, (cell, p) in self.states.items()}
        self.forms = {bits: _Forms(self, bits) for bits in (8, 16)}
        self.through, self.making = {}, {}

    def _made(self, head, rank, at):
        """``{value: [(value, where it is used)]}`` of what the state of ``head`` is made of."""
        out, todo = {}, [o.args[i] for o, i, _ in self.arg_src[head]]
        while todo:
            v = todo.pop()
            if v in out or v in self.cells or self.start(v) or self.const_of(v) is not None:
                continue
            if self.width(v) != self.width(head):
                continue
            if v in self.arg_src:
                ways = [
                    (o.args[i], (rank.get(self.where[id(o)][0].name, -1), len(self.types)))
                    for o, i, _ in self.arg_src[v]
                ]
            elif v in self.defs:
                d = self.defs[v]
                args = d.args[d.name == "arith.select" :] if d.name in CHOICES else ()
                if d.name in (*SUMS, "arith.xori"):
                    args = d.args if d.name != "arith.subi" else d.args[:1]
                    args = [x for x in args if self.const_of(x) is None]
                    args = [x for x in args if x in out or head in self.ends(x, self.width(head))]
                    args = args if len(args) == 1 else ()
                ways = [(x, at(v)) for x in args]
            else:
                continue
            out[v] = ways
            todo += [x for x, _ in ways]
        return out

    @cached_property
    def paths(self):
        """The conditions of its ways."""
        return conditions.Paths(self, _place)

    def move(self, cell, how, value, when):
        """Record a move ``how`` of ``cell`` under condition ``when``."""
        when = self.paths.own(when, self.index) if self.index else when
        if self.now and when != self.paths.never:
            self.paths.add(cell.moves, (self.now, how, value, self.part), when)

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
        if self.stops(v):
            return ()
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

    def traced(self, v, bits=8):
        """:meth:`ends` with the condition each is the value under."""
        through = self.half if bits == 8 else self.wide

        def ways(x):
            if self.picked(x):
                word = _word(x)
                more = self.paths.ways(word)
                return more if word is x else [(High(y), c) for y, c in more]
            more = through(x)
            if len(more) == 1:
                return [(more[0], self.paths.always)]
            return more and (self.joined(x) or [(y, self.paths.unknown((x, y))) for y in more])

        return self.spread(v, ways)

    def spread(self, v, ways):
        """``[(value, condition)]`` of the values ``v`` leads to that ``ways``, ``[(value,
        condition)]`` of one, gives none of."""
        order, found, stack = [], {}, [(v, False)]
        while stack:
            x, done = stack.pop()
            if done:
                order.append(x)
            elif x not in found:
                found[x] = ways(x)
                stack.append((x, True))
                stack += [(y, False) for y, _ in found[x]]
        met, order = {v: self.paths.always}, order[::-1]
        for group in _turning(order, found):
            self._settled(group, found, met)
            for x in group:
                for y, c in found[x]:
                    if y not in group:
                        self.paths.add(met, y, self.paths.then(met.get(x, self.paths.never), c))
                        met[y] = self.paths.short(met[y], y)
        order.reverse()
        return [(x, met.get(x, self.paths.never)) for x in order if not found[x]]

    def _settled(self, group, found, met):
        """Add to the conditions ``met`` of the values ``group``, which lead to one another by
        ``found``, those of every turn."""
        inner = [(x, y, c) for x in group for y, c in found[x] if y in group]
        was, gone = None, {y: set() for y in group}
        while inner and was != (was := {x: met.get(x) for x in group}):
            for x, y, c in inner:
                self.paths.add(met, y, self.paths.then(met.get(x, self.paths.never), c))
                met[y] = self.paths.less(met[y], gone[y], y)

    def joined(self, v):
        """:meth:`whole` of the word ``v`` joins, each word with the condition it is under."""
        halves = self.parts(self.defs[v])
        return self.words(High(halves[0]), halves[1], traced=True) if halves else []

    def pointed(self, o):
        """``(state, made, terms, constant)`` of the pointer access ``o`` goes through: the
        addresses of the state word it is, or the bytes it is made of, and what is added to it;
        None where it goes through none."""
        if id(o) not in self.through:
            self.through[id(o)] = self._pointed(o)
        return self.through[id(o)]

    def held(self, v):
        """The addresses of the state bytes ``v`` is, each with when it is made, or ()."""
        if v in self.states:
            at, n = self.states[v]
            return tuple((a, n) for a in at)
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

    def reads(self, o):
        """``[(Stream, index, condition)]`` of what read ``o`` through a pointer is of, by what is
        added to the pointer, the ``index`` that of an array's element."""
        filled, made, rest, k = self.pointed(o)
        filled = filled or tuple(sorted(set().union(*(self.origins(x, set()) for x in made))))
        pc, pair = self.pointers.get(llvmopt.number(o), (None, ()))
        if not rest:
            return [(Stream(pair, filled, None, k, False, pc), None, self.paths.always)]
        unknown = Stream(pair, filled, None, k, True, pc)
        out = []
        for index, base, plus, when in self.indexed(rest):
            found, own, base = unknown, None, k + base & 0xFFFF
            if not index and plus == 0:
                found = Stream(pair, filled, None, base, False, pc)
            elif index and index[0] != conditions.AFTER and 0 in (base, plus):
                found = Stream(pair, filled, index[1], base + plus, True, pc)
                own = index[2] if index[0] == "element" else None
            out.append((found, own, when))
        return out

    def indexed(self, terms):
        """``[(place, base, plus, condition)]`` of index ``terms``: ``base`` and the byte of
        ``place`` with ``plus`` added to it, modulo 256; no place and 0 where it is ``base`` alone,
        and no place and None where it is neither."""
        if len(terms) != 1 or (n := next(iter(terms)))[1] != 1:
            return [((), 0, None, self.paths.always)]
        out = []
        for (place, values), when in self.paths.of(n[0]).items():
            values = np.frombuffer(values, np.uint16)
            what = place and place[1 if place[0] == conditions.AFTER else 0]
            first = int(values[0])
            place_is = (what[0] if isinstance(what, tuple) else what) in ("cell", "element")
            if place is None:
                out.append(((), first, 0, when))
            elif place_is and np.array_equal(values, np.arange(256) + first & 255):
                out.append((place, 0, first, when))
            elif place_is and np.array_equal(values, np.arange(256) + first):
                out.append((place, first, 0, when))
            else:
                out.append(((), 0, None, when))
        return out

    def span(self, o, at, v):
        """The addresses access ``o`` of value ``v`` at ``at`` may come to: ``(first, last)``."""
        terms, k = self.address(at)
        if not terms:
            return k, k + self.width(v) // 8 - 1
        return self.spans.get(llvmopt.number(o), (0, 0xFFFF))

    def written(self, o):
        """Whether a previous store in this call may reach what the load reads."""
        low, high = self.span(o, o.args[0], o.res[0])
        return any(a <= high and low <= b and self.paths.before(s, o) for s, (a, b) in self.writes)

    def places(self, o):
        """``[(place, condition)]`` of the byte load or call ``o`` reads, by what names it as the
        call found it; none where nothing does."""
        if o.name != "llvm.load" and not self.callee(o).startswith("__ld.M"):
            return []
        if self.width(o.res[0]) != 8:
            return []
        if not self.written(o):
            return self.placing(o)
        block = self.where[id(o)][0].name
        if not self.moments or self.paths.after.get(block, 0) >> self.paths.rank.get(block, 0) & 1:
            return []
        seq = self.moment(o)
        return [
            (("cell", (p[1], seq)) if p[0] == "cell" else (conditions.AFTER, p, seq), when)
            for p, when in self.placing(o)
        ]

    def placing(self, o):
        """:meth:`places`, whatever is stored before."""
        terms, k = at = self.address(o.args[0])
        if through := self.pointed(o):
            made = through[1]
            return [
                (
                    (
                        ("?", (o.res[0], s))
                        if s.index and s.at is None
                        else ("stream", s, at, index, made)
                    ),
                    when,
                )
                for s, index, when in self.reads(o)
            ]
        if not terms:
            return [(("cell", k), self.paths.always)]
        out = []
        for index, base, plus, when in self.indexed(terms):
            at = (k + base & 0xFFFF, index, plus) if index else None
            alone = not index and plus == 0
            found = ("cell", k + base & 0xFFFF) if alone else ("element", k, terms, at)
            out.append((found, when))
        return out

    def const_of(self, v):
        """The value of constant ``v``, or None."""
        if isinstance(v, High):
            k = self.const_of(v.word)
            return None if k is None else k >> 8 & 255
        return v if isinstance(v, int) else super().const_of(v)

    def wide(self, v):
        """What word ``v`` is computed as with nothing added, or ()."""
        d = None if self.stops(v) else self.defs.get(v)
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
        if self.stops(d.res[0]):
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

    def words(self, *halves, traced=False):
        """:meth:`whole` of the word whose high and low bytes are ``halves``; ``traced``: each
        with the condition it is the value under."""

        def pair(halves):
            return Join(*map(self.plain, halves))

        def made(x):
            j, k = map(self.const_of, x)
            if x.high == High(x.low):
                return x.low
            return x if None in (j, k) else (j & 255) << 8 | k & 255

        def alike(x):
            return [] if made(x) is not x else list(map(pair, self.alike(*x)))

        if not traced:
            return list(dict.fromkeys(map(made, self.back(pair(halves), alike))))

        def ways(x):
            more = alike(x)
            return more and [
                (y, c) for y, (_, c) in zip(more, self.paths.ways(_word(x.high)), strict=True)
            ]

        out = {}
        for x, when in self.spread(pair(halves), ways):
            self.paths.add(out, made(x), when)
        return list(out.items())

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
        if (key := (v, self.root)) in self.making:
            return self.making[key]
        self.making[key] = seen = {}
        todo = [(v, -1)]
        while todo:
            v, bits = todo.pop()
            bits &= (1 << (self.width(v) or 64)) - 1
            if not bits & ~seen.get(v, 0):
                continue
            seen[v] = bits = bits | seen.get(v, 0)
            if self.stops(v):
                continue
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
                if at := self.cells.get(a) or self.states.get(a, ((),))[0] or self.start(a):
                    out.add(at[0])
                elif (d := self.defs.get(a)) and (
                    d.name == "llvm.load" or self.callee(d).startswith("__ld.M")
                ):
                    if not self.pointed(d):
                        out.add(self.address(d.args[0])[1])
        return out - {0}

    def streams(self, v, own):
        """The :class:`Stream` reads ``v`` is computed from, but for ``own``."""
        mine = {_word(x) for j in own for x in _halves(j)}
        made = set().union(*(self.makes(_word(x)) for x in _halves(v) if not isinstance(x, int)))
        reads = (d for a in made - mine if (d := self.defs.get(a)) and "l" == d.name[:1])
        return frozenset(
            stream
            for d in reads
            if (d.name == "llvm.load" or self.callee(d).startswith("__ld.M")) and self.pointed(d)
            for stream, *_ in self.reads(d)
        )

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
        """``({constant: condition}, {sign: condition})`` of what ``v`` may add: the constants,
        and of any other amount the sign it is added with, a signed one with both."""
        if is_truth(self, v):
            test = self.paths.test
            return {0: test(v, (0,), {0}), 1: test(v, (0,), {None})}, {}
        ks, signs = {}, {}
        for x, when in self.traced(v, forms.bits):
            terms, k = forms.of(x)
            if not terms:
                self.paths.add(ks, k, when)
            for y, n in terms:
                ways = {1 if signed(n, forms) > 0 else -1}
                if self.defining(y, "arith.extsi"):
                    ways = {1, -1}
                for s in ways:
                    self.paths.add(signs, s, when)
        return ks, signs

    def update(self, cell, own, v, when):
        """Add to ``cell`` what storing or passing back ``v`` under condition ``when`` does to
        the value it had, any of ``own``."""
        if not isinstance(v, Join):
            self.moved(cell, v, self.forms[cell.bits], own, 1, when)
            return
        cell.apart = True
        had = [x if isinstance(x, Join) else Join(High(x), x) for x in own]
        for scale, k in ((256, 0), (1, 1)):
            for x, way in self.traced(v[k]):
                self.moved(
                    cell, x, self.forms[8], {j[k] for j in had}, scale, self.paths.beside(when, way)
                )

    def loaded(self, cell, v, own, when, then=()):
        """Add to ``cell`` that ``v``, computed of none of ``own``, is stored under ``when``, or
        what it is ``then`` made, ``(how, constant)`` of :data:`COMPUTES`, None unknown."""
        cell.loads = True
        source = self.origins(v, own)
        cell.source |= source
        ways = self.valued(v) if self.now and then is not None else [(None, self.paths.always)]
        streams = self.streams(v, own)
        for value, way in ways:
            if value is not None and then:
                value = {then[0]: [value, then[1]]} | ({"bits": 16} if self.width(v) == 16 else {})
            value = None if value is None else json.dumps(value)
            way = self.paths.beside(when, way)
            self.move(cell, "load", (streams, frozenset(source), value), way)

    def valued(self, v):
        """``[(value, condition)]`` of what :meth:`value` says ``v`` is: a read of one of several
        places each has a name for is of each under its own."""
        places = self.places(d) if (d := self.defs.get(v)) else []
        if len(places) > 1:
            ways = [(self.placed(place, [ROOM]), when) for place, when in places]
            if all(said for said, _ in ways):
                return ways
        return [(self.value(v), self.paths.always)]

    def value(self, v, room=None):
        """What ``v`` is, as :func:`info` writes it: a constant, a place, or what is computed of
        such; None where that is not said, or takes more than :data:`ROOM` parts."""
        room = room if room is not None else [ROOM]
        room[0] -= 1
        if room[0] < 0:
            return None
        if (k := self.const_of(v)) is not None:
            return k
        if isinstance(v, (High, Join)):
            parts = [self.value(x, room) for x in ((v.word,) if isinstance(v, High) else v[::-1])]
            how = "high" if isinstance(v, High) else "word"
            return None if None in parts else {how: parts[0] if how == "high" else parts}
        if self.stops(v) or v in self.cells or self.start(v):
            said = [_place(("cell", a)) for a in self.held(v)] if self.lasts(v) else None
            return said and (said[0] if len(said) == 1 else {"word": said})
        d = self.defs.get(v)
        if self.types[v] not in ("i8", "i16"):
            return None
        if v in self.arg_src or d and d.name == "arith.select":
            return self.chosen(v, room)
        if d is None:
            return None
        if d.name == "llvm.load" or self.callee(d).startswith("__ld.M"):
            return self.read(d, room)
        if d.name in ("arith.extui", "arith.trunci", "llvm.freeze"):
            if self.types[d.args[0]] == "i1" or (x := self.value(d.args[0], room)) is None:
                return None
            return {"low": x} if d.name == "arith.trunci" else x
        if d.name not in COMPUTES:
            return None
        how, parts = COMPUTES[d.name], [self.value(x, room) for x in d.args]
        if None in parts:
            return None
        if d.name in SHIFTS:
            if not isinstance(parts[1], int):
                return None
            parts[1] *= 1 if d.name == SHIFTS[0] else -1
        return {how: parts} | ({"bits": 16} if self.width(v) == 16 else {})

    def lasts(self, v):
        """Whether state value ``v`` is one of the call, not what the first call found alone."""
        return v in self.states or v in self.cells or self.paths.kept.issuperset(self.start(v))

    def chosen(self, v, room):
        """:meth:`value` of what edges or a condition choose: any of those it may be, or what a
        loop inside carries from one turn to the next."""
        if (n := self.turn.get(self.arg_block[v].name) if v in self.arg_src else None) is None:
            said = self.each([v], room)
            return said and (said[0] if len(said) == 1 else {"either": said})
        if (said := self.each(self.carries(v)[0], room)) is None:
            return None
        there = self.carried.setdefault(n, {})
        return {"turn": n, "carry": there.setdefault(v, len(there)), "from": said}

    def carries(self, v):
        """What the first turn of a loop inside, and every other, has for ``v`` of its head."""
        home, out = self.arg_block[v].name, ([], [])
        for o, i, _ in self.arg_src[v]:
            out[self.paths.returns(o, home)].append(o.args[i])
        return out

    def each(self, ways, room):
        """:meth:`value` of each value of ``ways`` and those it is chosen from; None unknown."""
        said, bits = [], self.width(ways[0])
        for x, k in self.sums([(x, 0) for x in ways], bits):
            if (one := k if x is None else self.value(x, room)) is None:
                return None
            if x is not None and k:
                one = {"add": [one, k]} | ({"bits": 16} if bits == 16 else {})
            said += [one] if one not in said else []
        return said

    def turns(self):
        """``{when a turn of a loop inside starts: [{"from": values, "next": values}]}`` of what
        the values said so far, and those these are said by, are carried as, by number."""
        self.index = self.root = None
        out, done = {}, -1
        while done != (done := sum(map(len, self.carried.values()))):
            for n, there in list(self.carried.items()):
                for v in list(there)[len(out.setdefault(n, [])) :]:
                    first, later = (self.each(ways, [ROOM]) for ways in self.carries(v))
                    out[n].append({"from": first, "next": later})
        return dict(sorted(out.items()))

    def sums(self, ways, bits):
        """``{(value, constant): None}`` of the sums that those of ``ways`` are by choices and
        constants added, the value None for the constant alone."""
        out, seen, todo = {}, set(), ways[::-1]
        while todo:
            if (way := todo.pop()) in seen:
                continue
            seen.add(way)
            x, k = way
            terms, more = self.forms[bits].of(x)
            k = k + more & (1 << bits) - 1
            if not terms:
                out[None, k] = None
                continue
            if len(terms) == 1 and (y := next(iter(terms)))[1] == 1 and self.width(y[0]) == bits:
                x = y[0]
            else:
                x, k = way
            d = self.defs.get(x)
            if self.stops(x) or x in self.cells or self.start(x):
                out[x, k] = None
            elif x in self.arg_src and self.arg_block[x].name not in self.turn:
                todo += [(y, k) for y in reversed(self.passed[x])]
            elif d and d.name == "arith.select":
                todo += [(y, k) for y in d.args[:0:-1]]
            else:
                out[x, k] = None
        return out

    def total(self, terms, room):
        """:meth:`value` of the sum of ``terms``, None where one is not added once."""
        parts = [self.value(x, room) if n == 1 else None for x, n in sorted(terms, key=str)]
        if not parts or None in parts:
            return None
        return parts[0] if len(parts) == 1 else {"add": parts, "bits": 16}

    def placed(self, place, room):
        """:meth:`value` of the byte at ``place`` of :meth:`places`, None where it has no name."""
        place = conditions.mine(place, self.index)
        said = self.paths.named(place)
        read = place[1] if place[0] == conditions.AFTER else place
        return said and said | self.based(read[4] if read[0] == "stream" else (), room)

    def based(self, made, room):
        """The ``base`` of a stream whose pointer is ``made`` of a high and a low byte, if said."""
        base = [self.value(x, room) for x in made[::-1]] if len(made) == 2 else [None]
        return {} if None in base else {"base": base}

    def read(self, o, room):
        """:meth:`value` of what load or call ``o`` reads, where no store may come before."""
        places = self.places(o)
        if len(places) == 1 and (said := self.placed(places[0][0], room)):
            return said
        if self.width(o.res[0]) != 8:
            return None
        after = {"seq": self.moment(o)} if self.written(o) else {}
        through = self.pointed(o)
        made, terms, k = through[1:] if through else ((), *self.address(o.args[0]))
        if (at := self.total(terms, room)) is None and terms:
            return None
        if through:
            stream = _said(self.reads(o)[0][0])
            return stream | {"at": at, "plus": k} | self.based(made, room) | after
        return ({"element": k, "at": at, "plus": 0} if terms else {"cell": k}) | after

    def moment(self, o):
        """The last of the times :attr:`order` counts that is before operation ``o``."""
        block, i = self.where[id(o)]
        return bisect_left(self.moments, (self.paths.rank.get(block.name, -1), i))

    def moved(self, cell, v, forms, own, scale, when):  # pylint: disable=too-many-locals
        """Add to ``cell`` what taking the value ``v`` under condition ``when`` does to any of
        ``own``, in units of ``scale``."""
        self.part = None if forms.bits == cell.bits else "low" if scale == 1 else "high"
        d, (terms, k) = self.defs.get(v), forms.of(v)
        if v in own:
            return
        if not terms and scale == 1 and forms.bits == cell.bits:
            cell.sets.add(k)
            self.move(cell, "set", k, when)
            return

        def mine(x):
            return not own.isdisjoint(self.ends(x, forms.bits))

        if d and d.name == "arith.xori" and mine(d.args[0]):
            if (flip := self.const_of(d.args[1])) is not None:
                flip &= forms.ones
                cell.flips.add(flip * scale)
                for x, way in self.traced(d.args[0], forms.bits):
                    way = self.paths.beside(when, way)
                    if x in own:
                        self.move(cell, "flip", flip * scale, way)
                    elif (k := self.const_of(x)) is not None and forms.bits == cell.bits:
                        self.move(cell, "set", (k ^ flip) & forms.ones, way)
                    else:
                        self.loaded(cell, x, own, way, ("xor", flip))
                return
        kept = [t for t in terms if t[1] == 1 and mine(t[0])]
        if len(kept) != 1 or len(terms) == 1 and not k:
            self.loaded(cell, v, own, when)
            return
        ways, moved = {k: when}, {}
        for x, n in terms - set(kept):
            if forms.bits == 8 and self.width(x) == 16 and self.within(x, SHIFTS[0], 0xFF00):
                continue
            ks, signs = self.amounts(x, forms)
            total = {}
            for w, a in ways.items():
                for j, b in ks.items():
                    self.paths.add(total, w + n * j, self.paths.beside(a, b))
            ways = total
            for s, way in signs.items():
                s = s if signed(n, forms) > 0 else -s
                self.paths.add(moved, s, self.paths.beside(when, way))
            if signs:
                cell.by |= self.origins(x, own)
            cell.tests |= is_truth(self, x)
        for x, way in self.traced(kept[0][0], forms.bits):
            j = self.const_of(x)
            if x in own:
                for w, a in ways.items():
                    if step := signed(w, forms) * scale:
                        self.move(cell, "step", step, self.paths.beside(a, way))
                for s, a in moved.items():
                    self.move(cell, "rate", s, self.paths.beside(a, way))
            elif moved:
                self.loaded(cell, x, own, self.paths.beside(when, way), None)
            elif j is None or forms.bits < cell.bits:
                for w, a in ways.items():
                    self.loaded(cell, x, own, self.paths.beside(a, way), w and ("add", w))
            else:
                for w, a in ways.items():
                    cell.sets.add(j + w & forms.ones)
                    self.move(cell, "set", j + w & forms.ones, self.paths.beside(a, way))
        cell.rates |= moved.keys()
        cell.steps |= {signed(w, forms) * scale for w in ways} - {0}


def _turning(order, found):
    """The values ``order``, each before those it leads to by ``found`` but for the ways back,
    as groups of those that lead to one another, in that order."""
    at = {x: i for i, x in enumerate(order)}
    if all(at[y] > i for x, i in at.items() for y, _ in found[x]):
        return [{x: None} for x in order]
    graph = nx.DiGraph((x, y) for x in order for y, _ in found[x])
    groups = (sorted(g, key=at.get) for g in nx.strongly_connected_components(graph))
    return [dict.fromkeys(g) for g in sorted(groups, key=lambda g: at[g[0]])]


def _passed(made, kept, head, uses, leads):
    """Those of ``kept``, ``{value: when it is}``, that a call which has come to one may yet pass
    over for a value before it, or of the same time where that is made of ``head`` or neither
    is: one that a use, ``(value, when)``, is of by choices and sums of what is not kept
    (``made``). ``leads``: whether a call at one time may come to another."""
    graph = nx.DiGraph((v, x) for v, xs in made.items() for x, _ in xs)
    graph.add_nodes_from((head, *(x for x, _ in uses)))
    mine = nx.ancestors(graph, head) | {head}
    graph.remove_edges_from([(v, x) for v in kept for x in graph.succ[v]])
    groups, olds = nx.condensation(graph), {}
    for n in reversed(list(nx.topological_sort(groups))):
        own = {v for v in groups.nodes[n]["members"] if v == head or v in kept}
        olds[n] = own.union(*(olds[m] for m in groups.succ[n]))
    group, at = groups.graph["mapping"], kept | {head: (-1, 0)}
    met = {(q, use) for x, use in uses for q in olds[group[x]]}

    def over(v, q):
        return at[q] < at[v] or at[q] == at[v] and q != v and (q in mine or v not in mine)

    return [v for v, p in kept.items() if any(over(v, q) and leads(p, use) for q, use in met)]


def _word(x):
    """The value ``x`` is a byte of, or is."""
    return x.word if isinstance(x, High) else x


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
    out = {a: Cell(word=at if len(at) > 1 else ()) for a, at in loop.cells.items()}
    regs = {}
    for head, cell in out.items():
        for o, i, case in loop.arg_src[head]:
            if not loop.start(o.args[i]):
                here = loop.paths.edge(o, {loop.arg_block[head].name}, case)
                for end, when in loop.traced(o.args[i], loop.width(head)):
                    loop.update(cell, {head}, end, loop.paths.then(here, when))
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


def moves(loop):
    """``{address: moves}`` (:class:`Cell`) of the state bytes and words of a :class:`_Loop` of
    ``states``, by the address of the low byte: each by when it is made, of the value before."""
    out = {}
    for head, at in loop.cells.items():
        cell, made, bits = Cell(word=at if len(at) > 1 else ()), loop.made[head], loop.width(head)
        for v in made:
            loop.root, loop.now = v, loop.order[v]
            block = loop.arg_block[v] if v in loop.arg_block else loop.where[id(loop.defs[v])][0]
            here = loop.paths.reach(block)
            for end, when in loop.traced(v, bits):
                loop.update(cell, {head, *made} - {v}, end, loop.paths.then(here, when))
        loop.root, loop.now = None, loop.order[END]
        for o, i, case in loop.arg_src[head]:
            if not loop.start(o.args[i]):
                here = loop.paths.edge(o, {loop.arg_block[head].name}, case)
                for end, when in loop.traced(o.args[i], bits):
                    loop.update(cell, {head, *made}, end, loop.paths.then(here, when))
        out[at[0]] = cell.moves
    return out


def elements(loop):
    """``{(address, ...): Cell}`` of the arrays stored to at an index, by the address the index
    adds to: what a value stored is to the one its element held when read. Two arrays whose
    elements at one index are read as a word are one of words, the low bytes' first."""
    place, reads, stores, when, pairs, out = {}, {}, {}, {}, {}, {}
    here = {id(b): loop.paths.reach(b) for b in loop.blocks}
    for o in loop.walk():
        callee = loop.callee(o)
        if callee.startswith("__ld.M") or o.name == "llvm.load":
            place[o.res[0]] = at = loop.address(o.args[0])
            reads.setdefault(at, []).append(o.res[0])
        elif callee.startswith("__st.M") or o.name == "llvm.store":
            stores[(id(loop.where[id(o)][0]), *loop.address(o.args[1]))] = o.args[0]
            when[(id(loop.where[id(o)][0]), *loop.address(o.args[1]))] = loop.order.get(id(o))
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
        had, loop.index, loop.now = reads.get((terms, k), []), terms, when[block, terms, k]
        if paired:
            had = [Join(h, l) for h in reads.get((terms, high), ()) for l in had]
            for w, met in loop.words(stores[block, terms, high], v, traced=True):
                for end, way in (
                    [(w, loop.paths.always)] if isinstance(w, Join) else loop.traced(w, 16)
                ):
                    way = loop.paths.beside(met, way)
                    loop.update(cell, set(had), end, loop.paths.then(here[block], way))
        else:
            cell.apart = bool(word)
            for end, way in loop.traced(v):
                scale = 256 if k == high else 1
                way = loop.paths.then(here[block], way)
                loop.moved(cell, end, loop.forms[8], set(had), scale, way)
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
    for v in place:
        for x in loop.makes(loop.defs[v].args[0]).keys() & loads.keys():
            for cell in loads[x]:
                cell.reads = True
    for reg, made in loop.sounds():
        for x in made.keys() & loads.keys():
            for cell in loads[x]:
                cell.regs.add(reg)


def analyse(text, entry, reach, prefix, pointers=None, *, stores=None, fixed=None):
    """:func:`steps` of the loop calling ``entry`` of LLVM IR ``text``
    (:func:`llvmopt.endless`); empty where it does not flatten to one. ``pointers``: the address
    of each access's instruction and of the pointer it reads through, by location number."""
    text = llvmopt.endless(text, entry, reach, prefix, stores, fixed=fixed)
    if text is None:
        return {}, {}, {}
    blocks = llvmopt.loops(text, prefix)[llvmopt.MAIN]
    loop = _Loop(blocks, pointers, reach=reach)
    cells, arrays = steps(loop), elements(loop)
    loop.paths.close()
    loop = _Loop(blocks, pointers, states=True, reach=reach)
    made, stored = moves(loop), elements(loop)
    for a, cell in cells.items():
        cell.moves = _moves(loop.paths, made.get(a, {}))
    for at, cell in arrays.items():
        cell.moves = _moves(loop.paths, stored[at].moves) if at in stored else []
    turns = loop.turns()
    del made, stored
    loop.paths.close()
    follow(cells, text, prefix)
    return cells, arrays, turns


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


def _said(stream):
    """How :func:`info` writes :class:`Stream` ``stream``."""

    def at(a):
        return dict(zip(("cell", "seq"), a)) if isinstance(a, tuple) else a

    return {
        "stream": list(stream.pointer),
        "from": list(map(at, stream.filled)),
        "at": at(stream.at),
        "plus": stream.plus if stream.at is not None or not stream.index else None,
        "pc": stream.pc,
    }


def _place(place):
    """How :func:`info` writes a place of :mod:`conditions`; None where nothing names it."""
    what, *at = place
    if what == conditions.AFTER:
        said = _place(at[0])
        return said and said | {"seq": at[1]}
    if what == "cell":
        return dict(zip((what, "seq"), at[0])) if isinstance(at[0], tuple) else {what: at[0]}
    if what == "stream":
        return _said(at[0]) if at[2] in (None, conditions.OWN) else None
    if what == "element" and at[1] == conditions.OWN:
        return {what: at[0]}
    if what == "element" and at[2]:
        base, index, plus = at[2]
        if (said := _place(index)) is not None:
            return {
                what: base,
                "at": said["cell"] if said.keys() == {"cell"} else said,
                "plus": plus,
            }
    return None


def _moves(paths, made):
    """``moves`` of :func:`info`: each of ``moves`` and the ways it happens in."""
    out = []
    for (n, how, value, part), when in made.items():
        if how == "load":
            streams, source, known = value
            value = {"source": sorted(source), "streams": sorted(map(_said, streams), key=str)}
            value |= {"value": json.loads(known)} if known else {}
        half = {"half": part} if part else {}
        out.append(((n, how, json.dumps([value, half])), {"seq": n, how: value, **half}, when))
    out.sort(key=lambda m: m[0])
    return [move | {"when": paths.spelled(when)} for _, move, when in out]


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


def _feeds(f, v, row):
    """Follow a scalar load to uses through SSA arithmetic and control-flow edges."""
    todo, seen = [v], set()
    feeds = row["feeds"]
    while todo:
        x = todo.pop()
        if x in seen:
            continue
        seen.add(x)
        for o in f.users.get(x, ()):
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
                todo.extend(
                    arg
                    for succ, indices, _ in o.edges()
                    for (arg, _), i in zip(f.block_of[succ].args, indices)
                    if o.args[i] == x
                )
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
                        row["regs"].add(at & 65535)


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


def info(cells, arrays, turns, *, extra=None, fields=None):
    """``info["state_moves"]``: how many state bytes and words have each role, and by address
    the role of each byte, or by its low byte's of each word, and what :class:`Cell` holds;
    the same of an element of each of ``arrays`` (:func:`elements`); and what the loops inside
    a call carry (:meth:`_Loop.turns`). Include SSA-only roles of additional scalars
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
    return {"roles": dict(sorted(roles.items())), **out, "loops": turns}
