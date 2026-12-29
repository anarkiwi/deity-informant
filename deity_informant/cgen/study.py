"""Compare MLIR schedules on every captured input using Stoneburner."""

import argparse
import json
from pathlib import Path

from stoneburner import Ledger, protected_batch, protected_coordinates, provenance
from stoneburner.protected import PROTOCOL
from tqdm import tqdm

from . import experiment, mlir, schedule


def compare(rows, report, root):
    """Freeze production, search witnesses and the final proposal before evaluation."""
    train, test, flags = schedule.samples(rows, set(report["holdout"]))
    production = [x for x in flags if x not in (*mlir.PRINT, experiment.ALLOW)]
    if production != list(report["production"]) or sorted(report["training"]) != sorted(
        row["case_id"] for row in train
    ):
        raise ValueError("dataset differs from search")
    arms = {"production": production}
    if "candidate" in report:
        arms["candidate"] = list(report["candidate"])
    for index, item in enumerate(report["counterexamples"]):
        if list(item["passes"]) not in arms.values():
            arms[f"trial-{index}"] = list(item["passes"])
    if "candidate" not in arms:
        for index in range(len(production)):
            trial = production[:index] + production[index + 1 :]
            if trial not in arms.values():
                arms[f"omit-{index}"] = trial
    if any(set(seq) - set(production) for seq in arms.values()):
        raise ValueError("unrecorded pass")
    prefix = mlir.runner(tools=("mlir-opt",))
    if prefix is None:
        raise RuntimeError("mlir-opt unavailable")
    metrics = {"identical": "max", "passes": "min"}
    units = {r["case_id"]: r for r in train + test}
    plan = {
        "project": "mlir-pipelines",
        "scope": "development",
        "budget": len(arms) - 1,
        "protocol": {
            PROTOCOL: metrics,
            "pipelines": arms,
            "flags": list(flags),
            "holdout": report["holdout"],
            "optimizer": mlir.invoke(prefix, ["mlir-opt", "--version"], ""),
            "sources": provenance(
                [
                    Path(mod)
                    for mod in (__file__, experiment.__file__, mlir.__file__, schedule.__file__)
                ]
            ),
            "snapshots": {
                name: [r[k]["sha256"] for k in ("input", "baseline")] for name, r in units.items()
            },
        },
        "units": list(units),
        "coordinates": protected_coordinates(metrics),
        "gates": [],
        "protected_cases": {name: {key: ["output"] for key in metrics} for name in units},
    }

    def evaluate():
        results = {}
        for name, row in tqdm(units.items(), unit="case"):
            source = schedule.snapshot(row, "input")
            baseline = schedule.snapshot(row, "baseline")
            results[name] = {}
            for arm, passes in arms.items():
                output = mlir.invoke(prefix, experiment.flags_for(passes, flags), source)
                if arm == "production" and output != baseline:
                    raise ValueError(f"production pipeline drift for {name}")
                results[name][arm] = {
                    "identical": {"output": int(output == baseline)},
                    "passes": {"output": len(passes)},
                }
        return results

    root.mkdir(parents=True, exist_ok=False)
    with Ledger(root / "study.sqlite") as ledger:
        view = protected_batch(ledger, root, plan, "production", evaluate)
    summary = {key: view[key] for key in ("spent", "nominations")}
    (root / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main(argv=None):
    """Run a protected batch for a schedule search report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    report = json.loads(args.report.read_text())
    with args.dataset.open() as stream:
        rows = [r for r in map(json.loads, stream) if r["stage"] == report["stage"]]
    print(json.dumps(compare(rows, report, args.output)))


if __name__ == "__main__":
    main()
