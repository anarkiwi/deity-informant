"""Translation cost: what the printed ``.c`` holds per original instruction and per check
(``info["emission"]``, *Translation cost*), from the markers that survive printing."""

from __future__ import annotations

from collections import Counter

from . import marks

#: Guards a deopt tests with no check call of its own, of an address: a check at its trap.
TRAP_CHECKS = ("index", "zone", "stack")


def emission(mod, order, trap_info):
    """``(info["emission"], line)`` of a printed ``.c``: ``order`` the marker records
    surviving in text order; ``line(record)`` the ``(number, file)`` of its ``#line``."""
    recs = mod.marks.recs

    def pcs_of(fn, pc):
        return [q for q in mod.copies_of(fn, pc) if q]

    checks, index, traps = [], {}, Counter()
    with_op = {recs[j][4] for j in order if recs[j][0] == "check"}
    for j in order:
        rec = recs[j]
        if rec[0] == "trap":
            traps[rec[1]] += 1
            meta = trap_info.get(rec[1]) or {}
            for g in (g for g in meta.get("guards", ()) if g["kind"] in TRAP_CHECKS):
                if rec[1] not in with_op:
                    index.setdefault(j, len(checks))
                    checks.append({"kind": g["kind"], "at": g["at"], "trap": rec[1]})
        if rec[0] != "check":
            continue
        _, kind, o, _, k = rec
        index[j] = len(checks)
        checks.append({"kind": kind, "at": o.pc, "trap": k})
    info = {
        "copies": marks.copies(recs, order, pcs_of),
        "checks": checks,
        "traps": dict(sorted(traps.items())),
    }

    def line(j):
        rec = recs[j]
        if rec[0] == "pc":
            return next(o.pc for o in rec[4] if o.pc), "6502"
        if rec[0] == "check":
            return index[j] + 1, "check"
        if rec[0] == "arm":
            return line(rec[1])
        if rec[0] == "trap":
            return rec[1] + 1, "trap"
        return 1, rec[1]

    return info, line


def sites(info):
    """``[(kind, pc, detail)]``: the cost sites of ``info["emission"]`` (*Translation cost*),
    ``E1`` per printed copy of an instruction past its first, ``E2`` per trap path past one
    per check."""
    out = [
        ("E1", pc, f"copy {i} of {n}") for pc, n in info["copies"].items() for i in range(2, n + 1)
    ]
    per, at = Counter(c["trap"] for c in info["checks"]), {}
    for c in info["checks"]:
        at.setdefault(c["trap"], c["at"])
    for k, n in info["traps"].items():
        for i in range(per[k] + 1, n + 1) if per[k] else ():
            out.append(("E2", at[k], f"trap({k}) path {i} of {n}"))
    return out


def trap_after(values, op):
    """Find a trap reached by branching on a checked value through pure SSA operations."""
    work, seen = list(op.res), set()
    blocks = {b.name: b for b in values.blocks}
    while work:
        value = work.pop()
        if value in seen:
            continue
        seen.add(value)
        for user in values.users.get(value, ()):
            if user.name == "cf.cond_br":
                targets = (child for name in user.succs for child in blocks[name].ops)
                trap = next(
                    (
                        child
                        for child in targets
                        if child.name == "func.call" and child.prop("callee") == "@trap"
                    ),
                    None,
                )
                if trap:
                    return values.const_of(trap.args[0])
            elif (
                user.name.startswith("arith.")
                or user.name in ("memref.load", "ub.poison")
                or user.prop("callee") == "@codechk"
            ):
                work.extend(user.res)
    return None
