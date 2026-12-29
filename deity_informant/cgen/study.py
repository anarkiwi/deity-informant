"""Compare MLIR schedules on every captured input using Stoneburner."""

import argparse
import inspect
import json
import subprocess
from pathlib import Path

from stoneburner import provenance
from stoneburner_mlir import Rejected, Study, pipeline
from tqdm import tqdm

from . import experiment, mlir, schedule
from ..smc.exercise import exercise
from ..smc.playroutine import Case

RECOVERY = {
    "verified": "max",
    "unclassified_globals": "min",
    "unclassified_fields": "min",
    "unlifted_smc_operands": "min",
    "raw_io_sites": "min",
    "mutable_bytes": "min",
    "classified_bytes": "max",
    "mutable_globals": "min",
    "text_bytes": "min",
    "block_visits": "min",
}


def synthetic(row):
    """Run the complete checked translation from a synthetic capture."""
    saved = json.loads((Path(row["path"]).parent / "case.json").read_text())
    return exercise(Case(**saved["case"]), timed=True)["metrics"]


def _checked(row, passes, replay):
    stage = Path(row["path"])
    if json.loads((stage / "flags.json").read_text()) != row["flags"]:
        raise ValueError("changed stage flags")
    with experiment.substitute(stage, passes) as observed:
        metrics = replay(row)
    if metrics["plays"] != row["metrics"]["plays"]:
        raise ValueError("play count changed")
    return observed["output"], dict(metrics, verified=1)


def compare(rows, report, root, *, replay=None, sequences=(), omit_groups=False):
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
    for index, item in enumerate([] if replay else report["counterexamples"]):
        if list(item["passes"]) not in arms.values():
            arms[f"trial-{index}"] = list(item["passes"])
    if omit_groups:
        if tuple(production) + mlir.PRINT != mlir.PIPELINE:
            raise ValueError("group omissions require the main optimization stage")
        for omitted in mlir.GROUPS:
            arms[f"without-{omitted}"] = [
                flag for name, group in mlir.GROUPS.items() if name != omitted for flag in group
            ]
    elif "candidate" not in arms and not sequences:
        for index in range(len(production)):
            trial = production[:index] + production[index + 1 :]
            if trial not in arms.values():
                arms[f"omit-{index}"] = trial
    if any(set(seq) - set(production) for seq in arms.values()):
        raise ValueError("unrecorded pass")
    for index, sequence in enumerate(sequences):
        names = sequence.split(",")
        if not all(name.replace("-", "").isalnum() and name[0].isalpha() for name in names):
            raise ValueError("expected comma-separated pass names")
        arms[f"sequence-{index}"] = ["--" + name for name in names]
    prefix = mlir.runner(tools=("mlir-opt",))
    if prefix is None:
        raise RuntimeError("mlir-opt unavailable")
    metrics = {"passes": "min", **(RECOVERY if replay else {"identical": "max"})}
    units = {r["case_id"]: r for r in train + test}
    sources = {
        Path(mod) for mod in (__file__, experiment.__file__, mlir.__file__, schedule.__file__)
    }
    if replay:
        sources.add(Path(inspect.getfile(replay)))
    steps = {key: tuple(flag.removeprefix("--") for flag in passes) for key, passes in arms.items()}
    labels = {}
    for key, group in steps.items():
        labels.setdefault(pipeline(group), key)
    context = {
        "pipelines": arms,
        "driver": f"{replay.__module__}.{replay.__qualname__}" if replay else "offline",
        "plays": {name: r["metrics"]["plays"] for name, r in units.items()} if replay else {},
        "flags": list(flags),
        "holdout": report["holdout"],
        "optimizer": mlir.invoke(prefix, ["mlir-opt", "--version"], ""),
        "sources": provenance(sorted(sources)),
        "snapshots": {
            name: [r[k]["sha256"] for k in ("input", "baseline")] for name, r in units.items()
        },
    }
    study = Study(
        "mlir-pipelines",
        metrics,
        {name: ["output"] for name in units},
        context,
        max(1, len(labels) - 1),
    )
    records = {name: {} for name in units}
    regressions = {}

    def evaluate(text):
        arm = labels[text]
        passes = arms[arm]
        count = len(passes)
        if arm.startswith("sequence-"):
            passes = ["--pass-pipeline=" + text]
        results = {}
        if arm != "production":
            regressions[arm] = {}
        for name, row in tqdm(units.items(), unit="case", desc=arm):
            source = schedule.snapshot(row, "input")
            baseline = schedule.snapshot(row, "baseline")
            try:
                if replay:
                    output, values = _checked(row, passes, replay)
                else:
                    output = mlir.invoke(prefix, experiment.flags_for(passes, flags), source)
                    values = {}
            except (
                AssertionError,
                RuntimeError,
                subprocess.SubprocessError,
                TimeoutError,
            ) as error:
                if arm == "production":
                    raise
                records[name][arm] = {"verified": 0, "passes": count, "error": str(error)}
                raise Rejected(f"{name}: {error}") from error
            values.update(passes=count, identical=int(output == baseline))
            if arm == "production" and not values["identical"]:
                raise ValueError(f"production pipeline drift for {name}")
            records[name][arm] = values
            results[name] = {key: {"output": values[key]} for key in metrics}
            losses = [
                key
                for key, direction in metrics.items()
                if (values[key] - records[name]["production"][key])
                * (1 if direction == "min" else -1)
                > 0
            ]
            if losses:
                regressions[arm][name] = losses
        return results

    root.mkdir(parents=True, exist_ok=False)
    reference = steps.pop("production")
    view = study.run(root, reference, steps.values(), evaluate)
    with (root / "measurements.jsonl").open("w") as stream:
        for name, measurements in records.items():
            print(json.dumps({"case": name, "arms": measurements}), file=stream)
    summary = {
        "spent": view["spent"],
        "nominations": [labels[view["pipelines"][key]] for key in view["nominations"]],
        "recommended": [labels[text] for text in view["recommended"]],
        "failures": {
            labels[view["pipelines"][key]]: reason for key, reason in view["failures"].items()
        },
        "regressions": regressions,
    }
    (root / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main(argv=None):
    """Run a protected batch for a schedule search report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("report", type=Path, nargs="?")
    parser.add_argument("--stage", type=int, default=0)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--replay", action="store_true", help="check synthetic cases through the C harness"
    )
    parser.add_argument(
        "--sequence", action="append", default=[], help="additional comma-separated pass names"
    )
    parser.add_argument(
        "--omit-groups", action="store_true", help="omit each optimization group in turn"
    )
    args = parser.parse_args(argv)
    report = json.loads(args.report.read_text()) if args.report else {"stage": args.stage}
    with args.dataset.open() as stream:
        rows = [r for r in map(json.loads, stream) if r["stage"] == report["stage"]]
    if not args.report:
        if not args.sequence and not args.omit_groups:
            parser.error("provide a report, --sequence or --omit-groups")
        train, _, flags = schedule.samples(rows, set())
        report.update(
            training=[r["case_id"] for r in train],
            holdout=[],
            counterexamples=[],
            production=[x for x in flags if x not in (*mlir.PRINT, experiment.ALLOW)],
        )
    print(
        json.dumps(
            compare(
                rows,
                report,
                args.output,
                replay=synthetic if args.replay else None,
                sequences=args.sequence,
                omit_groups=args.omit_groups,
            )
        )
    )


if __name__ == "__main__":
    main()
