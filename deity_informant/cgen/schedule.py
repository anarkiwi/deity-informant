"""Synthesize a short MLIR pipeline reproducing recorded outputs across a corpus."""

import argparse
import hashlib
import json
from collections import deque
from pathlib import Path

from tqdm import tqdm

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


def _shorten(witnesses, passes, evaluate):
    """Breadth first over distinct vectors of output IR on the active examples."""
    target = tuple(r["baseline"]["sha256"] for r in witnesses)
    queue, seen = deque([()]), set()
    while queue:
        trial = queue.popleft()
        state = tuple(evaluate(row, trial) for row in witnesses)
        if state == target:
            return trial
        if state in seen or None in state:
            continue
        seen.add(state)
        if len(trial) + 1 < len(passes):
            queue.extend((*trial, flag) for flag in dict.fromkeys(passes))
    return passes


def _reduce(train, passes, differs, evidence):
    """Remove one invocation at a time until every remaining step has a witness."""
    while passes:
        for index in range(len(passes)):
            trial = passes[:index] + passes[index + 1 :]
            mismatch = next((row for row in train if differs(row, trial)), None)
            if mismatch is None:
                passes = trial
                break
            evidence.append({"passes": trial, "case": mismatch["case_id"]})
        else:
            break
    return passes


class _Budget(Exception):
    """The requested optimizer execution budget is spent."""


def search(rows, budget, holdout=(), *, reduce=False):
    """Refine a schedule on counterexamples, then run the frozen choice on holdouts."""
    train, test, flags = samples(rows, set(holdout))
    passes = tuple(x for x in flags if x not in (*mlir.PRINT, experiment.ALLOW))
    prefix = mlir.runner(tools=("mlir-opt",))
    if prefix is None:
        raise RuntimeError("mlir-opt unavailable")
    evidence, rejected = [], []
    with tqdm(total=budget, unit="optimization") as progress:

        memo = {}
        hits = 0

        def evaluate(row, trial):
            nonlocal hits
            name = row["case_id"]
            if (name, trial) in memo:
                hits += 1
                return memo[name, trial]
            if progress.n >= budget:
                raise _Budget()
            args = experiment.flags_for(trial, flags)
            try:
                result = _digest(mlir.invoke(prefix, args, snapshot(row, "input")))
            except RuntimeError as error:
                rejected.append({"case": name, "passes": trial, "error": str(error)})
                result = None
            progress.update()
            memo[name, trial] = result
            return result

        def differs(row, trial):
            return evaluate(row, trial) != row["baseline"]["sha256"]

        witnesses = [train[0]]
        report = {"production": passes, "counterexamples": evidence, "invalid": rejected}
        try:
            for row in train + test:
                snapshot(row, "baseline")
                if differs(row, passes):
                    raise ValueError(f"production pipeline drift for {row['case_id']}")
            if reduce:
                trial = _reduce(train, passes, differs, evidence)
            else:
                while True:
                    trial = _shorten(witnesses, passes, evaluate)
                    mismatch = next((r for r in train if differs(r, trial)), None)
                    if not mismatch:
                        break
                    evidence.append({"passes": trial, "case": mismatch["case_id"]})
                    witnesses.append(mismatch)
            report["candidate"] = trial
            report["failed_holdout"] = [r["case_id"] for r in test if differs(r, trial)]
            report["status"] = "rejected" if report["failed_holdout"] else "matched"
        except _Budget:
            report["status"] = "budget_exhausted"
        report.update(
            method="deletion" if reduce else "ordering",
            executions=progress.n,
            cache_hits=hits,
            witnesses=[r["case_id"] for r in witnesses],
            training=[r["case_id"] for r in train],
            holdout=[r["case_id"] for r in test],
        )
    return report


def main(argv=None):
    """Search one stage of a dataset JSONL file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--reduce", action="store_true", help="find a deletion-minimal subsequence")
    parser.add_argument("--stage", type=int, default=0)
    parser.add_argument("--budget", type=int, required=True, help="maximum mlir-opt executions")
    parser.add_argument(
        "--holdout", action="append", default=[], help="case ID reserved for validation"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    with args.dataset.open() as stream:
        rows = [r for r in map(json.loads, stream) if r["stage"] == args.stage]
    report = search(rows, args.budget, args.holdout, reduce=args.reduce)
    report["stage"] = args.stage
    args.out.write_text(json.dumps(report, indent=2))
    print(report["status"], *report.get("candidate", ()))
    return int(report["status"] != "matched")


if __name__ == "__main__":
    raise SystemExit(main())
