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
from jennings.coverage.facts import LIMIT, MAX_CYCLES, TAINT
from jennings.devices.mpu6502 import NativeMPU
from jennings.memory import NativeMemory
from tqdm import tqdm

from . import initruns, masks
from .cgen.facts import Facts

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
)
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
    (64 KiB images), each certified and verified."""
    vol, states = masks.mask(volatile), [bytes(s) for s in states]
    acc, edges, certs, own = {}, set(), [], {}
    for state in tqdm(sorted(set(states)), desc="certify", unit="state"):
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
        for (q, kind), at in cert.accesses.items():
            store = kind == C.STORE
            if not store and vol[list(at)].any():
                raise Unproven(f"entry ${pc:04X} loads a volatile address at ${q:04X}")
            acc[(q, store)] = acc.get((q, store), frozenset()) | frozenset(at)
        own[state] = {
            (q, kind == C.STORE): frozenset(at) for (q, kind), at in cert.accesses.items()
        }
        edges.update(cert.edges)
        record = {"calls": cert.calls, "feed": len(cert.feed), "ok": verdict.ok}
        certs.append({**record, "assumed": list(verdict.assumed)})
    executed = {pc} | {a for a, _ in edges} | {b for _, b in edges}
    per = tuple(own[s] for s in states)
    proven_by = {pc: "certificate"}
    return Facts(acc, frozenset(executed), frozenset(edges), proven_by, tuple(certs), per, ASSUMED)


def observe(state, pc, volatile, calls=CODE_CALLS):
    """The :class:`Facts` of ``calls`` calls of entry ``pc`` with ``A = 0`` from the 64 KiB
    image ``state`` on the native core, as seen: no certificate, so no entry is proven by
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
