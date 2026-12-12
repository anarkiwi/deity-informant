"""Start states and run facts for the C generator: a prologue entry run once per value of ``A``
gives the start states, and an entry called again and again is proven from each by a jennings
certificate or, from a code state, observed (docs/certified.md)."""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from jennings.coverage import certificate as V
from jennings.coverage import components as C
from jennings.coverage import facts as F
from jennings.coverage.facts import LIMIT, MAX_CYCLES, TAINT
from jennings.devices.mpu6502 import NativeMPU
from jennings.memory import NativeMemory
from tqdm import tqdm

from . import initruns, masks, wholeprog
from .cgen.facts import Facts, union

__all__ = [
    "ASSUMED",
    "CODE_CALLS",
    "Unproven",
    "certify",
    "main",
    "observe",
    "proven",
    "starts",
    "write_states",
]

#: Calls observed from a code state given no count of its own.
CODE_CALLS = 256
#: What a certified fact rests on, beside the check itself.
ASSUMED = (
    "the native 6502 core is the machine and its flow tables name every input of each output",
    "an entry but init has no input: it loads no volatile address, and no excluded location "
    "carries state",
    "the host calls each entry but init with A = 0 only",
    "each start state is the one init leaves on the machine for its A",
    "the reference interpreter is the machine where its calls leave the native core's memory",
)
#: The registers each certified call sequence starts from, as the native core's reset leaves
#: them: A, X and Y 0, SP $FF, every flag clear (the reference interpreter's register file).
RESET = (0, 0, 0, 0xFF) + (0,) * 12
USAGE = """
  python -m deity_informant.runfacts IMAGE --org 0x1000 --entry 0x1003 --init 0x1000 \\
      --states 0,1 --volatile 0xC000-0xC020          # the facts' summary
  python -m deity_informant.runfacts IMAGE --org 0x1000 --init 0x1000 --states 0,1 \\
      --write-states out/states
"""


class Unproven(RuntimeError):
    """A run fact asked for that no check proves."""


def _exclude(volatile):
    """The ranges a certificate takes to carry no state: the stack page and ``volatile``."""
    return (C.STACK, *(range(lo, min(hi, 0x10000)) for lo, hi in volatile))


def certify(states, pc, volatile, limit=LIMIT):
    """The :class:`Facts` of entry ``pc`` called with ``A = 0`` from each of ``states``
    (images of the whole address space), each certified and verified, with the values its certified calls give
    (:func:`valued`)."""
    vol, states = masks.mask(volatile), [bytes(s) for s in states]
    edges, certs, own, got = set(), {}, {}, {}
    for state in tqdm(sorted(set(states)), desc="certify", unit="state"):
        cert, verdict = _certified(state, pc, volatile, limit)
        mine = {}
        for (q, kind), at in cert.accesses.items():
            store = kind == C.STORE
            if not store and vol[list(at)].any():
                raise Unproven(f"entry ${pc:04X} loads a volatile address at ${q:04X}")
            mine[(q, store)] = mine.get((q, store), frozenset()) | frozenset(at)
        own[state] = mine
        edges.update(cert.edges)
        got[state] = valued(state, pc, cert, mine, volatile, limit)
        record = {"calls": cert.calls, "feed": len(cert.feed), "ok": verdict.ok}
        certs[state] = {**record, "assumed": list(verdict.assumed), **got[state].record()}
    executed = {pc} | {a for a, _ in edges} | {b for _, b in edges}
    per = tuple(own[s] for s in states)
    acc = {}
    for mine in per:
        acc = union(acc, mine)
    each = [got[s] for s in states]
    shut = set().union(*(v.open for v in each))
    at = tuple(_kept(v.slots, shut) for v in each)
    pairs = tuple(_kept(v.pairs, shut) for v in each)
    joined = [{}, {}]
    for a, b in zip(at, pairs):
        joined = [union(joined[0], a), union(joined[1], b)]
    return Facts(
        acc,
        frozenset(executed),
        frozenset(edges),
        {pc: "certificate"},
        tuple(certs[s] for s in states),
        per,
        ASSUMED,
        joined[0],
        joined[1],
        at,
        pairs,
        _joined_values(each, states, "cells"),
        _scratch(each, per),
        _joined_values(each, states, "fetches"),
    )


def _certified(state, pc, volatile, limit):
    """``(certificate, verdict)`` of entry ``pc`` from ``state``, an image of
    the whole address space, verified;
    :class:`Unproven` where it has none or its verdict is not clean."""
    try:
        cert = V.certify(state, pc, limit, max_cycles=MAX_CYCLES, exclude=_exclude(volatile))
    except RuntimeError as e:
        raise Unproven(f"entry ${pc:04X} is not certified: {e}") from e
    if isinstance(cert, V.Open):
        raise Unproven(f"entry ${pc:04X} has no cover point within {limit} calls: {cert}")
    verdict = V.verify(state, cert, taint=TAINT)
    if not verdict.ok:
        raise Unproven(f"entry ${pc:04X}: {verdict.failed}: {verdict.detail}")
    if verdict.assumed:
        raise Unproven(f"entry ${pc:04X} leans on excluded locations {verdict.assumed}")
    return cert, verdict


def _scratch(each, per):
    """The bytes each state's calls (:class:`Valued`, accesses ``per``) store before loading
    them or never access."""
    touched = [frozenset().union(*mine.values()) for mine in per]
    dead = frozenset().union(*(v.dead for v in each))
    return frozenset(
        a for a in dead if all(a in v.dead or a not in t for v, t in zip(each, touched))
    )


def _kept(placed, shut):
    """``placed`` (``{(pc, store, i): set}``) without the instructions ``shut``."""
    return {k: v for k, v in placed.items() if k[0] not in shut}


def _joined_values(each, states, name):
    """``{addr: values}`` of the :class:`Valued` field ``name`` joined over the start states:
    the bytes bound in every state that has them, each with its values in all of them and, in
    a state that never stores it, the value the state holds there."""
    bound, left = {}, set()
    for v in each:
        bound.update((a, set()) for a in getattr(v, name))
        left |= getattr(v, f"{name}_open")
    out = {}
    for a in sorted(set(bound) - left):
        values = set()
        for v, state in zip(each, states):
            values.update(getattr(v, name).get(a, (state[a],)))
        out[a] = tuple(sorted(values))
    return out


class Valued:
    """What the certified calls of one state give beside their accesses and edges
    (:func:`valued`).

    Attributes:
        slots, pairs: ``{(pc, store, i): frozenset}`` of addresses and of ``(base, index)``,
            as :attr:`.cgen.facts.Facts.slots` and ``bases`` hold them.
        open: the instructions whose accesses no fixed count places.
        cells, fetches: ``{addr: tuple of values}`` of the bound data cells and code cells.
        cells_open, fetches_open: the cells of each kind the calls do not bound.
        dead, live: the bytes no call loads before storing it, and those some call does.
    """

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(self, placed, cells, fetches, dead, live):
        self.slots, self.pairs, self.open = placed
        self.cells, self.cells_open = cells
        self.fetches, self.fetches_open = fetches
        self.dead, self.live = frozenset(dead), frozenset(live)

    def record(self):
        """The JSON-ready counts of a certificate's record."""
        return {
            "slots": len(self.slots),
            "slots_open": [f"{q:04x}" for q in sorted(self.open)],
            "cells": len(self.cells),
            "cells_open": len(self.cells_open),
            "fetches": len(self.fetches),
            "fetches_open": [f"{a:04x}" for a in sorted(self.fetches_open)],
            "scratch": len(self.dead - self.live),
        }


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def valued(state, pc, cert, acc, volatile, limit=LIMIT):
    """The :class:`Valued` of certificate ``cert`` of entry ``pc`` from ``state``, an
    image of the whole address space,
    ``acc`` its accesses ``{(pc, store): addresses}``: its calls replayed once each
    (jennings' :mod:`~jennings.coverage.facts` stages, each class's first call where a value
    is not asked for), the slots and pairs where they join to the certified accesses, the
    values each code cell held when fetched where the certificate bounds them, the values each
    data cell of the feed held, and the bytes dead at entry."""
    mine = F.Facts(acc, frozenset({pc} | {q for e in cert.edges for q in e}))
    ran = C.Calls(state, pc, max_cycles=MAX_CYCLES)
    run = {"limit": limit, "max_cycles": MAX_CYCLES}
    passes = F.Passes(state, pc, cert, mine, **run)
    at, pairs, _, shut = F.slot_values(state, pc, cert, mine, **run, calls=ran, passes=passes)
    fetched, _, left = F.cell_values(state, pc, cert, mine, **run, passes=passes)
    dead, live = F.scratch(
        state, pc, cert, mine, _spans(volatile), max_cycles=MAX_CYCLES, calls=ran
    )
    fetched = {a: tuple(v) for a, v in fetched.items() if a not in left}
    return Valued(
        (at, pairs, set(shut)),
        stored(state, pc, cert, mine, volatile),
        (fetched, set(left)),
        dead,
        live,
    )


def _spans(volatile):
    """``volatile`` as ``(lo, hi)`` pairs."""
    return tuple((lo, hi) for lo, hi in volatile)


def stored(state, pc, cert, facts, volatile):
    """``(cells, open)``: of the bytes outside the stack page, ``volatile`` and the code run
    that ``facts`` (jennings') stores, each in the certificate's feed with every value it held
    over the certificate's calls, its value in ``state`` included, and the others. The feed's
    values repeat from the certificate's last call, so its calls are every value it holds;
    the replay is the reference interpreter's, checked to leave the native core's memory."""
    _, written, code = F.footprint(facts, state)
    written[C.STACK.start : C.STACK.stop] = False
    for lo, hi in volatile:
        written[lo : min(hi, 0x10000)] = False
    written &= ~code
    feed = np.zeros(0x10000, bool)
    feed[[f for f in cert.feed if f < 0x10000]] = True
    cells = np.flatnonzero(written & feed)
    calls = int(cert.calls)
    mem = bytearray(state)
    n, halt, bits = wholeprog.reference_values(
        mem,
        pc,
        calls,
        cells.tolist(),
        reg=list(RESET),
        max_cycles=MAX_CYCLES,
        volatile=list(volatile),
    )
    m = C.machine(state)
    stop, _ = m.trajectory(pc, 0, MAX_CYCLES, calls, [])
    same = np.frombuffer(bytes(m.memory), np.uint8) == np.frombuffer(bytes(mem), np.uint8)
    same[C.STACK.start : C.STACK.stop] = True
    if n != calls or halt != "return" or stop != "sp" or not same.all():
        raise Unproven(f"entry ${pc:04X}: the reference interpreter's calls leave other memory")
    bits = np.unpackbits(np.frombuffer(bits, np.uint8), bitorder="little").reshape(-1, 256)
    out = {}
    for i, a in enumerate(cells.tolist()):
        out[a] = tuple(sorted({int(state[a]), *np.flatnonzero(bits[i]).tolist()}))
    return out, set(np.flatnonzero(written & ~feed).tolist())


def observe(state, pc, volatile, calls=CODE_CALLS):
    """The :class:`Facts` of ``calls`` calls of entry ``pc`` with ``A = 0`` from ``state``,
    an image of the whole address space, on the native core, as seen: no certificate, so no entry is proven by
    them. :class:`Unproven` where a call does not return or loads a volatile address."""
    vol = masks.mask(volatile)
    mpu = NativeMPU(memory=NativeMemory(bytes(state)[:0x10000]))
    acc, edges = {}, set()
    for n in tqdm(range(calls), desc="observe", unit="call", leave=False, disable=None):
        trace, log = mpu.run_to_rts_accesses(pc, 0, MAX_CYCLES)
        if mpu.pc != 2:
            raise Unproven(f"entry ${pc:04X} does not return on call {n}")
        pcs = np.asarray(trace.pc, dtype=np.int64)
        edges.update(zip(pcs[:-1].tolist(), pcs[1:].tolist()))
        log = np.asarray(log, dtype=np.int64)
        at, store, ea = log >> 17, (log >> 16) & 1, log & 0xFFFF
        loads = ea[(store == 0) & vol[ea]]
        if loads.size:
            raise Unproven(f"entry ${pc:04X} loads a volatile address ${int(loads[0]):04X}")
        for q, w, a in set(zip(at.tolist(), store.tolist(), ea.tolist())):
            acc.setdefault((q, bool(w)), set()).add(a)
    executed = {pc} | {a for a, _ in edges} | {b for _, b in edges}
    accesses = {k: frozenset(v) for k, v in acc.items()}
    return Facts(accesses, frozenset(executed), frozenset(edges))


def starts(image, init, volatile, accs=None, machine=None):
    """The start states (:class:`~deity_informant.cgen.starts.State`) ``init`` (a pc) leaves
    on ``image`` for each value of ``A`` in ``accs`` (default ``[0]``) on ``machine``."""
    vals = sorted(set(range(1) if accs is None else accs))
    if not vals:
        raise ValueError("accs must name at least one value of A")
    return initruns.states(initruns.run(image, init, vals, volatile, machine))


def proven(image, played, volatile, init=None, **kw):
    """``(facts, code_states)``: the certified :class:`Facts` of the entry pcs ``played`` from
    each of ``kw["states"]`` (else what ``init`` leaves per ``accs`` on ``machine``, else
    ``image``), and each ``code_states`` image (or ``(image, calls)``) with what they do."""
    states, code_states = kw.get("states"), kw.get("code_states", ())
    if states is None and init is not None:
        states = starts(image, init, volatile, kw.get("accs"), kw.get("machine"))
    states = states or []
    memories = [s.memory for s in states] or [bytes(image)]
    out = Facts()
    for pc in played:
        out |= certify(memories, pc, volatile)
    seen = []
    for i, s in enumerate(code_states):
        state, calls = s if isinstance(s, tuple) else (s, CODE_CALLS)
        state, got = bytes(state)[:0x10000], Facts()
        for pc in played:
            try:
                got |= observe(state, pc, volatile, calls)
            except Unproven as e:
                raise Unproven(f"code state {i}: {e}") from e
        seen.append((state, got))
    return out, seen


def write_states(states, out):
    """Each of ``states`` as ``out/<label>.json`` (``{label, memory, io, stored}``), what
    ``python -m deity_informant.cgen --state`` reads."""
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for s in states:
        doc = {
            "label": s.label,
            "memory": bytes(s.memory).hex(),
            "io": [list(r) for r in s.io],
            "stored": None if s.stored is None else list(s.stored),
        }
        paths.append(out / f"{s.label}.json")
        paths[-1].write_text(json.dumps(doc), encoding="utf-8")
    return paths


def _int(s):
    return int(s, 0)


def main(argv=None):
    """Print the facts' summary of an image's entries from its start states; with
    ``--write-states DIR`` write the states init leaves there."""
    ap = argparse.ArgumentParser(
        description=__doc__, epilog=USAGE, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("image")
    ap.add_argument("--org", type=_int, default=0x1000)
    ap.add_argument("--entry", type=_int, action="append", default=[])
    ap.add_argument("--init", type=_int)
    ap.add_argument("--states", default="0", help="values of A init is run with")
    ap.add_argument("--volatile", action="append", default=[], help="LO-HI, HI exclusive")
    ap.add_argument("--write-states", type=Path, help="directory for the states' JSON")
    args = ap.parse_args(argv)
    raw = Path(args.image).read_bytes()
    image = bytearray(0x10000)
    image[args.org : args.org + len(raw)] = raw[: 0x10000 - args.org]
    vol = [tuple(_int(x) for x in v.split("-")) for v in args.volatile]
    accs = [_int(x) for x in args.states.split(",")]
    states = [] if args.init is None else starts(image, args.init, vol, accs)
    if args.write_states:
        for path in write_states(states, args.write_states):
            print(path)
    if args.entry:
        facts, _ = proven(image, args.entry, vol, states=states or None)
        print(facts.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
