"""Synthesize a short MLIR pipeline reproducing recorded outputs across a corpus."""

import argparse
import hashlib
import json
from itertools import islice
from pathlib import Path

from llvm_irbridge import MLIR
from stoneburner_mlir import Corpus

from deity_informant.cgen import schedules

from . import experiment


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def snapshot(row, key):
    """``(stage, text)``: the recorded stage of ``row`` and its ``input`` or ``baseline``,
    the digest verified."""
    stage = experiment.Stage.load(row["path"])
    if stage is None or stage.pipeline.render() != row["pipeline"]:
        raise ValueError(f"changed stage {row['path']}")
    text = stage.text(key)
    if _digest(text) != row[key]["sha256"]:
        raise ValueError(f"changed snapshot {stage.path / experiment.FILES[key]}")
    return stage, text


def samples(rows, holdout):
    """``(training rows, holdout rows, passes)``: training and validation disjoint, aliases
    of the same input included, and the names of the passes of their one pipeline."""
    inputs, names, pipelines, train, test = set(), set(), set(), [], []
    for row in rows:
        name = row["case_id"]
        key = row["input"]["sha256"]
        if key in inputs or name in names:
            raise ValueError(f"duplicate case or input {name}")
        inputs.add(key)
        names.add(name)
        pipelines.add(row["pipeline"])
        (test if name in holdout else train).append(row)
    if not train or len(pipelines) != 1 or len(test) != len(holdout):
        raise ValueError("need one common pipeline, training cases and all named holdouts")
    train.sort(key=lambda r: (sum(r["input"]["ops"].values()), r["case_id"]))
    return train, test, experiment.Stage.load(train[0]["path"]).passes


def corpus(rows, budget, holdout=()):
    """Bind the optimizer and immutable stage snapshots to the generic search."""
    train, test, passes = samples(rows, set(holdout))
    tools = experiment.optimizer()
    units = {r["case_id"]: r for r in train + test}
    inputs = {name: snapshot(row, "input") for name, row in units.items()}

    def evaluate(name, trial):
        stage, text = inputs[name]
        result = tools.stream([stage.command(MLIR.module(*trial))], text, timeout=None)
        if trial == passes and result != snapshot(units[name], "baseline")[1]:
            raise ValueError(f"production pipeline drift for {name}")
        return _digest(result)

    return Corpus(
        passes,
        [r["case_id"] for r in train],
        evaluate,
        budget,
        holdout=[r["case_id"] for r in test],
    )


def _groups(problem):
    """The optimization steps, which only the main stage is made of."""
    if problem.reference != schedules.OPTIMIZE.steps:
        raise ValueError("group search requires the main optimization stage")
    return schedules.STEPS


def search(rows, budget, holdout=(), *, reduce=False, group_depth=None, explain=False):
    """Use individual passes or whole optimization groups as graph edges."""
    problem = corpus(rows, budget, holdout)
    groups = None if group_depth is None else _groups(problem)
    report = problem.search(reduce=reduce, groups=groups, depth=group_depth, explain=explain)
    report["method"] = "deletion" if reduce else "groups" if groups else "ordering"
    return report


def explore(rows, budget, holdout, depth, limit):
    """Freeze distinct grouped outcomes for semantic evaluation, including changed IR."""
    problem = corpus(rows, budget, holdout)
    groups = _groups(problem)
    if limit < 1:
        raise ValueError("expected a positive pipeline limit")
    proposals = problem.proposals(groups=groups, depth=depth)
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
