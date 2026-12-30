"""Build a reproducible regression corpus from certified machine access signatures."""

import argparse
import json
from dataclasses import asdict, dataclass, field
from itertools import tee
from pathlib import Path

from tqdm import tqdm

from .. import batch
from ..cgen.infojson import plain
from . import selection
from .exercise import exercise
from .playroutine import PROGRESSION, Case, cases


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _target(paths):
    wanted = set()
    for path in paths:
        data = _read(path)
        wanted.update(data.get("evidence", data.get("inventory", data))["signatures"])
    return wanted


def _check(case):
    try:
        return exercise(case), None
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return None, f"{type(exc).__name__}: {exc}"


@dataclass
class _Run:
    wanted: set
    minimize_requested: bool = False
    results: list = field(default_factory=list)
    covered: set = field(default_factory=set)
    failed: list = field(default_factory=list)
    history: list = field(default_factory=list)
    deltas: dict = field(default_factory=dict)

    def record(self, case, outcome):
        """Keep the exact source of every failed attempt, including reductions."""
        report, error = outcome
        if error:
            self.failed.append({"case": asdict(case), "error": error})
        return report

    def check(self, case):
        return self.record(case, _check(case))

    def measure(self, inputs, args, total):
        inputs, jobs = tee(inputs)
        outcomes = batch.run(
            _check,
            (c for c, _ in jobs),
            args=args,
            unit="routine",
            total=total,
            label=lambda case: case.name,
        )
        for (case, expected), outcome in zip(inputs, outcomes, strict=True):
            self.attempt(case, self.record(case, outcome), expected)

    def attempt(self, case, report, expected=None):
        observed = set(report["signatures"]) if report else set()
        gained = observed - self.covered
        self.history.append(
            {
                "name": case.name,
                "matched": sorted(gained & self.wanted),
                "source_bytes": selection.size(case) if report else None,
            }
        )
        if report is None:
            return
        self.covered.update(observed)
        if gained or expected is not None or self.minimize_requested:
            self.results.append((case, report))
        if expected is not None:
            previous = set(expected["signatures"])
            if observed != previous:
                self.failed.append(
                    {
                        "case": asdict(case),
                        "missing": sorted(previous - observed),
                        "added": sorted(observed - previous),
                    }
                )
            before = expected.get("metrics", {})
            self.deltas[case.name] = {
                k: v - before[k] for k, v in report.get("metrics", {}).items() if k in before
            }

    def adapt(self, seed, budget):
        pool = selection.candidates(seed)
        for _ in tqdm(range(min(len(pool), budget)), unit="variant"):
            remaining = self.wanted - self.covered
            if not remaining:
                break
            case = selection.prioritize(pool, remaining)
            pool.remove(case)
            self.attempt(case, self.check(case))

    def minimize(self, goals):
        """Reduce a cover, preserving the target signatures unique to each witness."""
        chosen = selection.cover(self.results, goals)
        trials = 0
        for i, (case, report) in enumerate(chosen):
            others = set().union(
                *(set(r["signatures"]) for j, (_, r) in enumerate(chosen) if i != j)
            )
            reduced, observed, n = selection.shrink(case, report, goals - others, self.check)
            chosen[i] = (reduced, observed)
            trials += n
        self.results = selection.cover(chosen, goals)
        return trials

    def output(self, replay):
        retained = []
        seen = set()
        for case, report in self.results:
            new = set(report["signatures"]) - seen
            if new or replay:
                retained.append(
                    {
                        "case": asdict(case),
                        "new": sorted(new),
                        "evidence": report,
                        "source_bytes": selection.size(case),
                    }
                )
                seen.update(new)
        return {
            "schema": 3,
            "attempted": len(self.history),
            "history": self.history,
            "retained": retained,
            "failed": self.failed,
            "deltas": self.deltas,
            "signatures": sorted(seen),
            "matched": sorted(self.wanted & seen),
            "missing": sorted(self.wanted - seen),
        }


def _replay(run, args):
    old = _read(args.replay)
    if old.get("schema") != 3:
        raise ValueError("expected a schema 3 machine access corpus")
    run.wanted.update(old["matched"] + old["missing"])
    inputs = [(Case(**row["case"]), row["evidence"]) for row in old["retained"]]
    inputs.extend((Case(**row["case"]), None) for row in old["failed"] if "error" in row)
    run.measure(inputs, args, len(inputs))


def main(argv=None):
    """Write a corpus or check a saved corpus against the current translator."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=0)
    parser.add_argument("--target", type=Path, action="append", default=[])
    parser.add_argument(
        "--adaptive",
        type=int,
        default=0,
        metavar="BUDGET",
        help="additional target-directed trials",
    )
    parser.add_argument(
        "--minimize", action="store_true", help="reduce witnesses for matched target signatures"
    )
    parser.add_argument(
        "--require-coverage", action="store_true", help="fail on missing target signatures"
    )
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    batch.add_arguments(parser)
    args = parser.parse_args(argv)
    run = _Run(_target(args.target), args.minimize)
    if args.adaptive < 0 or args.rounds < 0:
        parser.error("budgets must be nonnegative")
    if args.replay:
        if args.minimize or args.adaptive or args.rounds:
            parser.error("replay requires unchanged cases")
        _replay(run, args)
        result = run.output(True)
    else:
        if (args.adaptive or args.minimize) and not run.wanted:
            parser.error("adaptive generation and minimization need a nonempty target")
        inputs = ((case, None) for case in cases(args.seed, args.rounds))
        run.measure(inputs, args, len(PROGRESSION) + args.rounds)
        if args.adaptive:
            run.adapt(args.seed, args.adaptive)
        trials = (
            run.minimize(
                (run.wanted | {"smc/operand", "smc/opcode", "operand/unlifted"}) & run.covered
            )
            if args.minimize
            else 0
        )
        result = run.output(False)
        result.update(seed=args.seed, rounds=args.rounds, adaptive=args.adaptive, reductions=trials)
    args.out.write_text(
        json.dumps(plain(result), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"{result['attempted']} attempted, {len(result['retained'])} retained, "
        f"{len(result['failed'])} failed, "
        f"{len(result['matched'])}/{len(run.wanted)} target signatures"
    )
    return int(bool(result["failed"] or (args.require_coverage and result["missing"])))


if __name__ == "__main__":
    raise SystemExit(main())
