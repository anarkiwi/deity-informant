"""The native lifter's rows of a machine's read model (``docs/wholeprog.md``, *Devices*)."""

import numpy as np
from retrochipmap.reads import State, submasks

__all__ = ["bitmap", "lower"]


def bitmap(values):
    """``values`` as 32 bytes: bit ``v & 7`` of byte ``v >> 3`` for each ``v``."""
    bits = np.zeros(256, dtype=bool)
    bits[list(values)] = True
    return np.packbits(bits, bitorder="little").tobytes()


def lower(model, volatile):
    """``(regs, addrs)`` of a :class:`retrochipmap.Model` for the native lifter: ``regs``
    ``[(canon, latch, ones, live, ctrl, cmask, sets)]`` with ``sets`` bitmaps per value of bits
    ``cmask`` of ``ctrl`` (ascending; -1: none, one set), none for a latch; ``addrs``
    ``[(addr, canon)]``."""
    addresses = model.addresses(volatile)
    regs = []
    for c in sorted(set(addresses.values())):
        r, sets = model.regs[c], []
        if r.derive is not None:
            for v in submasks(r.cmask) if r.ctrl is not None else [None]:
                st = State(model)
                if v is not None:
                    st.write(r.ctrl, v, None)
                sets.append(bitmap(r.answers(st, c)))
        elif not r.latch:
            sets.append(bitmap(r.answers(State(model), c)))
        ctrl = -1 if r.ctrl is None else model.canon(r.ctrl)
        regs.append((c, r.latch, r.ones, r.live, ctrl, r.cmask, sets))
    return regs, sorted(addresses.items())
