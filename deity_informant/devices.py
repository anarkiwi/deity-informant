"""Device models: what a machine's device registers answer (``docs/cgen.md``, *Devices*).

A :class:`Model` describes registers by address (mirrors are one register): a read answers a
value set over the abstract device state (:class:`State`) their writes leave; an address it
does not describe answers any byte. A set holds every value the hardware may answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Callable, NamedTuple, Optional

import numpy as np

__all__ = [
    "ALL",
    "Reg",
    "Model",
    "Named",
    "ValuePart",
    "State",
    "submasks",
    "latch",
    "write_only",
    "counter",
    "status",
    "derived",
    "bitmap",
]

#: Every byte.
ALL = frozenset(range(256))


def submasks(mask):
    """The values whose bits all lie in ``mask``, ascending."""
    values = [0]
    mask = int(mask) & 0xFF
    while mask:
        bit = mask & -mask
        values += [v | bit for v in values]
        mask ^= bit
    return values


def _latched(state, addr, mask, ones):
    """Return the fixed ones and unknown latch bits."""
    value = state.held(addr) if mask else 0
    return (ones, mask) if value is None else (ones | (value & mask), 0)


@lru_cache
def _answers(fixed, variable):
    """All distinct bytes formed by varying bits outside the fixed ones."""
    return frozenset(fixed | v for v in submasks(variable & ~fixed))


@dataclass(frozen=True)
class Reg:  # pylint: disable=too-many-instance-attributes
    """One register of ``kind``: bits ``latch`` read the value held, ``ones`` 1, ``live`` any.

    ``fold(prev, value)`` is what a write holds; ``derive(state, at)`` a derived or status set
    (``at`` None: time unknown), decided by bits ``cmask`` of ``ctrl`` alone once time is
    unknown; ``recur(state, addr)`` the sets a read eventually hits; ``ack`` a read's effect.
    """

    kind: str
    latch: int = 0
    ones: int = 0
    live: int = 0
    ack: bool = False
    fold: Optional[Callable] = None
    derive: Optional[Callable] = None
    ctrl: Optional[int] = None
    cmask: int = 0
    recur: Optional[Callable] = None

    def answers(self, state, addr, at=None):
        """The values a read of the register at ``addr`` answers in ``state`` at ``at``."""
        if self.derive is not None:
            return frozenset(self.derive(state, at))
        fixed, unknown = _latched(state, addr, self.latch, self.ones)
        return _answers(fixed, unknown | self.live)


def latch(mask=0xFF, ones=0, live=0, fold=None):
    """A register whose bits ``mask`` read the last value written."""
    return Reg("latch", latch=mask, ones=ones, live=live, fold=fold)


def write_only(live=0xFF, ones=0):
    """A register whose reads are unspecified in the bits ``live`` and 1 in ``ones``."""
    return Reg("write-only", ones=ones, live=live)


def counter(live=0xFF, mask=0, ones=0):
    """A register counting through every value of bits ``live`` (bits ``mask`` a latch):
    each value of its live bits recurs, with the latched bits it holds."""

    def recur(state, addr):
        fixed, unknown = _latched(state, addr, mask, ones)
        return [_answers(fixed | x, unknown) for x in submasks(live)]

    return Reg("counter", latch=mask, ones=ones, live=live, recur=recur)


def status(values, recur=None, ack=False, fold=None):
    """A register answering ``values(state, at)``; ``recur(state, addr)`` the sets a read
    eventually hits; ``ack``: a read changes the device; ``fold`` as :class:`Reg`'s."""
    return Reg("status", ack=ack, fold=fold, derive=values, recur=recur)


def derived(values, ctrl=None, cmask=0):
    """A register answering ``values(state, at)``, decided by bits ``cmask`` of register
    ``ctrl`` alone once time is unknown."""
    return Reg("derived", derive=values, ctrl=ctrl, cmask=cmask)


def bitmap(values):
    """``values`` as 32 bytes: bit ``v & 7`` of byte ``v >> 3`` for each ``v``."""
    bits = np.zeros(256, dtype=bool)
    bits[list(values)] = True
    return np.packbits(bits, bitorder="little").tobytes()


class ValuePart(NamedTuple):
    """Logical register and the bits supplied by one physical byte."""

    name: str
    width: int
    shift: int
    mask: int


class Named(NamedTuple):
    """Register ``name`` at an address: item ``index`` of a group whose item 0 is at ``base``,
    its items ``stride`` apart, or (``index`` None) the one register at ``base``."""

    name: str
    index: int | None
    base: int
    stride: int = 0
    selector: str = "index"
    part: ValuePart | None = None
    fields: tuple[tuple[str, int], ...] = ()
    fixed: bool = False

    @property
    def addr(self):
        """The register's address."""
        return self.base + self.stride * (self.index or 0)


def _numbered(name, number):
    head, sep, tail = name.partition("_")
    return f"{head}{number}{sep}{tail}"


class _BankState:
    """Read a bank's state at the addresses its original callbacks use."""

    def __init__(self, state, translate):
        self.state, self.translate = state, translate
        self.model = state.model

    def held(self, addr):
        return self.state.held(self.translate(addr))

    def last(self, addr):
        return self.state.last(self.translate(addr))

    def since(self, addr, at):
        return self.state.since(self.translate(addr), at)

    def read(self, addr, at=None):
        return self.state.read(self.translate(addr), at)

    def recur(self, addr):
        return self.state.recur(self.translate(addr))


def _bank_reg(model, source, addresses):
    """Rebase dependencies while callbacks retain the primary bank's address space."""
    reg = model.regs[source]
    if reg.derive is None and reg.recur is None:
        return reg

    def translate(addr):
        canonical = model.canon(addr)
        return addresses.get(canonical, canonical)

    def derive(state, at):
        return reg.derive(_BankState(state, translate), at)

    def recur(state, _addr):
        return reg.recur(_BankState(state, translate), source)

    return replace(
        reg,
        ctrl=translate(reg.ctrl) if reg.ctrl is not None else None,
        derive=derive if reg.derive else None,
        recur=recur if reg.recur else None,
    )


@dataclass(frozen=True)
class Model:
    """A machine's devices: ``regs`` by canonical address, ``mirrors`` ``[(lo, hi, size)]``
    (``a`` in ``[lo, hi)`` is ``lo + (a - lo) % size``), ``elapsed(n)`` the ``(lo, hi)``
    machine cycles of ``n`` CPU cycles between two accesses (DMA stalls), ``names(addr)`` the
    register named at ``addr`` (:class:`Named`, or None; no names: None)."""

    regs: dict
    mirrors: tuple = ()
    elapsed: Callable = field(default=lambda n: (n, n))
    names: Callable | None = None

    #: Explicit copies (primary, size, extra), in device declaration order.
    extra_banks: tuple[tuple[int, int, int], ...] = ()

    def with_banks(self, primary, size, extras):
        """Copy a canonical register bank to independent bases in declaration order.

        Explicit addresses take precedence over mirrors. The primary keeps its names
        and additional banks number the first name component from two.
        """
        banks = tuple((primary, size, extra) for extra in extras)
        if not banks:
            return self
        if size <= 0 or primary < 0 or primary + size > 0x10000:
            raise ValueError("invalid primary bank")
        source = range(primary, primary + size)
        if any(self.canon(a) != a for a in source):
            raise ValueError("primary bank contains a mirror")
        occupied = set(self.regs).union(source)
        for _, width, start in self.extra_banks:
            occupied.update(range(start, start + width))
        first = 2 + sum(p == primary for p, _, _ in self.extra_banks)
        regs, names = self.regs.copy(), {}
        regs.update((a, _bank_reg(self, a, {})) for a in source if a in self.regs)
        for number, (_, _, extra) in enumerate(banks, first):
            if extra < 0 or extra + size > 0x10000:
                raise ValueError("invalid extra bank")
            addresses = {a: extra + a - primary for a in source}
            if not occupied.isdisjoint(addresses.values()):
                raise ValueError("overlapping device banks")
            occupied.update(addresses.values())
            for a, target in addresses.items():
                if a in self.regs:
                    regs[target] = _bank_reg(self, a, addresses)
                if self.names:
                    member = self.names(a)
                    names[target] = None
                    if member is not None and member.addr == a:
                        part = member.part
                        if part:
                            part = part._replace(name=_numbered(part.name, number))
                        names[target] = member._replace(
                            name=_numbered(member.name, number),
                            base=member.base + extra - primary,
                            part=part,
                            fields=tuple((_numbered(n, number), m) for n, m in member.fields),
                        )

        def named(addr):
            return names[addr] if addr in names else self.names(addr)

        return replace(
            self,
            regs=regs,
            names=named if self.names else None,
            extra_banks=self.extra_banks + banks,
        )

    def canon(self, addr):
        """The canonical address of ``addr``."""
        for _, width, extra in self.extra_banks:
            if extra <= addr < extra + width:
                return addr
        for lo, hi, size in self.mirrors:
            if lo <= addr < hi:
                return lo + (addr - lo) % size
        return addr

    def reg(self, addr):
        """The register at ``addr``, or None."""
        return self.regs.get(self.canon(addr))

    def _canonical_addresses(self, volatile):
        out = {}
        for lo, hi in volatile:
            for a in range(lo, min(hi, 0x10000)):
                c = self.canon(a)
                if self.regs.get(c) is not None:
                    out[a] = c
        return out

    def described(self, volatile):
        """Registers by described address in the volatile ranges."""
        return {a: self.regs[c] for a, c in self._canonical_addresses(volatile).items()}

    def sensitive(self, volatile):
        """The addresses in ``volatile`` whose read changes the device, ascending."""
        return sorted(a for a, r in self.described(volatile).items() if r.ack)

    def lower(self, volatile):
        """``(regs, addrs)`` for the native lifter: ``regs`` ``[(canon, latch, ones, live,
        ctrl, cmask, sets)]`` with ``sets`` bitmaps per value of bits ``cmask`` of ``ctrl``
        (ascending; -1: none, one set), none for a latch; ``addrs`` ``[(addr, canon)]``."""
        described = self._canonical_addresses(volatile)
        addrs = sorted(described.items())
        regs = []
        for c in sorted(set(described.values())):
            r, sets = self.regs[c], []
            if r.derive is not None:
                for v in submasks(r.cmask) if r.ctrl is not None else [None]:
                    st = State(self)
                    if v is not None:
                        st.write(r.ctrl, v, None)
                    sets.append(bitmap(r.answers(st, c)))
            elif not r.latch:
                sets.append(bitmap(r.answers(State(self), c)))
            ctrl = -1 if r.ctrl is None else self.canon(r.ctrl)
            regs.append((c, r.latch, r.ones, r.live, ctrl, r.cmask, sets))
        return regs, addrs


class State:
    """The abstract state of a model's devices: per canonical register the value its writes
    hold (None unknown), the one before the last write and that write's cycle (None after a
    wait of unknown length, :meth:`wait`)."""

    def __init__(self, model):
        self.model = model
        self.vals, self.prev, self.when = {}, {}, {}

    def held(self, addr):
        """The value register ``addr``'s writes hold, or None."""
        return self.vals.get(self.model.canon(addr))

    def last(self, addr):
        """``(value, previous value, cycle)`` of register ``addr``'s last write, or None."""
        c = self.model.canon(addr)
        if c not in self.vals:
            return None
        return self.vals[c], self.prev.get(c), self.when.get(c)

    def write(self, addr, value, at):
        """A write of ``value`` to ``addr`` at cycle ``at``."""
        c = self.model.canon(addr)
        r = self.model.regs.get(c)
        old = self.vals.get(c)
        self.prev[c] = old
        self.vals[c] = value if r is None or r.fold is None else r.fold(old, value)
        self.when[c] = at

    def wait(self):
        """A wait of unknown length: the times of the writes so far are unknown."""
        self.when = dict.fromkeys(self.when)

    def since(self, addr, at):
        """The machine cycles ``(lo, hi)`` from register ``addr``'s last write to CPU cycle
        ``at``, or None where either time is unknown."""
        w = self.last(addr)
        if w is None or w[2] is None or at is None:
            return None
        return self.model.elapsed(at - w[2])

    def read(self, addr, at=None):
        """The values a read of ``addr`` at ``at`` answers, or None where undescribed."""
        r = self.model.reg(addr)
        return None if r is None else r.answers(self, addr, at)

    def recur(self, addr):
        """The value sets a read of ``addr`` eventually hits (none where undescribed)."""
        r = self.model.reg(addr)
        return [] if r is None or r.recur is None else r.recur(self, addr)
