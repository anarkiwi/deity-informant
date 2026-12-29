"""Check representation policies by compiling and replaying generated programs."""

import argparse
from dataclasses import asdict
from pathlib import Path
from subprocess import SubprocessError

from stoneburner import decode, digest, encode
from stoneburner_mlir import Alternative, refine
from tqdm import tqdm

from . import planner, policy, selection
from .study import RECOVERY
from ..smc import playroutine, storage_cases
from ..smc.exercise import exercise

OBJECTIVES = {**RECOVERY, "raw_region_uses": "min", "unresolved": "min", "specific_updates": "max"}


def measure(case, rules):
    """Apply one policy only while translating its checked case."""
    token = selection.enabled.set(rules)
    try:
        with planner.capture() as records:
            metrics = exercise(case, timed=True)["metrics"]
    finally:
        selection.enabled.reset(token)
    if len(records) != 1 or metrics["plays"] != case.plays:
        raise ValueError("incomplete measurement")
    record = records[0]
    unresolved = {
        pc
        for view in record["views"]
        if view["rule"] == "fallback"
        for store in view["stores"]
        for pc in store["pcs"]
    }
    raw_sites = sorted(
        {
            pc
            for op in record["stages"]["plan"]
            if op["device"] and op["device"]["type"] == "Raw"
            for pc in op["copies"]
        }
    )
    moves = record["updates"]
    primary = {
        a: row["role"] for key in ("elements", "words", "cells") for a, row in moves[key].items()
    }
    specialized = {
        a: row["kind"]
        for a, row in record["recurrences"].items()
        if a in primary and row["kind"] != primary[a]
    }
    return {
        **metrics,
        "verified": 1,
        "unresolved": len(unresolved),
        "specific_updates": len(specialized),
        "output": record["output"],
        "unresolved_pcs": sorted(unresolved),
        "raw_pcs": raw_sites,
        "updates": specialized,
    }, record


def compare(case, rules, reference):
    """Reject losses per program and original site, before aggregating any gains."""
    try:
        result, _ = measure(case, rules)
    except (AssertionError, ValueError, SubprocessError, TimeoutError) as exc:
        return {"error": str(exc)}, ["replay"]
    losses = [
        k
        for k, direction in OBJECTIVES.items()
        if (result[k] - reference[k]) * (1 if direction == "max" else -1) < 0
    ]
    if set(result["unresolved_pcs"]) - set(reference["unresolved_pcs"]):
        losses.append("sites")
    if set(result["raw_pcs"]) - set(reference["raw_pcs"]):
        losses.append("raw_sites")
    if not reference["updates"].items() <= result["updates"].items():
        losses.append("updates")
    return result, losses


def _baseline(cases):
    before = {}
    clauses = set()
    for case in tqdm(cases, unit="program"):
        values, record = measure(case, None)
        before[case.name] = values
        clauses.update(choices for _, choices in policy.obligations(record) if choices)
        if values["specific_updates"]:
            clauses.add(frozenset(["recurrence"]))
    return before, clauses


def _requirements(paths, clauses):
    witnesses = set()
    for path in tqdm(paths, unit="checkpoint", disable=not paths):
        record = decode(path.read_bytes())
        planner.verify(record)
        witnesses.add(record["digest"])
        clauses.update(rules for _, rules in policy.obligations(record) if rules)
    return witnesses


def train(cases, budget, paths=()):
    """Minimize enabled rules with certified coverage and executable counterexamples."""
    cases = list(cases)
    before, clauses = _baseline(cases)
    witnesses = _requirements(paths, clauses)
    options = {
        r: {"off": Alternative((0,)), "on": Alternative((1,))}
        for r in sorted(frozenset().union(*clauses))
    }
    if not options:
        raise ValueError("no supported representations")
    trials = []
    ordered = sorted(clauses, key=lambda c: (len(c), sorted(c)))

    def evaluate(choices):
        rules = frozenset(k for k, v in choices.items() if v == "on")
        for clause in ordered:
            if not clause & rules:
                return {"choices": {k: "off" for k in sorted(clause)}, "reason": "uncovered clause"}
        trial = {"rules": sorted(rules), "cases": {}}
        trials.append(trial)
        for case in tqdm(cases, unit="program", leave=False):
            result, losses = compare(case, rules, before[case.name])
            trial["cases"][case.name] = result
            if losses:
                return {"choices": choices, "case": case.name, "losses": losses}
        return None

    state = refine(options, evaluate, budget=budget)
    return {"baseline": before, "trials": trials, "checkpoints": sorted(witnesses), **state}


def study(output, development, holdout, budget=32, *, checkpoints=()):
    """Freeze the development decision before measuring a disjoint holdout."""
    development, holdout = list(development), list(holdout)
    all_cases = development + holdout
    if not development or not holdout or len({c.name for c in all_cases}) != len(all_cases):
        raise ValueError("expected disjoint named programs")
    if {c.source for c in development} & {c.source for c in holdout}:
        raise ValueError("duplicate source across split")
    output.mkdir(parents=True, exist_ok=False)
    result = train(development, budget, checkpoints)
    result["inputs"] = {c.name: digest(encode(asdict(c))) for c in all_cases}
    (output / "development.json").write_bytes(encode(result))
    if "plan" not in result:
        return result
    rules = frozenset(k for k, v in result["plan"]["selected"].items() if v == "on")
    checks = {}
    for case in tqdm(holdout, unit="held-out"):
        reference, _ = measure(case, None)
        candidate, losses = compare(case, rules, reference)
        checks[case.name] = {"reference": reference, "candidate": candidate, "losses": losses}
    result.update(holdout=checks, accepted=all(not row["losses"] for row in checks.values()))
    (output / "result.json").write_bytes(encode(result))
    return result


def main(argv=None):
    """Exercise the progressive grammar and hold out storage routing families."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--budget", type=int, default=32)
    parser.add_argument("--checkpoints", type=Path, nargs="+", default=[])
    args = parser.parse_args(argv)
    result = study(
        args.output,
        playroutine.cases(),
        [*storage_cases.routing(), *storage_cases.transfers()],
        args.budget,
        checkpoints=args.checkpoints,
    )
    if not result.get("accepted"):
        raise SystemExit("no confirmed policy")
    print(result["plan"]["selected"])


if __name__ == "__main__":
    main()
