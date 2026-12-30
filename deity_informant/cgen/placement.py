"""Resolve a lifted bus operation to a partition of machine storage."""

from .func import held_runs, indexed_base, is_write


class Placement:
    """Storage decisions shared by logical views and memory lowering."""

    def __init__(self, mod, f):
        self.mod = mod
        self.f = f

    def decide(self, o, iv, per):
        """How access ``o`` (address interval ``iv``, per copy ``per``) reaches memory:
        ``("region", k)``, ``("held", j)``, ``("io",)``,
        ``("code",)``, ``("set", regions, spans)`` (a pointer access with an address set over
        several, or into one region of the data block), ``("block", regions, spans)`` (into a
        data block of several, through its reader or writer) or ``("any",)``
        (``rd``/``wr``)."""
        if id(o) in self.f.promoted:
            return ("var",)
        if self.mod.below is not None and o.name == "func.call":
            # A device's address may be that of a region: only the helpers tell the device.
            kind, _, runs = self.mod.extent(self.f, o, iv, per, proven=True)
            return ("io",) if kind == "io" and not runs else ("any",)
        # An access through a per-copy pointer (:meth:`Func.kpointers`) lies in its array.
        if (place := self.f.kptrs.get(self.f.split(self.f.address(o))[1])) is not None:
            return place
        mod, mem, store = self.mod, self.mod.mem, is_write(o)
        kind, _, runs = mod.extent(self.f, o, iv, per, proven=True)
        if kind == "io" and not runs:
            return ("io",)
        if kind == "block" and mod.arrayed(runs):
            if (b := mem.block_of(runs[0][0], runs[-1][1])) is not None:
                return ("barray", b)
        run = self.f.wide.get(id(o))
        if run is not None and (j := mem.held_span(*run, wide=True)) is not None:
            return ("checked", "held", j)
        # The bytes proven to hold every address it takes, and how several regions of them
        # print: its data block's, its view's, the runs', the lift's, its instruction's.
        got, lift = mod.proven_set(self.f, o), per or [iv] if kind == "io" else runs
        aset = [(a, b - 1) for a, b in mod.addr_set(self.f, o)]
        for at, several in (
            (runs if kind == "block" else None, "block"),
            (self.view_run(o, got), None),
            (held_runs(got or ()), "block"),
            (lift, None),
            (aset, "set" if self.pointer(o) else None),
        ):
            if at and (how := mod.holder(at, store, several)) is not None:
                return how
        if mem.is_code(*iv):
            return ("code",)
        # Runs reading a device past the array are valid: only the helper reads both.
        apart = store or mod.reads_device(self.f, o)
        found = None if apart else mem.bounded(*iv)
        return ("any",) if found is None else ("bounded", *found)

    def view_run(self, o, got):
        """The one run indexed access ``o`` (:func:`indexed_base`) may reach from its base by
        its index's interval and the proven addresses ``got``: the code decides it, the facts
        only refuse it; None where it has no such base or wraps."""
        c = indexed_base(self.f, o) if self.mod.proof is not None else None
        if c is None:
            return None
        lo, hi = c, c + self.f.iv(self.f.split(self.f.address(o))[1])[1]
        if got:
            lo, hi = min(lo, got[0]), max(hi, got[-1])
        return [(lo, hi)] if hi <= 0xFFFF else None

    def pointer(self, o):
        """Whether access ``o``'s address is a constant plus a value no byte extends: a
        pointer, not an indexed constant base."""
        rest = self.f.split(self.f.address(o))[1]
        return rest is not None and self.f.pointed(rest)
