"""Regenerate the SMC witness corpus and the per-machine expectation tables.

``python tools/smcgen.py [--fuzz N] [--seed S] [--out-dir tests]`` runs progressive generation,
classifies each kept program's lift outcome and writes ``smc_corpus.json`` (the programs, their
labels and outcomes) and ``smc_expect.json`` (per shipped machine, every feasible cell mapped to
its witnessed outcome or a gap reason). Deterministic and progress-reported.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from deity_informant import batch
from deity_informant.smc import generate  # noqa: E402
from deity_informant.smc.expect import feasible_sids, gap_reason, lift_reason  # noqa: E402
from deity_informant.smc.machines import MACHINES  # noqa: E402
from deity_informant.smc.outcomes import classify  # noqa: E402
from deity_informant.smc.space import cells  # noqa: E402

_EXACT = ("exact_nodeopt", "exact_deopt")


def _merge(outs):
    """Any inexact witness wins, then any exact one; a gap only when no witness lifts."""
    return next((o for o in ("inexact", "exact_deopt", "exact_nodeopt") if o in outs), min(outs))


def table(machine, kept, outcomes):
    """``machine``'s expectation table: each feasible sid's witness, lift outcome and gap."""
    seen, oracle = {}, {}
    for prog, outcome in zip(kept, outcomes):
        if generate.applies(prog, machine):
            for sid in prog.sids:
                seen.setdefault(sid, set()).add(outcome)
                oracle[sid] = prog.oracle
    by_sid = {c.sid: c for c in cells(machine)}
    expect = {}
    for sid in sorted(feasible_sids(machine)):
        cell = by_sid[sid]
        lift = lift_reason(machine, cell)
        entry = {"witnessed": sid in seen, "oracle": oracle.get(sid)}
        if lift is None:
            entry["lift"] = _merge(seen[sid]) if sid in seen else "placement-not-synthesized"
        else:
            entry["lift"] = lift
        entry["gap"] = gap_reason(machine, cell, sid in seen)
        expect[sid] = entry
    return expect


def build(seed, fuzz_rounds, progress=True, *, args=None):
    """The corpus (kept programs with outcomes) and the expectation tables by machine."""
    kept, _, _ = generate.generate(seed, fuzz_rounds, progress=progress)
    corpus, outcomes = [], []
    results = batch.run(classify, kept, args=args, unit="prog", progress=progress)
    for prog, (outcome, deopts) in zip(kept, results, strict=True):
        rec = prog.to_dict()
        rec["outcome"] = outcome
        rec["deopts"] = deopts
        corpus.append(rec)
        outcomes.append(outcome)
    return corpus, {name: table(m, kept, outcomes) for name, m in MACHINES.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--fuzz", type=int, default=400)
    ap.add_argument("--out-dir", default=str(Path(__file__).resolve().parent.parent / "tests"))
    batch.add_arguments(ap)
    args = ap.parse_args(argv)
    corpus, expect = build(args.seed, args.fuzz, args=args)
    out = Path(args.out_dir)
    (out / "smc_corpus.json").write_text(json.dumps(corpus, indent=1), encoding="utf-8")
    (out / "smc_expect.json").write_text(json.dumps(expect, indent=1), encoding="utf-8")
    summary = {"programs": len(corpus)}
    for name, t in expect.items():
        exact = sum(1 for v in t.values() if v["lift"] in _EXACT)
        summary[name] = {
            "feasible": len(t),
            "witnessed": sum(1 for v in t.values() if v["witnessed"]),
            "lift_exact": exact,
            "lift_gaps": len(t) - exact,
        }
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
