"""Semantic detail and eligible populations for a standalone storage inventory."""

from collections import Counter, defaultdict


def _storage(report):
    """Count structure members instead of their backing aggregate, excluding unused holes."""
    scratch = set(report["ssa_scratch"])
    carried, immutable = set(), set()
    size = duplicate = padding = nonscratch = classified = 0
    for row in report["layouts"][0]["storage"].values():
        if row["kind"] == "struct":
            continue
        holes = row.get("padding", ())
        if row["mutable"]:
            unused = sum(hi - lo + 1 for lo, hi in holes)
            padding += unused
            carried.update(row["scratch"])
            nonscratch += row["bytes"] - unused - len(row["scratch"])
            roles = set().union(*row["role_addresses"].values())
            classified += len(roles.difference(row["scratch"]))
        else:
            start = row["address"]
            runs = row.get("runs", [(start, start + row["bytes"])])
            at = (
                set(row["addresses"])
                if "addresses" in row
                else {a for lo, stop in runs for a in range(lo, stop)}
            )
            for lo, hi in holes:
                at.difference_update(range(lo, hi + 1))
            size += row["bytes"]
            padding += row["bytes"] - len(at)
            duplicate += len(immutable & at)
            immutable.update(at)
    return {
        "immutable_bytes": size,
        "duplicate_immutable_bytes": duplicate,
        "padding_bytes": padding,
        "nonscratch_bytes": nonscratch,
        "classified_nonscratch_bytes": classified,
        "scratch_bytes": len(carried | scratch),
        "ssa_scratch_bytes": len(scratch - carried),
    }


def _indices(view):
    if "indices" in view:
        return tuple(view["indices"])
    start = view["first_index"]
    return range(start, start + view["length"])


def _arrays(tables):
    """Count array uses and disjoint, co-indexed fields with identical logical index sets."""
    groups = defaultdict(list)
    complete = sparse = strided = candidates = 0
    for row in tables:
        view = row.get("storage", {})
        if row.get("kind") != "fixed" or "selector" not in view:
            continue
        candidates += 1
        proven = row["recovered"] and "length" in view
        groups[row["function"], view["selector"]].append(
            (view["base"], _indices(view) if proven else ())
        )
        complete += proven
        sparse += proven and "indices" in view
        strided += proven and view.get("stride", 1) > 1

    considered = records = fields = 0
    for uses in groups.values():
        bases = {base for base, _ in uses}
        if len(bases) < 2:
            continue
        considered += 1
        indices = uses[0][1]
        if len(indices) < 2 or any(other != indices for _, other in uses):
            continue
        if len({base + i for base in bases for i in indices}) == len(bases) * len(indices):
            records += 1
            fields += len(bases)
    return {
        "array_candidates": candidates,
        "array_views_recovered": complete,
        "sparse_array_accesses": sparse,
        "strided_array_accesses": strided,
        "record_groups_considered": considered,
        "record_groups_recoverable": records,
        "record_fields_recoverable": fields,
    }


def _indirect(report, tables):
    resolved = {
        row["view_id"]
        for row in tables
        if row["recovered"] and (row["kind"] == "table" or "length" in row["storage"])
    }
    slots = Counter()
    recovered = 0
    for use in report["region_uses"]:
        for origin in use["origins"]:
            if origin.get("indirect"):
                slot = origin["slot"]
                slots[slot] += 1
                if slot == "data" and not use["raw"]:
                    recovered += use["index"] is not None or origin["view_id"] in resolved
    return {
        "indirect_data_accesses": slots["data"],
        "indirect_views_recovered": recovered,
        "indirect_pointer_reads": slots["pointer_low"] + slots["pointer_high"],
        "indirect_unknown_slots": slots["unknown"],
    }


def analyze(report):
    """Return numeric subdivisions complementary to :func:`smc.metrics.recovery`."""
    semantic = report["semantic"]
    tables = semantic["tables"]
    io = Counter(r["form"] for r in report["io"])
    movements = Counter(r["role"] for r in report["movements"])
    rejected = Counter(r["reason"] for r in semantic["cursors"] if not r["recovered"])
    steps = Counter(r["kind"] for r in semantic["position_reads"] if r["recovered"])
    uses = Counter(k for sinks in report["operand_sinks"].values() for k in sinks)
    missing = sum(not sinks for sinks in report["operand_sinks"].values())
    smc = report["smc"]
    promoted = smc["scalars"] + smc["fields"]
    return {
        **_storage(report),
        **_arrays(tables),
        **_indirect(report, tables),
        "paired_words": sum(r["recovered"] and not r["computed"] for r in semantic["words"]),
        "paired_table_accesses": sum(r["recovered"] and r["kind"] == "table" for r in tables),
        "movement_candidates": report["movement_candidates"],
        "movements_recovered": movements.total(),
        **{
            f"movement_{k}": movements[k]
            for k in ("counter", "cursor", "flag", "latch", "accumulator", "sweep")
        },
        "indexed_objects": len(report["indexed_objects"]),
        **{f"io_{k}_sites": io[k] for k in ("named", "field", "group", "bank", "volatile_window")},
        **{
            f"cursor_rejected_{k}": rejected[k]
            for k in ("predicate", "address", "different_position", "sentinel", "unstable_position")
        },
        **{f"cursor_step_{k}": steps[k] for k in ("advance", "carry", "carry_trap")},
        "position_reads_without_step": len(semantic["position_reads"]) - steps.total(),
        "readable_smc_operands": promoted + smc["unlifted"],
        "promoted_smc_operands": promoted,
        "scalar_smc_operands": smc["scalars"],
        "field_smc_operands": smc["fields"],
        "unread_smc_operands": smc["unread"],
        "smc_operands_without_sink": missing,
        **(
            {
                "smc_store_only_operands": len(report["store_only_operands"]),
                "smc_unexplained_operands": missing - len(report["store_only_operands"]),
            }
            if "store_only_operands" in report
            else {}
        ),
        **{
            f"smc_sink_{k}": uses[k]
            for k in (
                "argument",
                "result",
                "predicate",
                "pointer",
                "selector",
                "store_data",
                "io_selector",
                "io_data",
            )
        },
        **{
            f"unlifted_smc_{k}": smc["bytes"].get(k, 0)
            for k in ("family", "indexed", "pointer", "unknown")
        },
    }
