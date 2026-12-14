"""Start states and run facts for the C generator: a prologue entry run once per value of ``A``
gives the start states, and an entry called again and again is proven from each by an awhbitahl
certificate or, from a code state, observed (docs/certified.md)."""

import argparse
import json
import sys
from pathlib import Path

from awhbitahl import runfacts as R
from awhbitahl.facts import LIMIT
from awhbitahl.runfacts import ASSUMED, CODE_CALLS, Unproven

from . import initruns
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

USAGE = """
  python -m deity_informant.runfacts IMAGE --org 0x1000 --entry 0x1003 --init 0x1000 \\
      --states 0,1 --volatile 0xC000-0xC020          # the facts' summary
  python -m deity_informant.runfacts IMAGE --org 0x1000 --init 0x1000 --states 0,1 \\
      --write-states out/states
"""


def certify(states, pc, volatile, limit=LIMIT):
    """The :class:`Facts` of entry ``pc`` called with ``A = 0`` from each of ``states``
    (images of the whole address space), each certified and verified
    (:func:`awhbitahl.runfacts.certify`)."""
    return Facts(*R.certify(states, pc, volatile, limit))


def observe(state, pc, volatile, calls=CODE_CALLS):
    """The :class:`Facts` of ``calls`` calls of entry ``pc`` with ``A = 0`` from ``state``, as
    seen (:func:`awhbitahl.runfacts.observe`): no certificate, so no entry is proven by them."""
    return Facts(*R.observe(state, pc, volatile, calls))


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
