"""The processor's flags in one form: before LLVM sees the functions, and as the C tests them.

The lift keeps a flag as a byte that is 0 or 1 and tests, inverts and subtracts it as one. Here
each is the ``i1`` it was made as wherever it is tested, inverted by ``xori``, and a branch
decides on the flag itself, so that LLVM knows on either side what it is. LLVM leaves a test of
one bit as whichever compare it holds canonical, one below the top as a shifted byte's sign;
:func:`bits` makes each one of that bit once it is done.
"""

from __future__ import annotations

import numpy as np

from .mlir import Op

EQ, NE = 0, 1
#: The attribute of a branch whose sides are the other way round than the machine code's.
SWAPPED = "cgen.swapped"


class _Flags:
    """The operations of one function read as what they do to flags."""

    def __init__(self, f):
        self.f, self.new, self.site, self.count = f, [], None, 0

    def make(self, name, args, t, props=""):
        """The result of a new operation before the one being read."""
        self.count += 1
        res, f = f"%f{self.count}", self.f
        types = (tuple(f.types[a] for a in args), (t,))
        op = Op(name, [res], list(args), props, [], types, parent=self.site.parent)
        op.pc, op.loc, op.where = self.site.pc, self.site.loc, self.site.where
        f.defs[res], f.types[res] = op, t
        self.new.append(op)
        return res

    def const(self, value):
        return self.make("arith.constant", [], "i8", f"value = {value} : i8")

    def held(self, v):
        """The ``i1`` that byte ``v``, a flag, holds."""
        d = self.f.defining(v, "arith.extui")
        return d.args[0] if d else self.make("arith.trunci", [v], "i1")

    def turn(self, o, name, args, props=""):
        """Make ``o`` operation ``name`` of ``args``, its result kept."""
        o.name, o.args, o.props, o.attrs = name, list(args), props, ""
        o.types = (tuple(self.f.types[a] for a in args), o.types[1])

    def flag(self, o):
        """``(byte, inverted)`` of the flag ``o`` tests against zero or takes from one."""
        kinds = {"arith.cmpi": 0, "arith.subi": 1}
        if o.name not in kinds or self.f.types[o.args[0]] != "i8":
            return None
        k = [self.f.const_of(a) for a in o.args]
        at = 1 if o.name == "arith.cmpi" else 0
        if k[at] != kinds[o.name] or not self.f.is_flag(o.args[1 - at], set()):
            return None
        test = o.int_prop("predicate") if o.name == "arith.cmpi" else EQ
        return (o.args[1 - at], test == EQ) if test in (EQ, NE) else None

    def bit(self, o):
        """``(byte, n)`` of the byte whose bit ``n`` alone ``o`` widens a test of."""
        test = self.f.defining(o.args[0], "arith.cmpi") if o.name == "arith.extui" else None
        if test is None or test.int_prop("predicate") != NE or self.f.const_of(test.args[1]) != 0:
            return None
        mask = self.f.defining(test.args[0], "arith.andi")
        for x, k in (mask.args, mask.args[::-1]) if mask else ():
            n = (self.f.const_of(k) or 0) & 255
            if self.f.types[x] == o.types[1][0] == "i8" and n.bit_count() == 1:
                return x, n.bit_length() - 1
        return None

    def plain(self, o):
        """Make ``o``, where it tests or inverts a flag, the flag or its ``xori``."""
        if got := self.flag(o):
            bit, wide = self.held(got[0]), o.types[1][0] != "i1"
            if got[1]:
                true = self.make("arith.constant", [], "i1", "value = true")
                bit = self.make("arith.xori", [bit, true], "i1")
            self.turn(o, "arith.extui" if wide else "arith.ori", [bit] if wide else [bit, bit])

    def shifted(self, o):
        """Make ``o``, where it is one bit of a byte, that byte shifted and masked."""
        if got := self.bit(o):
            x, n = got
            if 0 < n < 7:
                x = self.make("arith.shrui", [x, self.const(n)], "i8")
            last = ("arith.shrui", 7) if n == 7 else ("arith.andi", 1)
            self.turn(o, last[0], [x, self.const(last[1])])

    def near(self, o):
        """Widen in its own block each flag ``o`` reads as a byte widened in another: past a
        branch on the flag the byte is then known too."""
        for i, a in enumerate(o.args):
            d = self.f.defining(a, "arith.extui")
            if d and d.parent is not o.parent and self.f.types[d.args[0]] == "i1":
                o.args[i] = self.make("arith.extui", d.args, self.f.types[a])

    def read(self, v):
        """The byte a test of ``v`` is one of: ``v``, or what it is made of by constants alone,
        the same in every copy, where nothing but tests read ``v``."""
        while (d := self.f.defs.get(v)) and d.name[:6] == "arith." and d.name != "arith.kfam":
            made = [a for a in d.args if self.f.const_of(a) is None]
            if len(made) != 1 or self.f.types[v] == "i8" and not self.only_tested(v):
                break
            v = made[0]
        return v

    def only_tested(self, v):
        """Whether nothing but compares read ``v``, itself or masked."""
        masks = ("arith.andi", "arith.extui")
        return all(
            u.name == "arith.cmpi" or u.name in masks and self.only_tested(u.res[0])
            for u in self.f.users.get(v, ())
        )

    def single(self, o):
        """``(byte, mask, set)`` where compare ``o`` is whether bit ``mask`` of a byte is ``set``,
        decided over all the values the byte takes. A compare of the byte itself is its sign's
        or a bound, and a sum's sign no bit of a byte but where a count passed zero."""
        if o.name != "arith.cmpi" or self.f.const_of(o.args[1]) is None:
            return None
        x = self.read(o.args[0])
        if x == o.args[0] or self.f.types.get(x) != "i8":
            return None
        if self.f.defining(x, "arith.addi", "arith.subi"):
            return None
        lo, hi = self.f.iv(x)
        at = np.arange(lo, hi + 1)
        holds = self.f.values(o.res[0], {x: at})
        for n in range(8) if holds is not None else ():
            bit = at >> n & 1
            if bit.any() and not bit.all() and ((holds == bit).all() or (holds != bit).all()):
                return x, 1 << n, bool(holds[bit.argmax()])
        return None

    def tested(self, o):
        """Make ``o``, where it tests one bit of a byte (:meth:`single`), that byte masked."""
        got = self.single(o)
        done = self.f.defining(o.args[0], "arith.andi") if got else None
        if got and not (done and done.args[0] == got[0] and self.f.const_of(o.args[1]) == 0):
            x, mask, on = got
            low = self.make("arith.andi", [x, self.const(mask)], "i8")
            props = f"predicate = {NE if on else EQ} : i64"
            self.turn(o, "arith.cmpi", [low, self.const(0)], props)

    def branch(self, o):
        """Make branch ``o`` on an inverted flag one on the flag, its sides swapped."""
        swapped = False
        while (d := self.f.defining(o.args[0], "arith.xori", "arith.ori")) is not None:
            a, b = d.args
            if d.name == "arith.ori" and a == b:
                o.args[0] = a
            elif d.name == "arith.xori" and self.f.const_of(b) in (1, -1):
                (_, yes, _), (_, no, _) = o.edges()
                o.args = [a, *(o.args[i] for i in (*no, *yes))]
                o.succs = o.succs[::-1]
                sizes = f"array<i32: 1, {len(no)}, {len(yes)}>"
                swapped = not swapped
                o.attrs = SWAPPED if swapped else ""
                o.props = ", ".join(filter(None, (f"operandSegmentSizes = {sizes}", o.attrs)))
                o.types = (tuple(self.f.types[x] for x in o.args), ())
            else:
                return


def _rewrite(f, *reads):
    """Rewrite each operation of ``f`` by each of the readers of :class:`_Flags` ``reads``."""
    flags = _Flags(f)
    for read in reads:
        for block in f.blocks:
            ops = []
            for o in block.ops:
                flags.site, flags.new = o, []
                read(flags, o)
                ops += [*flags.new, o]
            block.ops = ops
    return flags


def settle(f):
    """Put the flags of ``f`` in their one form."""
    flags = _rewrite(f, _Flags.plain, _Flags.shifted, _Flags.near)
    for block in f.blocks:
        if block.ops[-1].name == "cf.cond_br":
            flags.branch(block.ops[-1])
    f.reindex()


def bits(f):
    """Make each compare of ``f`` that tests one bit of a byte a test of that byte's bit."""
    _rewrite(f, _Flags.tested)
    f.reindex()
