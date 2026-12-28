"""Select synthetic experiments by residual coverage and reduce their witnesses."""

from dataclasses import replace
from random import Random

from tqdm import tqdm

from .asm import assemble
from .storage_cases import indexed_patch, opcode_dispatch, routing, transfers
from .variations import variants


def candidates(seed):
    """Shuffle ties deterministically, independently from random program generation."""
    pool = [indexed_patch(), opcode_dispatch(), *routing(), *transfers(), *variants(seed)]
    Random(seed).shuffle(pool)
    return pool


def prioritize(pool, missing):
    """Choose the design sharing the most vocabulary with still missing signatures."""
    goals = [set(sig.replace("+", "/").split("/")) for sig in missing]
    return max(pool, key=lambda c: sum(len(goal.intersection(c.features)) for goal in goals))


def size(case):
    """Assembled code and data bytes."""
    _, labels = assemble(case.source, case.origin)
    return labels["end"] - labels["init"]


def cover(results, goals):
    """Prefer short witnesses. Remove redundant ones while preserving the union."""
    pending = sorted(results, key=lambda item: size(item[0]))
    chosen = []
    remaining = set(goals)
    while remaining:
        best = max(pending, key=lambda item: len(remaining.intersection(item[1]["signatures"])))
        remaining.difference_update(best[1]["signatures"])
        chosen.append(best)
        pending.remove(best)
    for item in reversed(chosen.copy()):
        others = set().union(*(set(r["signatures"]) for c, r in chosen if c != item[0]))
        if goals <= others:
            chosen.remove(item)
    return chosen


def shrink(case, report, goals, check):
    """Delete independent output stores while the checked lift still witnesses goals.

    Only the generated grammar's standalone, write-only hardware outputs can be
    removed. Labels, control flow, patched instructions and RAM stores stay intact.
    """
    trials = 0
    while True:
        lines = case.source.splitlines(keepends=True)
        stores = [i for i, line in enumerate(lines) if line.startswith("STA $D4")]
        if len(stores) < 2:
            break
        for i in tqdm(stores, desc=case.name, unit="store", leave=False):
            reduced = replace(case, source="".join(lines[:i] + lines[i + 1 :]))
            trial = check(reduced)
            trials += 1
            if trial is not None and goals.issubset(trial["signatures"]):
                case, report = reduced, trial
                break
        else:
            break
    return case, report, trials
