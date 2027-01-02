"""Record the compiler calls of a lift and compare pass pipelines at one of them offline."""

import argparse
import json
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from llvm_irbridge import MLIR, Pipeline, record, substitute
from tqdm import tqdm

from deity_informant.cgen import llvmopt, mlir
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case, cases
from deity_informant.smc.selection import candidates

#: The files of a recorded call that hold a stage's MLIR.
FILES = {"input": "input", "baseline": "stdout"}


@dataclass(frozen=True)
class Stage:
    """A recorded call of ``mlir-opt`` with a pass pipeline."""

    path: Path
    pipeline: Pipeline
    #: Its arguments other than the pipeline, which every trial keeps.
    rest: tuple

    @classmethod
    def load(cls, path):
        """The stage recorded under ``path``, None for a call without an MLIR pipeline."""
        path = Path(path)
        argv = json.loads((path / "command.json").read_text())["argv"]
        pipeline = Pipeline.of(argv)
        if pipeline is None or pipeline.tool != "mlir-opt":
            return None
        return cls(path, pipeline, tuple(a for a in argv[1:] if Pipeline.of([a]) is None))

    @property
    def passes(self):
        """The names of its passes in order, which only a flat module pipeline has."""
        steps = self.pipeline.steps
        if self.pipeline.anchor != "builtin.module" or not all(isinstance(s, str) for s in steps):
            raise ValueError("expected flat module passes")
        return steps

    def text(self, key):
        """Its ``input`` or ``baseline`` MLIR."""
        return (self.path / FILES[key]).read_bytes().decode()

    def command(self, pipeline):
        """The stage of :meth:`llvm_irbridge.Toolchain.stream` running ``pipeline`` instead."""
        return ("mlir-opt", pipeline, *self.rest)


def stages(directory):
    """The stages of the recording under ``directory``, in call order."""
    calls = (p for p in Path(directory).iterdir() if p.is_dir() and p.name.isdecimal())
    found = map(Stage.load, sorted(calls, key=lambda p: int(p.name)))
    return [stage for stage in found if stage is not None]


def optimizer():
    """The toolchain of ``mlir-opt`` alone."""
    tools = mlir.runner(tools=("mlir-opt",))
    if tools is None:
        raise RuntimeError("mlir-opt unavailable")
    return tools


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


def _trials(passes, pipelines, omit):
    if not pipelines:
        yield "input", ()
        for i, name in enumerate(passes):
            if omit:
                yield f"omit {i+1} {name}", passes[:i] + passes[i + 1 :]
            else:
                yield f"after {i+1} {name}", passes[: i + 1]
    for text in pipelines:
        yield text, Pipeline.parse("mlir-opt", f"builtin.module({text})").steps


def compare(stage, out, *, pipelines=(), omit=False, pc=None):
    """Compare successive prefixes or independent alternatives to the recorded pipeline."""
    tools = optimizer()
    stage = Stage.load(stage)
    if stage is None:
        raise ValueError("expected a recorded mlir-opt pipeline")
    text, baseline = stage.text("input"), stage.text("baseline")
    out.mkdir(parents=True, exist_ok=True)
    previous = _profile(baseline, pc)
    results = []
    for i, (label, steps) in enumerate(
        tqdm(list(_trials(stage.passes, pipelines, omit)), unit="pipeline")
    ):
        trial = MLIR.module(*steps)
        result = tools.stream([stage.command(trial)], text, timeout=None)
        path = out / f"{i}.mlir"
        path.write_text(result)
        profile = _profile(result, pc)
        delta = _delta(profile[0], previous[0])
        row = {
            "label": label,
            "file": path.name,
            "pipeline": trial.render(),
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
        with record(args.directory, native=args.native, flags=llvmopt.TRACE if args.native else {}):
            metrics = exercise(case)["metrics"]
        (args.directory / "case.json").write_text(
            json.dumps({"case": asdict(case), "metrics": metrics})
        )
        for stage in stages(args.directory):
            print(stage.path.name, stage.pipeline.render())
        return
    results = compare(args.stage, args.out, pipelines=args.pipeline, omit=args.omit, pc=args.pc)
    if args.check is not None:
        if not 0 <= args.check < len(results):
            cli.error("choose a candidate number from the report")
        case_path = args.stage.parent / "case.json"
        if not case_path.is_file():
            cli.error(
                "use llvm_irbridge.substitute inside the original driver for a custom capture"
            )
        saved = json.loads(case_path.read_text())
        trial = Pipeline.parse("mlir-opt", results[args.check]["pipeline"])
        with substitute(args.stage, trial):
            metrics = exercise(Case(**saved["case"]))["metrics"]
        print("Verified replay, metric changes", _delta(metrics, saved["metrics"]))


if __name__ == "__main__":
    main()
