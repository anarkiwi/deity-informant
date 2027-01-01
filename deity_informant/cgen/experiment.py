"""Record the lift's MLIR optimization stages and compare pass pipelines offline."""

import argparse
import json
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from llvm_irbridge import MLIR, record
from tqdm import tqdm

from . import mlir
from ..smc.exercise import exercise
from ..smc.playroutine import Case, cases
from ..smc.selection import candidates

ALLOW = "--allow-unregistered-dialect"


@contextmanager
def _intercept(hook):
    token = mlir.experiment.set(hook)
    try:
        yield
    finally:
        mlir.experiment.reset(token)


@contextmanager
def capture(directory, *, native=False):
    """Record all compiler stages and expose mlir-opt stages for schedule experiments."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    stages = []

    def save(prefix, argv, text):
        if native and not stages:
            manifest = mlir.toolchain(tuple(prefix)).manifest()
            (root / "toolchain.json").write_text(json.dumps(manifest, indent=2))
        stage = root / str(len(stages))
        stage.mkdir()
        stages.append(list(argv[1:]))
        (stage / "input.mlir").write_text(text)
        (stage / "flags.json").write_text(json.dumps(stages[-1]))
        result = mlir.invoke(prefix, argv, text)
        (stage / "baseline.mlir").write_text(result)
        return result

    extra = {"di-state": ("-time-passes", "-print-after-all")} if native else {}
    with record(root / "compiler", native=native, flags=extra), _intercept(save):
        yield stages


def _profile(text, pc):
    """Count operations at their instruction, retaining unlocated operations separately."""
    ops, sites = Counter(), Counter()
    for op in mlir.parse(text).walk():
        if pc is not None and op.pc != pc:
            continue
        name = op.name
        if name == "func.call":
            name += " " + op.prop("callee")
        site = "unknown" if op.pc is None else hex(op.pc)
        ops[name] += 1
        sites[f"{site} {name}"] += 1
    return ops, sites


def _delta(new, old):
    return {k: new[k] - old[k] for k in sorted(new.keys() | old.keys()) if new[k] != old[k]}


def pass_flags(flags):
    """Recover passes from a supported schedule capture in execution order."""
    if set(flags) - {*mlir.PIPELINE, ALLOW, "--remove-dead-values"}:
        raise ValueError("unsupported optimizer flags")
    return [x for x in flags if x not in (*mlir.PRINT, ALLOW)]


def flags_for(passes, flags):
    """Keep the dialect and output configuration fixed across schedules."""
    return ["mlir-opt", *([ALLOW] if ALLOW in flags else []), *passes, *mlir.PRINT]


def _trials(passes, pipelines, omit):
    if not pipelines:
        yield "input", []
        for i, flag in enumerate(passes):
            if omit:
                yield f"omit {i+1} {flag}", passes[:i] + passes[i + 1 :]
            else:
                yield f"after {i+1} {flag}", passes[: i + 1]
    for pipeline in pipelines:
        yield pipeline, [MLIR.module(pipeline).flag()]


def compare(stage, out, *, pipelines=(), omit=False, pc=None):
    """Compare successive prefixes or independent alternatives to the recorded pipeline."""
    prefix = mlir.runner(tools=("mlir-opt",))
    if prefix is None:
        raise RuntimeError("mlir-opt unavailable")
    flags = json.loads((stage / "flags.json").read_text())
    passes = pass_flags(flags)
    text = (stage / "input.mlir").read_text()
    baseline = (stage / "baseline.mlir").read_text()
    out.mkdir(parents=True, exist_ok=True)
    previous = _profile(baseline, pc)
    results = []
    for i, (label, trial) in enumerate(
        tqdm(list(_trials(passes, pipelines, omit)), unit="pipeline")
    ):
        args = flags_for(trial, flags)
        result = mlir.invoke(prefix, args, text)
        path = out / f"{i}.mlir"
        path.write_text(result)
        profile = _profile(result, pc)
        delta = _delta(profile[0], previous[0])
        row = {
            "label": label,
            "file": path.name,
            "passes": trial,
            "ops": dict(profile[0]),
            "changes": delta,
            "sites": _delta(profile[1], previous[1]),
            "identical": result == baseline,
        }
        results.append(row)
        changes = " ".join(f"{op} {n:+}" for op, n in delta.items())
        tqdm.write(f"{i} {label}  {profile[0].total()} ops  {changes}")
        if not omit and not pipelines:
            previous = profile
    (out / "report.json").write_text(json.dumps(results, indent=2))
    return results


@contextmanager
def substitute(stage, passes):
    """Replay one candidate inside the full lift, only at a matching recorded input."""
    target = int(stage.name)
    expected = json.loads((stage / "flags.json").read_text())
    index = 0
    observed = {}

    def run(prefix, argv, text):
        nonlocal index
        if index == target:
            if list(argv[1:]) != expected or text != (stage / "input.mlir").read_text():
                raise ValueError("MLIR stage changed, capture again")
            argv = flags_for(passes, expected)
        index += 1
        result = mlir.invoke(prefix, argv, text)
        if index == target + 1:
            if "--mem2reg" in expected and '"memref.alloca"(' in result:
                raise RuntimeError("unpromoted cells cannot be lowered to C")
            observed["output"] = result
        return result

    with _intercept(run):
        yield observed
    if index <= target:
        raise ValueError("translation did not reach recorded stage")


def main(argv=None):
    """Capture one checked witness or analyze a saved optimization stage."""
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(required=True, dest="command")
    capture_cmd = commands.add_parser("capture")
    capture_cmd.add_argument("case")
    capture_cmd.add_argument("directory", type=Path)
    capture_cmd.add_argument("--suite", type=Path)
    capture_cmd.add_argument(
        "--native", action="store_true", help="include per-pass timing and IR dumps"
    )
    analyze = commands.add_parser("compare")
    analyze.add_argument("stage", type=Path)
    analyze.add_argument("out", type=Path)
    analyze.add_argument("--pc", type=lambda x: int(x, 0))
    variants = analyze.add_mutually_exclusive_group()
    variants.add_argument("--pipeline", action="append", default=[])
    variants.add_argument("--omit", action="store_true")
    analyze.add_argument(
        "--check", type=int, help="replay candidate number on the recorded witness"
    )
    args = cli.parse_args(argv)
    if args.command == "capture":
        pool = (
            [Case(**row["case"]) for row in json.loads(args.suite.read_text())["retained"]]
            if args.suite
            else [*cases(), *candidates(0)]
        )
        case = next((x for x in pool if x.name == args.case), None)
        if case is None:
            cli.error("available cases: " + ", ".join(x.name for x in pool))
        with capture(args.directory, native=args.native) as stages:
            metrics = exercise(case)["metrics"]
        (args.directory / "case.json").write_text(
            json.dumps({"case": asdict(case), "metrics": metrics})
        )
        for i, flags in enumerate(stages):
            print(i, *(x for x in flags if x not in mlir.PRINT))
        return
    results = compare(args.stage, args.out, pipelines=args.pipeline, omit=args.omit, pc=args.pc)
    if args.check is not None:
        if not 0 <= args.check < len(results):
            cli.error("choose a candidate number from the report")
        case_path = args.stage.parent / "case.json"
        if not case_path.is_file():
            cli.error("use substitute() inside the original driver for a custom capture")
        saved = json.loads(case_path.read_text())
        with substitute(args.stage, results[args.check]["passes"]):
            metrics = exercise(Case(**saved["case"]))["metrics"]
        print("Verified replay, metric changes", _delta(metrics, saved["metrics"]))


if __name__ == "__main__":
    main()
