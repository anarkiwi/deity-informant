"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

In the loop :func:`llvmopt.endless` shows, every state byte, or word of two, is a value its head
takes, so what the way back passes for it is what one call makes of it; :func:`steps` reads that
off.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from . import llvmopt, mlir
from .arithmetic import CASTS, SHIFTS, Forms
from .carries import SUMS, is_truth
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


class _Loop(mlir.Values):
    """The loop of the blocks :func:`llvmopt.endless` gives."""

    def __init__(self, blocks):
        super().__init__(blocks)
        self.passed = {a: [o.args[i] for o, i, _ in ways] for a, ways in self.arg_src.items()}
        starts = ((a, self.start(v)) for a, vs in self.passed.items() for v in vs)
        #: ``{value of the loop's head: (address, ...)}`` of the state bytes, a word's low first.
        self.cells = {a: at for a, at in starts if at}
        self.forms = {bits: Forms(self, bits) for bits in (8, 16)}

    def width(self, v):
        """The bits of integer ``v``, 0 where it is none."""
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
            more = self.picked(v) or through(v)
            todo += more
            if not more:
                out.append(v)
        return out

    def ends(self, v, bits=8):
        """The values ``v`` may be modulo 2 ** ``bits``: words through the joins of the bytes
        one is split into (:meth:`whole`), bytes through the halves of words (:meth:`half`)."""
        return self.back(v, self.half if bits == 8 else self.wide)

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
        """:meth:`whole` of the word whose high and low bytes are ``halves``."""
        out, seen, todo = [], set(), [halves]
        while todo:
            pair = Join(*map(self.plain, todo.pop()))
            if pair in seen:
                continue
            seen.add(pair)
            j, k = map(self.const_of, pair)
            if pair.high == High(pair.low):
                out.append(pair.low)
            elif None not in (j, k):
                out.append((j & 255) << 8 | k & 255)
            elif more := self.alike(*pair):
                todo += more
            else:
                out.append(pair)
        return out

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
        seen, todo = {}, [(v, -1)]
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
        """``(constants, signs)`` of what ``v`` may add: the constants, and of any other amount
        the sign it is added with, a signed one with both."""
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
                    signs = {1, -1}
        return ks, signs

    def update(self, cell, own, v):
        """Add to ``cell`` what storing or passing back ``v`` does to the value it had, any of
        ``own``."""
        if not isinstance(v, Join):
            self.moved(cell, v, self.forms[cell.bits], own)
            return
        cell.apart = True
        had = [x if isinstance(x, Join) else Join(High(x), x) for x in own]
        for scale, k in ((256, 0), (1, 1)):
            for x in self.ends(v[k]):
                self.moved(cell, x, self.forms[8], {j[k] for j in had}, scale)

    def moved(self, cell, v, forms, own, scale=1):
        """Add to ``cell`` what taking the value ``v`` does to any of ``own``, in
        units of ``scale``."""
        d, (terms, k) = self.defs.get(v), forms.of(v)
        if v in own:
            return
        if not terms and scale == 1 and forms.bits == cell.bits:
            cell.sets.add(k)
            return

        def mine(x):
            return not own.isdisjoint(self.ends(x, forms.bits))

        if d and d.name == "arith.xori" and mine(d.args[0]):
            if (flip := self.const_of(d.args[1])) is not None:
                cell.flips.add((flip & forms.ones) * scale)
                return
        kept = [t for t in terms if t[1] == 1 and mine(t[0])]
        if len(kept) != 1 or len(terms) == 1 and not k:
            cell.loads = True
            cell.source |= self.origins(v, own)
            return
        ways, moved = {k}, set()
        for x, n in terms - set(kept):
            if forms.bits == 8 and self.width(x) == 16 and self.within(x, SHIFTS[0], 0xFF00):
                continue
            ks, signs = self.amounts(x, forms)
            ways = {w + n * j for w in ways for j in ks}
            moved |= {s if signed(n, forms) > 0 else -s for s in signs}
            if signs:
                cell.by |= self.origins(x, own)
            cell.tests |= is_truth(self, x)
        for x in self.ends(kept[0][0], forms.bits):
            j = self.const_of(x)
            if x not in own and (j is None or moved or forms.bits < cell.bits):
                cell.loads = True
                cell.source |= self.origins(x, own)
            elif x not in own:
                cell.sets |= {j + w & forms.ones for w in ways}
        cell.rates |= moved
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
    out = {a: Cell(word=at if len(at) > 1 else ()) for a, at in loop.cells.items()}
    regs = {}
    for head, cell in out.items():
        for v in loop.passed[head]:
            for end in () if loop.start(v) else loop.ends(v, loop.width(head)):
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
        both = high is not None and {(block, terms, x) for x in (low, high)} <= stores.keys()
        if not terms or both and k == high:
            continue
        word = () if high is None else (low, high)
        cell = out.setdefault(word or (k,), Cell(word=word))
        had = reads.get((terms, k), [])
        if both:
            had = [Join(h, l) for h in reads.get((terms, high), ()) for l in had]
            for w in loop.words(stores[block, terms, high], v):
                for end in [w] if isinstance(w, Join) else loop.ends(w, 16):
                    loop.update(cell, set(had), end)
        else:
            cell.apart = bool(word)
            for end in loop.ends(v):
                loop.moved(cell, end, loop.forms[8], set(had), 256 if k == high else 1)
    for reg, made in loop.sounds():
        for k in {place[x][1] for x in made.keys() & place.keys() if place[x][0]}:
            for at in out.keys() & {(k,), (k, pairs.get(k)), (lows.get(k), k)}:
                out[at].regs.add(reg)
    return out


def analyse(text, entry, reach, prefix):
    """:func:`steps` of the loop calling ``entry`` of LLVM IR ``text``
    (:func:`llvmopt.endless`); empty where it does not flatten to one."""
    text = llvmopt.endless(text, entry, reach, prefix)
    if text is None:
        return {}, {}
    loop = _Loop(llvmopt.loops(text, prefix)[llvmopt.MAIN])
    cells = steps(loop)
    follow(cells, text, prefix)
    return cells, elements(loop)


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


def kind(cell):
    """What an array is called after its first byte ``cell``: a value moved on its way to a
    SID register after the register, else its role; ``array`` where nothing is known of it."""
    if cell is None or cell.role == "latch":
        return "array"
    regs = {REGISTERS[r - SID[0] if r >= SID[21] else (r - SID[0]) % 7] for r in cell.regs}
    if cell.role in ("sweep", "accumulator") and len(regs) == 1:
        return regs.pop()
    return KINDS.get(cell.role, cell.role)


def info(cells, arrays):
    """``info["state_moves"]``: how many state bytes and words have each role, and by address
    the role of each byte, or by its low byte's of each word, and what :class:`Cell` holds;
    the same of an element of each of ``arrays`` (:func:`elements`)."""

    def row(c, regs):
        held = {k: v for k, v in vars(c).items() if v and k != "word"} | {"regs": regs}
        if c.after:
            held["after"] = {k: sorted(v) for k, v in sorted(c.after.items())}
        if c.word:
            held["high"] = c.word[1]
        held = {k: sorted(v) if isinstance(v, set) else v for k, v in held.items() if v}
        return {"role": c.role} | held

    out = {"cells": {}, "words": {}}
    for a, c in sorted(cells.items()):
        if not c.word:
            out["cells"][a] = row(c, c.regs)
        elif a == c.word[0]:
            out["words"][a] = row(c, c.regs | cells[c.word[1]].regs)
    roles = Counter(r["role"] for rows in out.values() for r in rows.values())
    out["elements"] = {at[0]: row(c, c.regs) for at, c in sorted(arrays.items())}
    return {"roles": dict(sorted(roles.items())), **out}
