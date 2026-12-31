"""Collect a scorecard for one certified init/play translation."""

import gateburner as gb
from deity_informant_6502.isa import bus_roles

from ..cgen import cost
from . import audit, metrics, semantics, structure


def weighted(report, visits):
    """Weight source sites by play PC visits, counting each represented copy once per site."""
    result = {}
    for name, rows in report["semantic"].items():
        count = recovered = missing = 0
        for row in rows:
            pcs = set(row.get("pcs", ())) - {None}
            weight = sum(visits[pc] for pc in pcs)
            count += weight
            recovered += weight * row["recovered"]
            missing += not pcs
        result.update(
            {
                f"{name}_visits": count,
                f"{name}_recovered_visits": recovered,
                f"{name}_without_pc": missing,
            }
        )
    for form in ("named", "field", "group", "bank", "volatile_window", "raw"):
        result[f"io_{form}_visits"] = sum(
            visits[pc] for row in report["io"] if row["form"] == form for pc in set(row["pcs"])
        )
    return result


def measure(result, image, entries, calls, volatile, proof, *, sensitive=(), start=None):
    """Extend metrics.measure for a checked, single-state, inventory-enabled lift."""
    if (
        not calls
        or calls[0][0] != "init"
        or len(calls) != result.calls
        or any(call != ("play", 0) for call in calls[1:])
    ):
        raise ValueError("expected checked init followed by play(0) calls")
    info = result.info
    start = image if start is None else start
    report = info["inventory"]
    peak = gb.high_water() // 1024
    checks, visits = audit.replay(
        result, image, entries, calls, volatile, proof, sensitive, structure.guard_lines(result.c)
    )
    traps = info["trap_info"].values()
    guards = [g for t in traps for g in t["guards"]]
    artifacts = [kind for kind, _, _ in cost.sites(info["emission"])]
    return {
        "extra_instruction_copies": artifacts.count("E1"),
        "extra_trap_paths": artifacts.count("E2"),
        "status_entries": len(info["status"]),
        **{f"word_idiom_{k}": v for k, v in info["idioms"].items()},
        **{f"guard_{k}": v for k, v in info["trap_kinds"].items()},
        **checks,
        **weighted(report, visits),
        **io_roles(
            report["io"], {pc: (proof.fetches or {}).get(pc, (start[pc],)) for pc in proof.executed}
        ),
        **report["address_projection"],
        **semantics.analyze(report),
        **structure.analyze(
            result.c, storage=report["layouts"][0]["storage"], fetches=proof.fetches or {}
        ),
        "traps": len(traps),
        "proven_traps": sum(t["proven"] for t in traps),
        "guards": len(guards),
        "guards_at_visited_pcs": sum(bool(visits[g["at"]]) for g in guards),
        "folded_copies": info["structure"]["folded"],
        "play_instructions": visits.total(),
        "play_pcs": len(visits),
        "process_peak_kib": peak,
        "translation_seconds": result.seconds,
        **{f"phase_{k}_seconds": v for k, v in info["times"].items()},
        **{f"native_{k}_seconds": v for k, v in info["phase_times"].items()},
        "cpu_ns": metrics.play_time(result, image, len(calls) - 1),
    }


def io_roles(sites, forms):
    """Classify inventory sites only when all possible instruction accesses agree."""
    counts = {
        f"io_{role}_{kind}_sites": 0
        for role in ("bus", "data", "unknown")
        for kind in ("read", "write")
    }
    for row in sites:
        direction = row["operation"].rsplit("_", 1)[-1]
        roles = set()
        for pc in row["pcs"]:
            opcodes = forms.get(pc)
            if not opcodes:
                roles.add("unknown")
            for opcode in opcodes or ():
                roles.update(bus_roles(opcode, direction) or ("unknown",))
        role = row.get("access_role")
        if role is None:
            role = next(iter(roles)) if len(roles) == 1 else "unknown"
        counts[f"io_{role}_{direction}_sites"] += 1
    return counts
