"""Compare reference, checked IR replay and compiled C across the flat Z80 corpus."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from deity_informant_z80 import Z80, corpus, reference
from tqdm import tqdm

from deity_informant.portable import Program
from deity_informant.portable_replay import compiled


def _check(run, case, expected, **options):
    result = run(
        case.memory,
        case.registers,
        case.entry,
        case.stop,
        limit=case.limit,
        inputs=case.inputs,
        **options,
    )
    for attr in ("pc", "steps", "registers", "memory", "ports"):
        if getattr(result, attr) != getattr(expected, attr):
            raise AssertionError(f"{case.name}: {run.__qualname__} disagrees on {attr}")
    return result


def _coverage(static, program, counts, group):
    graph = program.graph()
    conditional = {edge.source for edge in graph.edges if edge.transfer == "cbranch"}
    targets = defaultdict(set)
    for site, pc in counts:
        targets[site].add(pc)
    return {
        "code": sha256(group[0].code).hexdigest(),
        "origin": group[0].origin,
        "cases": [c.name for c in group],
        "static_sites": len(static.instructions),
        "lifted_variants": len(graph.instructions),
        "executed_variants": len(targets),
        "transfers": len(counts),
        "steps": sum(counts.values()),
        "conditional_sites": len(conditional),
        "multi_target_conditions": sum(len(targets.get(site, ())) > 1 for site in conditional),
        "unvisited": [
            [i.site.pc.offset, i.site.variant] for i in graph.instructions if i.site not in targets
        ],
    }


def _exercise(group, native):
    program = Program(Z80, register_bytes=corpus.REGISTERS.size, fetch_bytes=4)
    static = program.discover(
        group[0].memory, [c.entry for c in group], stops=[c.stop for c in group]
    )
    counts = Counter()

    def observe(site, access, addr, _value):
        if access is None:
            counts[site, addr] += 1

    runs = []
    for case in group:
        ref = reference.run(case)
        actual = _check(program.run, case, ref, discover=True, observe=observe)
        if case.expected is not None:
            start, expected = case.expected
            if actual.memory[start : start + len(expected)] != expected:
                raise AssertionError(f"{case.name}: output contract failed")
        runs.append((case, actual))
    for case, expected in runs:
        _check(program.run, case, expected)
    if native:
        with compiled(program) as runner:
            for case, expected in runs:
                _check(runner.run, case, expected)
    return _coverage(static, program, counts, group)


def exercise(cases, *, native=True, progress=True):
    """Lift all observed variants of each binary, then freeze and check every input."""
    groups = defaultdict(list)
    for case in cases:
        groups[case.origin, case.code].append(case)
    return [
        _exercise(group, native)
        for group in tqdm(
            groups.values(), desc="Lift and replay", unit="program", disable=not progress
        )
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, help="include prepared ZX0, z88dk and SDCC inputs")
    parser.add_argument("--ir-only", action="store_true")
    parser.add_argument("--report", type=Path, help="write per-program coverage as JSON")
    parser.add_argument("--case", action="append", help="replay a named input")
    parser.add_argument("--seed", action="append", type=int, help="generate a workload per seed")
    parser.add_argument("--depth", type=int, default=4, help="byte operations per generated body")
    args = parser.parse_args(argv)
    cases = list(corpus.synthetic())
    try:
        for seed in dict.fromkeys(args.seed or [0]):
            cases.extend(corpus.generated(seed, args.depth))
    except ValueError as error:
        parser.error(str(error))
    if args.cache:
        cases.extend(corpus.zx0(args.cache))
        cases.extend(corpus.sdcc(args.cache))
        cases.extend(corpus.libc(args.cache))
    if args.case:
        missing = set(args.case).difference(c.name for c in cases)
        if missing:
            parser.error(f"unknown inputs {sorted(missing)}")
        cases = [c for c in cases if c.name in args.case]
    reports = exercise(cases, native=not args.ir_only)
    if args.report:
        args.report.write_text(json.dumps(reports, indent=2) + "\n")
    sites = sum(r["lifted_variants"] for r in reports)
    steps = sum(r["steps"] for r in reports)
    print(f"{len(cases)} inputs, {sites} instruction variants, {steps} reference instructions")


if __name__ == "__main__":
    main()
