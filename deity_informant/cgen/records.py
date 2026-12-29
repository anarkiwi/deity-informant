"""The number of the record a byte offset selects, passed beside the offset.

An argument of a block or of a private function that takes evenly spaced values, however they
are passed on, counts records: its value is ``first + step * number``. :meth:`Records.number`
adds the number as an argument of its own. Once the accesses go by the number, an offset
nothing else needs is a dead value (:mod:`unused`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from math import gcd
from os.path import commonprefix

import numpy as np
from networkx.utils import UnionFind

from .func import Unknown
from .mlir import Op

#: The place in the register file of a parameter that is no register.
NOWHERE = 1 << 16


@dataclass(frozen=True)
class Spaced:
    """An argument that is ``first`` more than a multiple of ``step``, modulo 256.

    ``values``: the ascending ones it takes, ``step`` apart, or None where a loop's end does
    not bound them (the step is then odd, so each still has one number). ``sources``: per
    source ``(argument, offset)``, what it passes being that much more than the argument
    (None: than 0)."""

    first: int
    step: int
    values: np.ndarray | None
    sources: tuple


class Records:
    """The evenly spaced arguments of the functions of module ``mod``.

    An index ``(w, base, k, unit)`` is the number ``(w - base) / k`` of the record byte ``w``
    selects, whose multiples by ``unit`` are whole for every value of ``w``."""

    def __init__(self, mod):
        self.mod, self.found, self.numbers, self.made = mod, {}, {}, {}
        #: The arguments passing one record's place on, and the names of the registers taken
        #: by it: ``{(function, argument): names}``.
        self.same, self.registers = UnionFind(), {}
        #: The evenly spaced arguments that pass one offset on, and those a routine takes.
        self.passed, self.taken = UnionFind(), set()

    def sources(self, f, v):
        """``[(function, op, operand, case)]`` of what passes argument ``v`` of ``f`` a value,
        or none where not all are known."""
        params = [a for a, _ in f.blocks[0].args]
        if v in params:
            i = params.index(v)
            return [(g, o, i, None) for g, o in self.mod.sites[f.name]] if f.private else []
        return [(f, o, i, case) for o, i, case in f.arg_src.get(v, ())]

    def spaced(self, f, v):
        """The :class:`Spaced` of byte argument ``v`` of ``f``, or None."""
        key = f.name, v
        if key not in self.found:
            self.found[key] = None
            if v not in f.defs and f.types.get(v) == "i8":
                self.found[key] = self._spaced(f, v)
        return self.found[key]

    def _spaced(self, f, v):
        seen, sources, back, firsts, steps = np.zeros(0x100, dtype=bool), [], [], [], []
        home, bounded = f.arg_block[v], True
        for g, o, i, case in self.sources(f, v):
            u, k = self._offset(g, o.args[i])
            own = (g.name, u) == (f.name, v)
            loop = o.name != "func.call" and f.dominates(home.name, o.parent.name)
            if loop:
                back.append((o, i, case))
                if not own:
                    return None
            if u is None:
                seen[k] = True
                firsts.append(k)
            elif own:
                steps.append(k)
                bounded &= loop or not k
            elif (got := self.spaced(g, u)) is None:
                return None
            else:
                firsts.append(got.first + k)
                steps.append(got.step)
                bounded &= got.values is not None and 0 <= got.values[0] + k
                bounded &= got.values is not None and got.values[-1] + k <= 0xFF
                if bounded:
                    seen[got.values + k] = True
            if u is not None:
                self.passed.union((f.name, v), (g.name, u))
            if f.arg_block[v] is f.blocks[0]:
                self.taken.add((f.name, v))
            sources.append((u, k))
        if not firsts:
            return None
        vals = np.flatnonzero(seen) if bounded else None
        if bounded and back:
            vals = f.closure(v, back, seen)
        if vals is not None and len(vals) > 1 and len(gaps := set(np.diff(vals).tolist())) == 1:
            step, span = gaps.pop(), int(vals[-1] - vals[0])
            if all(k % step == 0 and span < 0x100 - abs(k) for u, k in sources if u == v):
                return Spaced(int(vals[0]), step, vals, tuple(sources))
        first = min(firsts)
        step = gcd(*steps, *(x - first for x in firsts))
        if (bounded and not back) or step < 3 or not step % 2:
            return None
        return Spaced(first, step, None, tuple(sources))

    @staticmethod
    def _offset(f, u):
        """``(argument, k)`` of byte ``u``: the value it is ``k`` more than, None of one
        value."""
        if f.iv(u)[0] == f.iv(u)[1]:
            return None, f.iv(u)[0]
        d = f.defining(u, "arith.addi", "arith.subi")
        k = f.const_of(d.args[1]) if d else None
        if k is None:
            return u, 0
        k = (k if d.name == "arith.addi" else -k) & 0xFF
        return d.args[0], k - (0x100 if k & 0x80 else 0)

    def access(self, f, o):
        """``(addresses, index)`` of access ``o`` of ``f`` at a constant plus a byte: an address
        for each value of the evenly spaced argument the byte is a constant more than, else
        the ascending ones the lift finds it takes, evenly spaced, where the byte has a
        number of that spacing (:meth:`index`); else None."""
        if (cw := f.byte_index(o)) is None:
            return None
        (c, w), top = cw, (1 << f.width(f.address(o))) - 1
        v, k = self._offset(f, w)
        got = None if v is None else self.spaced(f, v)
        if got is not None and got.values is not None:
            addrs = ((c + ((got.values + k) & 0xFF)) & top).tolist()
            return addrs, (w, got.first + k, got.step, 1)
        if o.name == "func.call" or o.pc in self.mod.copy_pcs.get(f.name, {}):
            return None
        runs = self.mod.fx(f.name).addr_sets.get((o.pc, o.name == "memref.store"))
        addrs = sorted({a for lo, hi in runs or () for a in range(lo, hi)})
        steps = set(np.diff(addrs).tolist())
        if len(steps) != 1 or not 0 <= addrs[0] - c <= addrs[-1] - c <= 0xFF or addrs[-1] > top:
            return None
        index = self.index(f, w, addrs[0] - c, steps.pop())
        return None if index is None else (addrs, index)

    def index(self, f, w, base, k, proven=False):
        """The index ``(w - base) / k`` of byte ``w`` where that is a number of the evenly
        spaced argument it is a constant more than, or its bits above some never set, or
        ``proven`` whole by the facts (what does not go into it is then divided); else None."""
        if proven or self._shift(f, w, base, k):
            return w, base, k, 1
        v = self.argument(f, (w, base, k, 1))
        return None if v is None else (w, base, k, k // self.spaced(f, v).step)

    @staticmethod
    def _shift(f, w, base, k):
        """The bits of byte ``w`` below ``k`` where it sets none, ``base`` a multiple; else 0."""
        shift = k.bit_length() - 1
        return shift if k == 1 << shift and not base % k and _zeros(f, w) >= shift else 0

    def argument(self, f, index):
        """The evenly spaced argument ``index`` goes by, or None."""
        w, base, k, _ = index
        v, off = self._offset(f, w)
        got = None if v is None else self.spaced(f, v)
        by = got is not None and not k % got.step and not (got.first + off - base) % got.step
        return v if by else None

    def offset(self, f, index):
        """The offset ``index`` goes by, one for all the arguments passing it on, or None
        where no routine takes it: known once every index is read (:meth:`argument`)."""
        v = None if index is None else self.argument(f, index)
        at = None if v is None else self.passed[f.name, v]
        return at if at in {self.passed[t] for t in self.taken} else None

    def number(self, f, index, first=0, gap=1):
        """The value ``first + gap * (w - base) / k`` of ``index``, ``gap`` a multiple of its
        unit."""
        w, base, k, _ = index
        if k == 1:
            return self._line(f, w, gap, first - base * gap)
        if (v := self.argument(f, index)) is None:
            if shift := self._shift(f, w, base, k):
                return self._line(f, self._above(f, w, shift), gap, first - base // k * gap)
            return self._line(f, self._divided(f, w, -base, k), gap, first)
        got = self.spaced(f, v)
        low, unit = got.first + self._offset(f, w)[1] - base, k // got.step
        if gap == k:
            return self._line(f, v, 1, first + low - got.first)
        n, low = self._number(f, v), low // got.step
        if gap % unit:
            return self._line(f, self._divided(f, n, low, unit), gap, first)
        return self._line(f, n, gap // unit, first + gap // unit * low)

    def _divided(self, f, v, low, k):
        """``(v + low) / k``."""
        return self._after(f, v, [("arith.addi", low)] * (low != 0) + [("arith.divui", k)])

    def _above(self, f, w, shift):
        """The bits of byte ``w`` from ``shift`` up, those below it zero."""
        d = f.defining(w, "arith.shli", "arith.addi")
        by = None if d is None else 1 if d.args[0] == d.args[1] else f.const_of(d.args[1])
        if by == shift and (d.name == "arith.shli" or d.args[0] == d.args[1]):
            if f.iv(d.args[0])[1] << shift <= 0xFF:
                return d.args[0]
        return self._after(f, w, [("arith.shrui", shift)])

    def _number(self, f, v):
        """The argument added beside ``v`` holding its place among its values."""
        key = f.name, v
        if key in self.numbers:
            return self.numbers[key]
        self.numbers[key] = e = f"%e{len(self.numbers)}"
        got, sources, home = self.spaced(f, v), self.sources(f, v), f.arg_block[v]
        if home is f.blocks[0]:
            f.takes.append(NOWHERE + len(self.numbers))
            f.op.props = re.sub(
                r"function_type = \((.*?)\)",
                lambda m: f"function_type = ({m[1]}{', ' if m[1] else ''}i8)",
                f.op.props,
                count=1,
            )
        home.args.append((e, "i8"))
        f.types[e], f.arg_block[e] = "i8", home
        for (g, o, _, case), (u, k) in zip(sources, got.sources):
            if u is None:
                x = self._after(g, None, [("arith.constant", (k - got.first) // got.step)])
            else:
                self.same.union(key, (g.name, u))
                own = self.spaced(g, u)
                first = (own.first + k - got.first) // got.step
                x = self._line(g, self._number(g, u), own.step // got.step, first)
            g.pass_arg(o, case, x)
        if home is not f.blocks[0]:
            f.arg_src[e] = [
                (o, idx[-1], case)
                for o in {id(o): o for _, o, _, _ in sources}.values()
                for succ, idx, case in o.edges()
                if succ == home.name
            ]
        return e

    def _line(self, f, v, times, k):
        """``v * times + k`` (bytes)."""
        steps = [("arith.muli", times)] * (times != 1) + [("arith.addi", k & 0xFF)] * bool(k & 0xFF)
        return self._after(f, v, steps) if steps else v

    def _after(self, f, v, steps):
        """The value of ``steps`` (``(operation, constant)``, each of the one before, the first
        of ``v``, None for no value), computed once, where ``v`` is made."""
        key = f.name, v, *steps
        if key in self.made:
            return self.made[key]
        blk = f.blocks[0] if v is None else f.arg_block.get(v) or f.where[id(f.defs[v])][0]
        at, ops = 1 + f.where[id(f.defs[v])][1] if v in f.defs else 0, []

        def add(name, args, props=""):
            res = f"%er{len(f.types)}"
            f.types[res] = "i8"
            ops.append(Op(name, [res], args, props, [], (("i8",) * len(args), ("i8",))))
            return res

        for name, k in steps:
            c = add("arith.constant", [], f"value = {k & 0xFF} : i8")
            v = c if name == "arith.constant" else add(name, [v, c])
        f.insert(blk, ops, at)
        self.made[key] = v
        return v

    def register(self, f, o, names):
        """Address I/O call ``o`` of ``f`` by the number of the group of registers it takes
        (``names``) where its offset is a record's too."""
        got = None if names is None else self.access(f, o)
        if got is None or (f.name, v := self.argument(f, got[1])) not in self.numbers:
            return
        (first, *_), step, reg = got[0], got[1][2], names(got[0][0])
        if reg is None or reg.index is None or reg.stride != step:
            return
        self.registers.setdefault((f.name, v), set()).add(reg.name)
        blk, at = f.where[id(o)]
        made = []

        def add(name, t, args, props=""):
            res = f"%er{len(f.types)}"
            types = tuple(f.types[a] for a in args), (t,)
            made.append(Op(name, [res], args, props, [], types, parent=blk, pc=o.pc))
            f.types[res], f.defs[res] = t, made[-1]
            return res

        k = add("arith.constant", "i8", [], f"value = {step} : i8")
        by = add("arith.muli", "i8", [self.number(f, got[1]), k])
        base = add("arith.constant", "i16", [], f"value = {first} : i16")
        o.args[0] = add("arith.addi", "i16", [add("arith.extui", "i16", [by]), base])
        blk.ops[at:at] = made
        for j, y in enumerate(blk.ops):
            f.where[id(y)] = (blk, j)

    def families(self, taken):
        """What to call each field of ``taken`` (``{name: {(function, argument)}}``, the
        arguments its records go by) whose place is one group of registers' too: the group's
        name before its registers' own, and the field's."""
        tags = {}
        for key, names in self.registers.items():
            tags.setdefault(self.same[key], set()).update(names)
        out = {}
        for name, keys in taken.items():
            stems = {
                commonprefix(sorted(tags[r])).rpartition("_")[0].lower()
                for r in {self.same[k] for k in keys} & tags.keys()
            } - {""}
            if len(stems) == 1:
                out[name] = f"{stems.pop()}_state{name[1:]}"
        return out

    def info(self):
        """``{place: record}`` of the parameters given a number beside them, by the number's
        place in :attr:`Func.takes`: the offset's place, its values, their stride and the
        registers the number takes."""
        out = {}
        for n, (name, v) in enumerate(self.numbers, 1):
            f, got = self.mod.by_name[name], self.found[name, v]
            params = [a for a, _ in f.blocks[0].args]
            if v in params:
                out[NOWHERE + n] = {
                    "offset": f.takes[params.index(v)],
                    "stride": got.step,
                    "inputs": [] if got.values is None else got.values.tolist(),
                    "registers": sorted(self.registers.get((name, v), ())),
                }
        return out


def register_index(f, o, rest, step):
    """Return selector, sign and bias for a byte offset in units of register stride.

    Check every reachable selector of an immutable table or instance family.
    A wrapped byte product need not identify the same register as its factors.
    """
    ext = f.defining(rest, "arith.extui")
    if not ext or f.width(v := ext.args[0]) != 8 or step <= 0:
        return None
    block = f.where[id(o)][0].name
    if d := f.defining(v, "arith.muli"):
        w, k = d.args
        if f.const_of(k) == step and f.iv_at(w, block)[1] * step < 256:
            return w, 1, 0
        return None
    # A byte-offset table avoids a software stride multiply on compact targets.
    if f.mod.compact:
        return None
    if v in f.ktabs:
        w, domain = f.kparam, f.kvals
        offsets = f.ktabs[v][domain]
    elif (d := f.defining(v, "memref.load")) and (index := f.byte_index(d)):
        w = index[1]
        lo, hi = f.iv_at(w, block)
        domain = np.arange(lo, hi + 1)
        try:
            offsets = f.evaluate(v, {w: domain}, {}, True)
        except Unknown:
            return None
    else:
        return None
    if len(domain) and not np.any(offsets % step):
        for sign in (1, -1):
            bias = offsets.astype(np.int64) // step - sign * domain.astype(np.int64)
            if np.all(bias == bias[0]):
                return w, sign, int(bias[0])
    return None


def rows(name, takes, names, info):
    """The provenance of the numbers function ``name`` takes, its parameters at the places
    ``takes`` named ``names`` (:meth:`Records.info`); ``raw``: the offset is passed too."""
    return [
        {
            "function": name,
            "parameter": i,
            "index": names[i],
            "raw": info[at]["offset"] in takes,
            **{k: info[at][k] for k in ("stride", "inputs", "registers")},
        }
        for i, at in enumerate(takes)
        if at in info
    ]


def _zeros(f, v):
    """How many of the low bits of byte ``v`` its operations never set."""
    if (k := f.const_of(v)) is not None:
        return 8 if not k & 0xFF else (k & -k).bit_length() - 1
    d = f.defining(v, "arith.shli", "arith.addi", "arith.andi", "arith.ori")
    if d is None:
        return 0
    a, b = d.args
    if d.name == "arith.shli":
        return min(8, _zeros(f, a) + (f.const_of(b) or 0))
    both = _zeros(f, a), _zeros(f, b)
    return max(both) if d.name == "arith.andi" else min(both) + (a == b and d.name == "arith.addi")
