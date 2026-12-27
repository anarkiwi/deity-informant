"""The conditions a call of play takes each of its ways under, by the state it found.

A condition is a BDD over the bits of places: the bytes a call found, each eight variables, the
highest first. A test of bytes is read by its value for each of the 256 a byte may be, so
whatever a call computes of one byte before it tests it, the condition is of the byte it found.
What no place names is a place of its own, one the condition is quantified over where it is
written (:meth:`Paths.spelled`).
"""

from __future__ import annotations

from functools import lru_cache, reduce
from itertools import accumulate, count, product

import networkx as nx
import numpy as np
from dd import cudd

from .arithmetic import CASTS

#: Ways a value is known in; one of more is known as itself alone.
WAYS = 8
#: Nodes a condition is read on in; one of more is known as itself alone.
NODES = 256
#: Entries of the cache of the BDDs, which else grows with what they are asked.
CACHE = 1 << 20
#: The managers BDDs may be left of. One collected in a cycle with its BDDs may go before them,
#: and they read it as they go: held here it is in none.
_MANAGERS = []
#: Alternatives a condition is written in; one of more is written with less of it named.
MOST = 16

#: Where a call ends, past every block.
END = ""
#: The index of the element a move is of, in the places its condition reads.
OWN = "own"
#: A place a call may store to before it is read: ``(AFTER, place, when it is read)``.
AFTER = "after"
#: The place that is whether two others, each with what is added to it, compare as one says.
TEST = "test"
#: What a comparison is called, and where it is false.
_NAMED = {"==": "!=", "<": ">="}
#: What is unknown of a condition kept shorter, and of a loop inside: the turn that comes last.
SHORT, TURN = "short", "turn"

_COMPARE = dict(
    enumerate(
        (
            np.equal,
            np.not_equal,
            np.less,
            np.less_equal,
            np.greater,
            np.greater_equal,
            np.less,
            np.less_equal,
            np.greater,
            np.greater_equal,
        )
    )
)
_SIGNED = range(2, 6)
_BINARY = {
    "arith.addi": np.add,
    "arith.subi": np.subtract,
    "arith.muli": np.multiply,
    "arith.andi": np.bitwise_and,
    "arith.ori": np.bitwise_or,
    "arith.xori": np.bitwise_xor,
    "arith.shli": np.left_shift,
    "arith.shrui": np.right_shift,
}


#: The casts, and what passes its operand on.
_UNARY = {*CASTS, "arith.extsi", "llvm.freeze"}


class Paths:
    """The conditions of the ways through the body of a :class:`playloop._Loop`, and what each
    value is in them: ``{(place, values): condition}``, the ``values`` it has for each of the
    byte or word the call found at ``place``, or one where that is None. Blocks and values are
    read once each, in the order a call takes them. ``name`` gives a place as it is written, None
    one that has no name."""

    def __init__(self, loop, name):
        self.begin(name)
        self.loop, self.blocks = loop, {b.name: b for b in loop.blocks}
        loop.paths = self
        graph, first = flow(loop.blocks)
        order = list(nx.dfs_postorder_nodes(graph, first))[::-1]
        self.rank = rank = {name: i for i, name in enumerate(order)}
        ends = [(b, END) for b in order if first in graph.succ[b] or not graph.succ[b]]
        graph.remove_edges_from([(b, first) for b, _ in ends])
        self.after = after(graph, rank)
        graph.add_edges_from(ends)
        #: The blocks a call that comes to its end takes.
        self.graph = graph.subgraph({first} | nx.descendants(graph, first)).copy()
        self.graph = self.graph.subgraph(nx.ancestors(self.graph, END) | {END}).copy()
        order = [b for b in order if b in self.graph]
        #: The last block every way to each takes.
        self.over = nx.immediate_dominators(self.graph, first) | {first: None}
        under = nx.immediate_dominators(self.graph.reverse(copy=False), END)
        self.memo, self.known, self.truth = {first: self.always}, {}, {}
        moved = {a for at in loop.cells.values() for a in at} | loop.stores.keys()
        #: The state bytes a call leaves as it found them.
        self.kept = {a for v in loop.defs for a in loop.start(v)} - moved
        #: The first blocks of the loops inside.
        self.heads = {
            s
            for b in loop.blocks
            for s, *_ in b.ops[-1].edges()
            if s != first and self.returns(b.ops[-1], s)
        }
        self._begun(self.blocks[first])
        for block in order:
            if block != first:
                self.memo[block] = self._reached(block, under)
            self._read(self.blocks[block])

    def begin(self, name):
        """Start with no place known, each named by ``name``."""
        self.loop, self.name, self.fresh = None, name, count()
        self.bdd = cudd.BDD()
        _MANAGERS.append(self.bdd)
        self.bdd.configure(reordering=False, max_cache_hard=CACHE)
        self.always, self.never = self.bdd.true, self.bdd.false
        #: The variables of each place, the highest bit's first, and the place of each.
        self.vars, self.place, self.tables, self.said = {}, {}, {}, {}
        self.split, self.taken, self.since = {}, {}, {}
        #: The cube of the variables that are of one turn of a loop inside.
        self.turns = self.always
        #: What is left out of each condition kept shorter; the addresses each place turns on.
        self.lost, self.turned = {}, {}
        #: What :meth:`short` keeps of each condition too large; the cube of each place.
        self.smaller, self.cubes = {}, {}

    def close(self):
        """Release every BDD, and each manager none is left of."""
        self.place.clear()
        all_held = (self.vars, self.tables, self.said, self.split, self.taken, self.since)
        all_held += self.lost, self.turned, self.smaller, self.cubes
        for held in (*all_held, self.memo, self.known, self.truth):
            held.clear()
        self.loop = self.bdd = self.always = self.never = self.turns = None
        _MANAGERS[:] = [bdd for bdd in _MANAGERS if len(bdd)]

    def either(self, conditions):
        """The condition that any of ``conditions`` holds."""
        return reduce(self._or, conditions, self.never)

    def _or(self, a, b):
        """The condition that ``a`` or ``b`` holds, or less that is known of it where it is large:
        a sum of many is shortened once in a while, not at each."""
        when = a | b
        return when if when.dag_size <= 8 * NODES else self.short(when, next(self.fresh))

    def both(self, conditions):
        """The condition that all ``conditions`` hold."""
        return reduce(cudd.Function.__and__, conditions, self.always)

    def some(self, gone, when):
        """The condition that ``when`` holds for some values of the variables of cube ``gone``.
        By the cube: ``dd`` makes one of names by going over every variable there is."""
        return self.bdd.apply(r"\E", gone, when)

    def every(self, gone, when):
        """The condition that ``when`` holds for all values of the variables of cube ``gone``."""
        return self.bdd.apply(r"\A", gone, when)

    def cubed(self, names):
        """The cube of the variables ``names``, made from the lowest up."""
        names = sorted(names, key=lambda x: int(x[1:]), reverse=True)
        return self.both(map(self.bdd.var, names))

    def turned_on(self, when):
        """Whether condition ``when`` is of one turn of a loop inside."""
        return self.some(self.turns, when) != when

    def add(self, held, key, when):
        """Add to the conditions ``held`` that ``key`` is so under ``when`` too."""
        held[key] = self._or(held[key], when) if key in held else when

    def bits(self, place, width=8):
        """The variables of ``place``, declared at the next levels on first use."""
        if place not in self.vars:
            names = [f"x{len(self.place) + i}" for i in range(width)]
            self.bdd.declare(*names)
            self.place |= dict.fromkeys(names, place)
            self.vars[place] = [self.bdd.var(n) for n in names]
            self.cubes[place] = self.both(self.vars[place][::-1])
        return self.vars[place]

    def unknown(self, what):
        """The condition of ``what`` nothing more is known of."""
        return self.bits(("?", what), 1)[0]

    def _reached(self, block, under):
        """The condition a call that comes to the last block every way to ``block`` takes comes
        to ``block`` under: always where every way on from there takes it."""
        at = under[self.over[block]]
        while at not in (block, END):
            at = under[at]
        if at == block:
            return self.always
        ways = [self.blocks[p].ops[-1] for p in self.graph.pred[block]]
        when = self.either(
            self.edge(o, {block}, top=self.over[block]) for o in ways if not self.returns(o, block)
        )
        if any(self.returns(o, block) and not self._over(block, o) for o in ways):
            when |= self.unknown((TURN, block))
        return self.short(when, block)

    def _over(self, block, o):
        """Whether every way to terminator ``o`` takes ``block``."""
        at = self.loop.where[id(o)][0].name
        while at not in (block, None):
            at = self.over[at]
        return at == block

    def unnamed(self, when):
        """The variables of condition ``when`` of places with no name."""
        return {x for x in when.support if not self.named(self.place[x])}

    def lasting(self, when):
        """What condition ``when`` of one turn of a loop inside says of every other."""
        return self.some(self.cubed(self.unnamed(when)), when)

    def then(self, when, way):
        """The condition of a value there is under ``when`` where it is one there is under
        ``way``, of a turn before where that goes back to one."""
        return (self.lasting(when) if self.turned_on(way) else when) & way

    def beside(self, when, way):
        """The condition of what there is under both ``when`` and ``way``, either of which may
        be of a turn before."""
        if self.turned_on(when) and not self.turned_on(way):
            when, way = way, when
        return self.then(when, way)

    def short(self, when, what):
        """Condition ``when`` of ``what``, or in :data:`NODES` less that is known of it."""
        if when.dag_size <= NODES:
            return when

        def fits(may, must):
            return (may, must) if may.dag_size + must.dag_size <= NODES else None

        if when not in self.smaller:
            self.smaller[when] = self._fewer(when, fits)
        may, must = self.smaller[when]
        self._lose(when, when.support - may.support - must.support, what)
        return must | may & self.unknown((SHORT, what))

    def less(self, when, gone, what):
        """:meth:`short` of a condition that is added to until nothing changes: without the
        variables ``gone``, which what is too large adds to, each time."""
        bit = self.unknown((SHORT, what))
        if when.dag_size > NODES:
            gone |= when.support - self.short(when, what).support - bit.support
        if gone.isdisjoint(when.support):
            return when
        self._lose(when, gone & when.support, what)
        gone = self.cubed(gone & when.support)
        return self.every(gone, when) | self.some(gone, when) & bit

    def _lose(self, when, gone, what):
        """Note that :meth:`short` leaves the variables ``gone`` of ``when`` out for ``what``."""
        self.lost.setdefault((SHORT, what), set()).update(self.place[x] for x in gone)
        if self.turned_on(when):
            self.turns &= self.unknown((SHORT, what))

    def named(self, place):
        """How ``place`` is written, None where it has no name."""
        if place[0] != TEST:
            return self.name(place)
        sides = [(self.name(at), k) for at, k in place[2:]]
        if None in (said for said, _ in sides):
            return None
        return [{"byte": said, "add": k} if k else said for said, k in sides]

    def sources(self, place):
        """The addresses of the state and of the arrays what ``place`` is turns on."""
        if place not in self.turned:
            self.turned[place] = set()
            self.turned[place] = self._sources(place)
        return self.turned[place]

    def _sources(self, place):
        what, *at = place
        if what == AFTER:
            return self.sources(at[0])
        if what in ("cell", "word"):
            return {a[0] if isinstance(a, tuple) else a for a in at}
        if what == TEST:
            return set().union(*(self.sources(x) for x, _ in at[1:]))
        if what == "stream":
            read = at[0]
            near = [read.at] if read.at else []
            return {
                a[0] if isinstance(a, tuple) else a for a in (*(read.filled or read.pointer), *near)
            }
        if what == "element":
            index = [v for v, _ in at[1]] if isinstance(at[1], frozenset) else []
            return {at[0]}.union(*(self.loop.origins(v, ()) for v in index))
        if isinstance(at[0], tuple) and at[0][0] == TURN:
            return self._computed(self._asked(at[0][1]))
        if at[0] in self.lost:
            return set().union(*(self.sources(x) for x in self.lost[at[0]]))
        if isinstance(at[0], tuple) and isinstance(at[0][0], int):
            return set().union(*(self.sources(x) for x in at[0][-1] if x))
        one = isinstance(at[0], str) or hasattr(at[0], "_fields")
        return self._computed([at[0]] if one else at[0])

    def _asked(self, head):
        """What the ways through the loop inside that block ``head`` is in are chosen by."""
        there = [b for b in self.rank if self.after.get(b, 0) >> self.rank[head] & 1]
        ends = (self.blocks[b].ops[-1] for b in there if self.after[head] >> self.rank[b] & 1)
        return [o.args[0] for o in ends if len({s for s, *_ in o.edges()}) > 1]

    def _computed(self, values):
        """The addresses ``values`` are computed from, through the comparisons."""
        loop, out, seen, todo = self.loop, set(), set(), list(values)
        while todo:
            v = todo.pop()
            if v in seen or isinstance(v, str) and v not in loop.types:
                continue
            seen.add(v)
            if isinstance(v, (str, tuple)):
                out |= loop.origins(v, ())
                for x in loop.makes(v) if isinstance(v, str) else ():
                    if (d := loop.defs.get(x)) and d.name == "arith.cmpi":
                        todo += d.args
        return out

    def reach(self, block, top=None):
        """The condition a call comes to ``block`` under, one that comes to the block named
        ``top`` before."""
        name = block.name
        if name not in self.memo:
            return self.unknown(name)
        above, todo = self.since.setdefault(top, {None: self.always, top: self.always}), []
        while name not in above:
            todo.append(name)
            name = self.over[name]
        out = above[name]
        for name in reversed(todo):
            above[name] = out = self.short(out & self.memo[name], (top, name))
        return out

    def before(self, o, p):
        """Whether operation ``o`` may run before ``p`` in one call."""
        (a, i), (b, j) = (self.loop.where[id(x)] for x in (o, p))
        later = self.after.get(a.name, 0) >> self.rank.get(b.name, 0) & 1
        return a is b and i < j or bool(later)

    def edge(self, o, to, case=..., top=None):
        """The condition a call takes terminator ``o`` to one of the blocks ``to`` under, or
        its way of ``case``, one that comes to block ``top`` before."""
        block = self.loop.where[id(o)][0]
        here = self.reach(block, top)
        succ = self.graph.succ.get(block.name, ()) if block.name in self.graph else ()
        live = [(s, k) for s, _, k in o.edges() if s in succ or s in to]
        took = {k for s, k in live if s in to and case in (..., k)}
        if len(live) == len(took):
            return here
        if o.name == "cf.cond_br":
            return here & self.true(o.args[0], True in took)
        ones = (1 << self.loop.width(o.args[0])) - 1
        cases = tuple(k & ones for _, _, k in o.edges() if k is not None)
        return here & self.test(o.args[0], cases, {k if k is None else k & ones for k in took})

    def ways(self, v):
        """``[(value, condition)]`` of what an edge or a condition chooses ``v`` from, in
        :meth:`playloop._Loop.picked`'s order, where the call comes to what does."""
        loop, d = self.loop, self.loop.defs.get(v)
        if v in loop.arg_src:
            home = loop.arg_block[v].name
            return [(o.args[i], self._way(o, home, case)) for o, i, case in loop.arg_src[v]]
        if d.name == "arith.select":
            return [(x, self.true(d.args[0], yes)) for x, yes in zip(d.args[1:], (True, False))]
        return [(a, self.always) for a in d.args]

    def _way(self, o, home, case):
        """The condition of the way of ``case`` of terminator ``o`` to block ``home``: of a loop
        inside, the turn that comes last is more than is known, and what has no name need not
        be on it what it was on the one before."""
        key = id(o), home, case
        if key not in self.taken:
            when = self.edge(o, {home}, case, self.over.get(home))
            if self.returns(o, home):
                turn = self.unknown((TURN, home, id(o), case))
                self.turns &= turn
                when = self.lasting(when) & turn
            elif home in self.heads:
                when &= ~self.unknown((TURN, home))
            self.taken[key] = when
        return self.taken[key]

    def returns(self, o, home):
        """Whether terminator ``o`` goes back to block ``home``."""
        return self.rank.get(self.loop.where[id(o)][0].name, len(self.rank)) >= self.rank.get(
            home, 0
        )

    def true(self, v, yes=True):
        """The condition that truth value ``v`` is ``yes``."""
        if (k := self.loop.const_of(v)) is not None:
            return self.always if bool(k) == yes else self.never
        if v not in self.truth:
            bit = self.unknown(v)
            self.truth[v] = ~bit, bit
        return self.truth[v][yes]

    def test(self, v, cases, took):
        """The condition that ``v`` is one of ``took`` of ``cases``, None any other value."""
        if self.loop.types.get(v) == "i1":
            return self.either(
                self.true(v, bool(k)) for k in (0, 1) if (k if k in cases else None) in took
            )
        others = [k for k in cases if (k not in took) == (None in took)]
        return self.either(
            when & self._held(place, np.isin(np.frombuffer(x, np.uint16), others) ^ (None in took))
            for (place, x), when in self.of(v).items()
        )

    def _held(self, place, held):
        """The condition of the truth values ``held`` of the value of ``place``."""
        if place is None or held.all() or not held.any():
            return self.always if held.all() else self.never
        key = place, held.tobytes()
        if key not in self.tables:
            if place[0] == "word":
                low, high = (self.bits(("cell", a)) for a in place[1:])
                bits = [*high, *low]
            else:
                bits = self.bits(place, len(held).bit_length() - 1)
            nodes, at = [self.never, self.always], held.astype(np.int64)
            for bit in reversed(bits):
                pairs, at = np.unique(at[::2] * len(nodes) + at[1::2], return_inverse=True)
                pairs = (divmod(int(k), len(nodes)) for k in pairs)
                nodes = [self.bdd.ite(bit, nodes[y], nodes[x]) for x, y in pairs]
            self.tables[key] = nodes[0]
        return self.tables[key]

    def of(self, v):
        """What value ``v`` is: ``{(place, values): condition}``."""
        if (k := self.loop.const_of(v)) is not None:
            return {_value(None, k & (1 << min(self.loop.width(v), 16)) - 1): self.always}
        if v in self.known:
            return self.known[v]
        if (at := self.loop.start(v)) and self.kept.issuperset(at):
            return {_state(at): self.always}
        return {(("?", v), _every(min(self.loop.width(v), 16))): self.always}

    def _begun(self, first):
        """Learn what the arguments of block ``first`` are that start as something computed of
        the state found: that of the state each call finds, whose bytes start as any."""
        before = [b for b in self.loop.blocks if b.name not in self.rank]
        for o in (o for b in before for o in b.ops if o.res):
            if at := self.loop.start(o.res[0]):
                self.known[o.res[0]] = {_state(at): self.always}
            elif self.loop.types[o.res[0]] in ("i1", "i8", "i16"):
                self._result(o, o.res[0])
        known, truth = self.known, self.truth
        self.known, self.truth = {}, {}
        names = {b.name for b in before}
        for a, _ in first.args:
            for o, i, _ in self.loop.arg_src.get(a, ()):
                if (
                    self.loop.where[id(o)][0].name in names
                    and self.loop.const_of(o.args[i]) is None
                ):
                    for now, was in (self.known, known), (self.truth, truth):
                        if o.args[i] in was:
                            now[a] = was[o.args[i]]

    def _read(self, block):
        """Learn what the arguments and results of ``block`` are."""
        loop = self.loop
        for a, t in block.args:
            if a in loop.cells:
                at = loop.cells[a]
                self.known[a] = {_state(at): self.always}
            elif a in loop.states:
                self.known[a] = {_state(*loop.states[a]): self.always}
            elif a in self.known or a in self.truth:
                continue
            elif a in loop.arg_src and t in ("i1", "i8", "i16"):
                if not any(self.returns(o, block.name) for o, *_ in loop.arg_src[a]):
                    self._chosen(a, self.ways(a))
        for o in block.ops:
            if o.res and o.res[0] in loop.states:
                self.known[o.res[0]] = {_state(*loop.states[o.res[0]]): self.always}
            elif o.res and loop.types[o.res[0]] in ("i1", "i8", "i16"):
                self._result(o, o.res[0])

    def _chosen(self, v, ways):
        """Learn that ``v`` is one of the values of ``ways``, ``[(value, condition)]``."""
        if self.loop.types[v] == "i1":
            self._judge(v, (self.either(c & self.true(x, yes) for x, c in ways) for yes in (0, 1)))
            return
        self._keep(v, ((k, c & when) for x, c in ways for k, when in self.of(x).items()))

    def _keep(self, v, found):
        """Know ``v`` as ``found``, ``[((place, values), condition)]``, where that is few."""
        out = {}
        for key, when in found:
            if when != self.never:
                self.add(out, key, when)
            if len(out) > WAYS or out.get(key, when).dag_size > NODES:
                return
        self.known[v] = out

    def _judge(self, v, ways):
        """Learn the conditions ``ways`` that truth value ``v`` is false and true."""
        no, yes = ways
        if max(no.dag_size, yes.dag_size) <= NODES:
            self.truth[v] = no, yes

    def _result(self, o, v):
        """Learn what the result ``v`` of operation ``o`` is."""
        loop = self.loop
        flag = loop.types[v] == "i1"
        if o.name == "arith.select":
            self._chosen(v, self.ways(v))
        elif o.name in ("llvm.load", "llvm.call"):
            if places := loop.places(o):
                self._keep(v, (((p, _every(8)), c) for p, c in places))
        elif o.name == "arith.cmpi":
            self._judge(v, self._compared(o))
        elif flag and o.name in ("arith.andi", "arith.ori"):
            no, yes = zip(*((self.true(a, False), self.true(a)) for a in o.args))
            some = o.name == "arith.ori"
            ways = self.both, self.either
            self._judge(v, (ways[not some](no), ways[some](yes)))
        elif flag and o.name == "arith.xori" and loop.const_of(o.args[1]):
            self.truth[v] = self.true(o.args[0]), self.true(o.args[0], False)
        elif flag and o.name == CASTS[0]:
            self._judge(v, self._tested(o, lambda x: x & 1 == 1))
        elif o.name in ("arith.extui", "arith.extsi") and loop.types[o.args[0]] == "i1":
            one = 1 if o.name == "arith.extui" else (1 << loop.width(v)) - 1
            ways = ((one, self.true(o.args[0])), (0, self.true(o.args[0], False)))
            self._keep(v, ((_value(None, k), c) for k, c in ways))
        elif not flag and (o.name in _BINARY or o.name in _UNARY):
            self._made(o, v)

    def _pairs(self, o):
        """``(place, operands' values, condition)`` of each way the operands of ``o`` are, the
        place that of one nothing names where they are of two, with ``[(place, values)]``."""
        known = [self.of(a) for a in o.args]
        wide = any(self.loop.width(a) > 16 for a in o.args)
        for ways in product(*(k.items() for k in known)):
            when = self.both(c for _, c in ways)
            places = {p for (p, _), _ in ways} - {None}
            args = [np.frombuffer(x, np.uint16).astype(np.int64) for (_, x), _ in ways]
            if when == self.never:
                continue
            if len(places) > 1 or wide:
                at = tuple(p for (p, _), _ in ways)
                yield ("?", (id(o), at)), list(zip(at, args)), when
            else:
                yield next(iter(places), None), args, when

    def _made(self, o, v):
        """Learn what sum, mask, shift or cast ``v`` is."""
        ones, found = (1 << self.loop.width(v)) - 1, []
        for place, args, when in self._pairs(o):
            if place and place[0] == "?" and isinstance(args[0], tuple):
                found.append(((place, _every(self.loop.width(v))), when))
                continue
            if o.name == "arith.extsi":
                args = [_signed(args[0], self.loop.width(o.args[0]))]
            out = _BINARY[o.name](*args) if o.name in _BINARY else args[0]
            found.append((_value(place, out & ones), when))
        self._keep(v, found)

    def _compared(self, o):
        """The conditions that comparison ``o`` is false and true."""
        loop, p = self.loop, o.int_prop("predicate")
        made = loop.defining(o.args[0], "arith.ori")
        if made and p < 2 and loop.const_of(o.args[1]) == 0:
            some = self.either(self.test(a, (0,), {None}) for a in made.args)
            none = self.both(self.test(a, (0,), {0}) for a in made.args)
            return (some, none) if p == 0 else (none, some)
        bits = loop.width(o.args[0])

        def holds(x, y):
            if p in _SIGNED:
                x, y = _signed(x, bits), _signed(y, bits)
            return _COMPARE[p](x, y)

        return self._tested(o, holds, p)

    def _versus(self, sides, p, bits):
        """The condition that comparison ``p`` holds of two bytes of the state, each
        ``(place, values)``, ``bits`` wide; None where one is none with something added."""
        plus = []
        for place, values in sides:
            k = int(values[0])
            whole = np.arange(256) + k & 255 if bits == 8 else np.arange(256)
            if place is None or not np.array_equal(values, whole):
                return None
            plus.append(k + 128 * (p in _SIGNED and bits == 8) & 255)
        (x, a), (y, b) = zip((place for place, _ in sides), plus)
        if p < 2:
            (x, a), (y, b) = sorted(((x, a), (y, b)), key=str)
            bit = self.bits((TEST, "==", (x, a - b & 255), (y, 0)), 1)[0]
            return ~bit if p else bit
        less, same = p in (2, 3, 6, 7), p in (3, 5, 7, 9)
        ways = (x, a), (y, b)
        bit = self.bits((TEST, "<", *(ways if less != same else ways[::-1])), 1)[0]
        return ~bit if same else bit

    def _tested(self, o, holds, p=None):
        """The conditions that ``holds``, of its operands' values, is false and true of ``o``."""
        out = ([], [])
        for place, args, when in self._pairs(o):
            if isinstance(args[0], tuple):
                bit = None if p is None else self._versus(args, p, self.loop.width(o.args[0]))
                bit = self.bits(place, 1)[0] if bit is None else bit
                ways = ~bit, bit
            else:
                held = np.asarray(holds(*args))
                ways = (self._held(place, ~held), self._held(place, held))
            for side, way in zip(out, ways):
                side.append(when & way)
        return tuple(map(self.either, out))

    def own(self, when, index):
        """Condition ``when`` with the elements it reads at ``index`` known as the move's own."""
        names = {}
        for name in when.support:
            place = self.place[name]
            if (named := mine(place, index)) != place:
                bits = self.bits(place)
                at = [x.var for x in bits].index(name)
                names[name] = self.bits(named, len(bits))[at].var
        return self.bdd.let(names, when) if names else when

    def values(self, f, bits):
        """``{function: mask}``: what ``f`` is where its highest variables, ``bits``, are the
        values of ``mask``."""
        if not bits:
            return {f: 1}
        if (key := (f, bits[0].var)) in self.split:
            return self.split[key]
        half = 1 << len(bits) - 1
        if f.var != bits[0].var:
            out = {g: m << half | m for g, m in self.values(f, bits[1:]).items()}
            self.split[key] = out
            return out
        self.split[key] = out = {}
        for up, g in enumerate((f.low, f.high)):
            for x, m in self.values(~g if f.negated else g, bits[1:]).items():
                out[x] = out.get(x, 0) | m << half * up
        return out

    def cube(self, f):
        """``{place: mask}`` of values ``f`` holds for all of."""
        out = {}
        while f != self.always:
            place = self.place[f.var]
            ways = self.values(f, self.vars[place])
            f = next(g for g in ways if g != self.never)
            out[place] = ways[f]
        return out

    def _is(self, place, mask):
        """The condition that the value of ``place`` has its bit set in ``mask``."""
        return self._held(place, _truths(mask)[: 1 << len(self.vars[place])])

    def cover(self, low, high, most):
        """``([{place: mask}], left)``: at most ``most`` cubes, one of which holds where ``low``
        does but for ``left`` and none where ``high`` does not, each of as few places as may
        be."""
        out = []
        while low != self.never and len(out) < most:
            cube = self.cube(low)
            held = [self._is(p, m) for p, m in cube.items()]
            rest = [*accumulate(held[::-1], cudd.Function.__and__, initial=self.always)]
            # What the places after must meet for ``high`` to hold, whatever those kept are.
            due, kept = high, []
            for place, own, left in zip(list(cube), held, rest[-2::-1]):
                if left <= due:
                    del cube[place]
                    continue
                for mask in simpler(cube[place]):
                    more = self._is(place, mask)
                    if left <= self.every(self.cubes[place], due | ~more):
                        cube[place], own = mask, more
                        break
                due = self.every(self.cubes[place], due | ~own)
                kept.append(own)
            out.append(cube)
            low &= ~self.both(kept[::-1])
        return out, low

    def _parts(self, when, unnamed):
        """The conditions ``when`` may and must hold under, whatever ``unnamed`` are."""
        unnamed = self.cubed(unnamed)
        return self.some(unnamed, when), self.every(unnamed, when)

    def spelled(self, when):
        """Condition ``when`` as a list of alternatives, each a list of ``[place, comparison,
        ...]``, in :data:`MOST`: those it holds under whatever has no name, and those it may
        hold under, which end with what else it turns on (:meth:`_rest`). Where they are more,
        half are the first of those it holds under, the others of fewer of the places."""
        if when not in self.said:
            may, must = self._parts(when, self.unnamed(when))
            sure, left = self.cover(must, must, MOST)
            some, over = self.cover(may & ~must, may, MOST - len(sure))
            if left != self.never or over != self.never:
                sure, _ = self.cover(must, must, MOST // 2)
                some = self._blurred(may, sure)
            self.said[when] = [self._terms(c) for c in sure]
            self.said[when] += [[*self._terms(c), self._rest(when, c)] for c in some]
        return self.said[when]

    def _blurred(self, may, sure):
        """What :meth:`cover` makes of condition ``may`` but for the cubes ``sure``, in half of
        :data:`MOST`, by as many of its places as it can."""
        held = self.either(self.both(self._is(p, m) for p, m in c.items()) for c in sure)

        def fits(may, _):
            some, over = self.cover(may & ~held, may, MOST // 2)
            return some if over == self.never else None

        return self._fewer(may, fits)

    def _fewer(self, when, fits):
        """What ``fits`` makes of the conditions ``when`` may and must hold under, by as many of
        the places with a name as it makes anything of, those whose loss leaves least of it lost
        first."""
        may, must = self._parts(when, self.unnamed(when))
        if (out := fits(may, must)) is not None:
            return out

        def without(*places):
            gone = self.both(self.cubes[p] for p in sorted(places, key=at.get, reverse=True))
            return self.some(gone, may), self.every(gone, must)

        read = sorted(may.support | must.support, key=lambda x: int(x[1:]))
        places = dict.fromkeys(self.place[x] for x in read)
        at = {p: i for i, p in enumerate(places)}
        order = sorted(places, key=lambda p: sum(f.dag_size for f in without(p)))
        few, most = 0, len(order)
        while few < most:
            n = (few + most) // 2
            made = fits(*without(*order[: n + 1]))
            few, most, out = (n + 1, most, out) if made is None else (few, n, made)
        return out

    def _terms(self, cube):
        """The terms of ``{place: mask}``."""
        out = []
        for place, mask in cube.items():
            said = self.named(place)
            if place[0] == TEST:
                how = place[1] if mask == 2 else _NAMED[place[1]]
                out.append([said[0], how, said[1]])
            else:
                out.append([said, *terms(mask)])
        return out

    def _rest(self, when, cube):
        """The term of what else condition ``when`` turns on where ``cube`` holds: the addresses
        that is of, None where none is known."""
        when &= self.both(self._is(p, m) for p, m in cube.items())
        places = {self.place[x] for x in when.support} - cube.keys()
        of = sorted(set().union(*map(self.sources, places)))
        return {"of": of} if of else None


def flow(blocks):
    """``(graph, name)``: the ways between ``blocks``, and the first in a loop, of all if none."""
    graph = nx.DiGraph((b.name, s) for b in blocks for s, *_ in b.ops[-1].edges())
    graph.add_nodes_from(b.name for b in blocks)
    turns = set().union(*(c for c in nx.strongly_connected_components(graph) if len(c) > 1))
    turns |= set(nx.nodes_with_selfloops(graph))
    order = list(nx.dfs_postorder_nodes(graph, blocks[0].name))[::-1]
    return graph, next((b for b in order if b in turns), order[0])


def after(graph, rank):
    """``{block: bits}``: the blocks that may run after each, a bit a ``rank``, itself where it
    is in a loop."""
    groups, out = nx.condensation(graph), {}
    for n in reversed(list(nx.topological_sort(groups))):
        members = groups.nodes[n]["members"]
        bits = [reduce(int.__or__, (1 << rank[b] for b in members if b in rank), 0)]
        loop = len(members) > 1 or graph.has_edge(*list(members) * 2)
        later = [bits[0]] if loop else []
        later += [out[m][0] | out[m][1] for m in groups.succ[n]]
        out[n] = bits[0], reduce(int.__or__, later, 0)
    return {b: out[n][1] for n in groups for b in groups.nodes[n]["members"]}


@lru_cache
def _every(bits):
    """The values a value of ``bits`` bits is known by where they are its own."""
    return np.arange(1 << bits, dtype=np.uint16).tobytes()


@lru_cache(1 << 12)
def _truths(mask):
    """The 256 truth values of the bits of ``mask``."""
    return (
        np.unpackbits(np.frombuffer(mask.to_bytes(32, "little"), np.uint8), bitorder="little") > 0
    )


def _state(at, n=None):
    """The key of the state byte or word, the low first, the call found ``at``, or has made there
    by ``n``."""
    at = at if n is None else tuple((a, n) for a in at)
    return ("cell" if len(at) == 1 else "word", *at), _every(8 * len(at))


def _value(place, values):
    """The key a value is known by."""
    return place, np.asarray(values, np.uint16).tobytes()


def _signed(x, bits):
    """``x`` of ``bits`` as a signed integer."""
    half = 1 << bits - 1
    return (x + half & (1 << bits) - 1) - half


def _alike(xs):
    """``(bits, value)`` where the bytes ``xs`` are all those whose ``bits`` are ``value``."""
    if xs.size == 0:
        return None
    same = 255 & ~int(np.bitwise_or.reduce(xs ^ xs[0]))
    return (same, int(xs[0]) & same) if len(xs) == 1 << 8 - same.bit_count() else None


def _runs(held):
    """``[first, last, ...]`` of the runs of ``held``, truth values of a byte's values, that of
    255 going on at 0."""
    first = np.flatnonzero(held & ~np.roll(held, 1))
    last = np.flatnonzero(held & ~np.roll(held, -1))
    turn = int(len(last) > 0 and last[0] < first[0])
    return np.stack((first, np.roll(last, -turn)), 1).ravel().tolist()


@lru_cache(1 << 12)
def terms(mask):
    """``(comparison, constant, ...)``: how a byte whose value has its bit set in ``mask``, some
    but not all, is spelled: under a mask, or in one of the fewest runs."""
    held = _truths(mask)
    if len(runs := _runs(held)) > 2:
        for how, xs in ("&", held), ("!&", ~held):
            if same := _alike(np.flatnonzero(xs)):
                return how, *same
    return "in", *runs


@lru_cache(1 << 12)
def simpler(mask):
    """The masks of more values than ``mask``'s that :func:`terms` spells shorter, shortest
    first."""
    held = _truths(mask)
    xs, runs = np.flatnonzero(held), _runs(held)
    same = 255 & ~int(np.bitwise_or.reduce(xs ^ xs[0]))
    under = (np.arange(256) ^ xs[0]) & same == 0
    found = [under]
    # All but the longest gap between two runs.
    gaps = [
        (low - high - 1 & 255, high + 1) for high, low in zip(runs[1::2], np.roll(runs[::2], -1))
    ]
    size, first = max(gaps)
    found.append(~np.isin(np.arange(256), np.arange(first, first + size) & 255))
    masks = (int.from_bytes(np.packbits(x, bitorder="little").tobytes(), "little") for x in found)
    masks = {m for m in masks if m != (1 << 256) - 1 and len(terms(m)) < len(terms(mask))}
    return sorted(masks, key=lambda m: (len(terms(m)), m.bit_count(), m))


def mine(place, index):
    """``place`` with each element it reads at ``index`` the move's own."""
    if place[0] == AFTER:
        return (AFTER, mine(place[1], index), place[2])
    if place[0] == TEST:
        return (*place[:2], *((mine(x, index), k) for x, k in place[2:]))
    if place[0] == "element" and place[2] == index:
        return (*place[:2], OWN, None)
    if place[0] == "element" and place[3]:
        base, at, plus = place[3]
        return (*place[:3], (base, mine(at, index), plus))
    if place[0] == "stream" and place[3] == index:
        return (*place[:2], OWN, OWN, *place[4:])
    return place
