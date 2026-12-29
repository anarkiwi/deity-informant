"""Find minimal representation rule sets over frozen, verified checkpoints."""

import argparse
from pathlib import Path

from stoneburner import Ledger, decode, encode, protected_batch, protected_coordinates
from stoneburner.exact import PROTECTED
from stoneburner_mlir import Alternative, discover_facts, extract
from tqdm import tqdm

from . import planner


def obligations(checkpoint):
    """Require coverage of every occurrence before crediting a source site."""
    for view in checkpoint["views"]:
        rules = frozenset(view["choices"]) - {"fallback"}
        for store in view["stores"]:
            for pc in store["pcs"]:
                yield ("store", pc), rules
    for op in checkpoint["stages"]["plan"]:
        device = op["device"]
        if device:
            rule = device["type"]
            for pc in op["copies"]:
                yield ("write" if op["write"] else "read", pc), (
                    frozenset() if rule == "Raw" else frozenset([rule])
                )


def minimum(clauses):
    """Each distinct obligation activates one shared implementation."""
    options = {}
    for index, clause in enumerate(sorted(set(clauses) - {frozenset()}, key=sorted)):
        options[f"site/{index}"] = {
            rule: Alternative((0,), children=(rule,)) for rule in sorted(clause)
        }
        for rule in sorted(clause):
            options[rule] = {"enable": Alternative((1,))}
    plan = extract(options)
    return sorted(site for site in plan["selected"] if not site.startswith("site/"))


def observations(record):
    """Probe whether structural features distinguish checked view decisions."""
    for i, view in enumerate(record["views"]):
        targets = view["targets"]
        stores = view["stores"]
        facts = {
            "anchored": view["anchor"] in targets,
            "multiple_targets": len(targets) > 1,
            "multiple_stores": len(stores) > 1,
            "has_store": bool(stores),
            "same_base": all(row["base"] == view["anchor"] for row in stores),
            "updates": ",".join(sorted({row["update"] or "other" for row in stores})),
        }
        yield f"{record['digest']}/{i}", (facts, view["rule"])


def missing(rows, rules):
    """Keep the original PC as a counterexample when any occurrence is unresolved."""
    return sorted({site for site, choices in rows if not choices.intersection(rules)})


def study(paths, output):
    """Compare full coverage, rule removals and minimal covers on each input."""
    cases, probes = {}, {}
    for path in tqdm(paths, unit="checkpoint"):
        record = decode(path.read_bytes())
        planner.verify(record)
        if "views" not in record:
            raise ValueError("capture representation decisions first")
        probes.update(observations(record))
        cases[record["digest"]] = list(obligations(record))
    clauses = {rules for rows in cases.values() for _, rules in rows}
    full = frozenset().union(*clauses)
    if not full:
        raise ValueError("no supported representations")
    minimal = minimum(clauses)
    arms = {"full": full, **{"omit-" + r: full - {r} for r in sorted(full)}}
    if set(minimal) != full:
        arms["minimum"] = frozenset(minimal)
    metrics = {"unresolved": "min", "rules": "min"}
    plan = {
        "project": "di-representations",
        "scope": "development",
        "budget": len(arms),
        "protocol": {PROTECTED: metrics, "arms": {k: sorted(v) for k, v in arms.items()}},
        "coordinates": protected_coordinates(metrics),
        "units": sorted(cases),
        "gates": [],
    }
    failures = {
        key: {arm: missing(rows, rules) for arm, rules in arms.items()}
        for key, rows in cases.items()
    }
    results = {
        key: {
            arm: {"unresolved": {"sites": len(sites)}, "rules": {"enabled": len(arms[arm])}}
            for arm, sites in row.items()
        }
        for key, row in failures.items()
    }
    output.mkdir(parents=True, exist_ok=True)
    with Ledger(output / "ledger.sqlite") as ledger:
        report = protected_batch(ledger, output, plan, "full", results)
    result = {
        "discovery": discover_facts(probes) if probes else None,
        "minimal": minimal,
        "missing": failures,
        "report": report,
    }
    (output / "result.json").write_bytes(encode(result))
    return result


def main(argv=None):
    """Write a protected Stoneburner study to a new directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args(argv)
    print(study(args.paths, args.output)["minimal"])


if __name__ == "__main__":
    main()
