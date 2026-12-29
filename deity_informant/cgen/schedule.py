"""Synthesize a short MLIR pipeline reproducing recorded outputs across a corpus."""

import argparse
import hashlib
import json
from itertools import islice
from pathlib import Path

from stoneburner_mlir import Corpus, Rejected

from . import mlir, experiment


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def snapshot(row, key):
    """Read a frozen capture and verify the recorded digest."""
    path = Path(row["path"]) / f"{key}.mlir"
    text = path.read_bytes().decode()
    if _digest(text) != row[key]["sha256"]:
        raise ValueError(f"changed snapshot {path}")
    return text


def samples(rows, holdout):
    """Keep training and validation disjoint, including aliases of the same input."""
    inputs, names, flags, train, test = set(), set(), set(), [], []
    for row in rows:
        name = row["case_id"]
        key = row["input"]["sha256"]
        if key in inputs or name in names:
            raise ValueError(f"duplicate case or input {name}")
        inputs.add(key)
        names.add(name)
        flags.add(tuple(row["flags"]))
        (test if name in holdout else train).append(row)
    if not train or len(flags) != 1 or len(test) != len(holdout):
        raise ValueError("need one common pipeline, training cases and all named holdouts")
    train.sort(key=lambda r: (sum(r["input"]["ops"].values()), r["case_id"]))
    if set(next(iter(flags))) - {*mlir.PIPELINE, experiment.ALLOW, "--remove-dead-values"}:
        raise ValueError("unsupported optimizer flags")
    return train, test, flags.pop()


def corpus(rows, budget, holdout=()):
    """Bind the optimizer and immutable stage snapshots to the generic search."""
    train, test, flags = samples(rows, set(holdout))
    passes = tuple(x for x in flags if x not in (*mlir.PRINT, experiment.ALLOW))
    prefix = mlir.runner(tools=("mlir-opt",))
    if prefix is None:
        raise RuntimeError("mlir-opt unavailable")
    units = {r["case_id"]: r for r in train + test}
    inputs = {name: snapshot(row, "input") for name, row in units.items()}

    def evaluate(name, trial):
        try:
            result = mlir.invoke(prefix, experiment.flags_for(trial, flags), inputs[name])
        except RuntimeError as error:
            raise Rejected(str(error)) from error
        if trial == passes and result != snapshot(units[name], "baseline"):
            raise ValueError(f"production pipeline drift for {name}")
        return _digest(result)

    return Corpus(
        passes,
        [r["case_id"] for r in train],
        evaluate,
        budget,
        holdout=[r["case_id"] for r in test],
    )


def search(rows, budget, holdout=(), *, reduce=False, group_depth=None, explain=False):
    """Use individual passes or whole optimization groups as graph edges."""
    problem = corpus(rows, budget, holdout)
    groups = None
    if group_depth is not None:
        if problem.reference + mlir.PRINT != mlir.PIPELINE:
            raise ValueError("group search requires the main optimization stage")
        groups = mlir.GROUPS
    report = problem.search(reduce=reduce, groups=groups, depth=group_depth, explain=explain)
    report["method"] = "deletion" if reduce else "groups" if groups else "ordering"
    return report


def explore(rows, budget, holdout, depth, limit):
    """Freeze distinct grouped outcomes for semantic evaluation, including changed IR."""
    problem = corpus(rows, budget, holdout)
    if problem.reference + mlir.PRINT != mlir.PIPELINE:
        raise ValueError("group search requires the main optimization stage")
    if limit < 1:
        raise ValueError("expected a positive pipeline limit")
    proposals = problem.proposals(groups=mlir.GROUPS, depth=depth)
    return {
        "method": "exploration",
        "production": problem.reference,
        "training": problem.training,
        "holdout": problem.holdout,
        "counterexamples": [],
        "proposals": list(islice(proposals, limit)),
    }


def options(parser):
    """Common controls for discovery and checked evaluation."""
    parser.add_argument("--reduce", action="store_true", help="find a deletion-minimal subsequence")
    parser.add_argument(
        "--group-depth", type=int, help="search up to this many optimization groups"
    )
    parser.add_argument("--explain", action="store_true", help="probe removals and adjacent swaps")
    parser.add_argument(
        "--holdout", action="append", default=[], help="case ID reserved for validation"
    )


def discover(rows, args):
    """Freeze the proposal before optional replay."""
    report = search(
        rows,
        args.budget,
        args.holdout,
        reduce=args.reduce,
        group_depth=args.group_depth,
        explain=args.explain,
    )
    report["stage"] = args.stage
    return report


def main(argv=None):
    """Search one stage of a dataset JSONL file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    options(parser)
    parser.add_argument("--stage", type=int, default=0)
    parser.add_argument("--budget", type=int, required=True, help="maximum mlir-opt executions")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    with args.dataset.open() as stream:
        rows = [r for r in map(json.loads, stream) if r["stage"] == args.stage]
    report = discover(rows, args)
    args.out.write_text(json.dumps(report, indent=2))
    print(report["status"], *report.get("candidate", ()))
    return int(report["status"] != "matched")


if __name__ == "__main__":
    raise SystemExit(main())
