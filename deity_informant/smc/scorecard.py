"""Score certified lifts by input, player and matched workload."""

import argparse
import csv
import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from pypsid import PSID_MAGIC, SidFile

from .. import batch
from ..cgen.infojson import plain
from . import exercise
from .playroutine import Case, cases

# Numerator, eligible population. Empty populations have no rate.
_RATES = {
    "named_bus_read_fraction": ("c_named_io_bus_reads", "c_io_bus_reads"),
    "named_bus_write_fraction": ("c_named_io_bus_writes", "c_io_bus_writes"),
    "named_field_fraction": ("c_named_field_accesses", "c_field_accesses"),
    "named_write_fraction": ("c_named_io_writes", "c_io_writes"),
    "named_read_fraction": ("c_named_io_reads", "c_io_reads"),
    "word_recovery": ("words_recovered", "words_considered"),
    "paired_table_fraction": ("paired_table_accesses", "tables_considered"),
    "paired_word_fraction": ("paired_words", "words_considered"),
    "table_recovery": ("tables_recovered", "tables_considered"),
    "cursor_recovery": ("cursors_recovered", "cursors_considered"),
    "array_recovery": ("array_views_recovered", "array_candidates"),
    "record_recovery": ("record_groups_recoverable", "record_groups_considered"),
    "transition_recovery": ("movements_recovered", "movement_candidates"),
    "indirect_recovery": ("indirect_views_recovered", "indirect_data_accesses"),
    "live_coverage": ("checked_live_bytes", "live_bytes"),
    "nonscratch_classification": ("classified_nonscratch_bytes", "nonscratch_bytes"),
    "live_classification": ("classified_live_bytes", "live_bytes"),
    "scratch_promotion": ("ssa_scratch_bytes", "scratch_bytes"),
    "smc_promotion": ("promoted_smc_operands", "readable_smc_operands"),
    "block_coverage": ("blocks_covered", "blocks"),
    "edge_coverage": ("edges_covered", "edges"),
    "guard_pc_coverage": ("guards_at_visited_pcs", "guards"),
    "guard_line_coverage": ("guard_lines_covered", "guard_lines"),
    "projection_coverage": ("projected_sites", "address_sites"),
    "exact_projection_fraction": ("exact_address_sites", "projected_sites"),
    **{
        f"{k}_visit_recovery": (f"{k}_recovered_visits", f"{k}_visits")
        for k in ("words", "tables", "cursors", "position_reads")
    },
}
_COSTS = {
    "anonymous_local_fraction": ("c_anonymous_locals", "c_locals"),
    "anonymous_parameter_fraction": ("c_anonymous_parameters", "c_parameters"),
    "unresolved_scalar_global_fraction": ("c_unresolved_scalar_globals", "c_scalar_globals"),
    "unresolved_smc_fraction": ("c_unresolved_smc_bytes", "c_stored_smc_bytes"),
    "unresolved_scalar_smc_fraction": ("c_unresolved_scalar_smc_bytes", "c_scalar_smc_bytes"),
    "anonymous_view_fraction": ("c_anonymous_state_views", "c_state_views"),
    "generic_array_fraction": ("c_generic_array_accesses", "c_array_accesses"),
    "rejoin_fraction": ("c_word_rejoins", "c_word_joins"),
    "loop_rejoins_per_pc": ("c_loop_word_rejoins", "executed_instructions"),
    "operators_per_address": ("c_io_address_ops", "c_io_addresses"),
    **{
        f"{k}_per_pc": (f"c_{k}", "executed_instructions")
        for k in (
            "source_bytes",
            "body_tokens",
            "functions",
            "single_call_helpers",
            "anonymous_locals",
            "temporaries",
            "temp_redefinitions",
            "cyclomatic",
            "expressions",
        )
    },
    "text_per_pc": ("text_bytes", "executed_instructions"),
    "statements_per_pc": ("c_statements", "executed_instructions"),
    "blocks_per_instruction": ("block_visits", "reference_instructions"),
    "bytes_per_live_byte": ("mutable_bytes", "live_bytes"),
    "cpu_ns_per_play": ("cpu_ns", "plays"),
    **{
        f"{k}_per_statement": (f"c_{k}", "c_statements")
        for k in ("masks", "shifts", "casts", "gotos")
    },
}
_LOWER = set(_COSTS) | set("""
unmapped_live_bytes unclassified_globals unclassified_fields unlifted_smc_operands raw_io_sites
fragmented_words unresolved_cursors unresolved_table_reads raw_region_uses unmirrored unbounded
overruns unknown_access unclassified_computed_words indexed_accesses_without_storage_identity
excess_targets omitted_targets text_bytes block_visits mutable_bytes padding_bytes
duplicate_immutable_bytes extra_instruction_copies extra_trap_paths
c_anonymous_locals c_anonymous_parameters c_anonymous_state_views c_unresolved_scalar_globals
c_unresolved_smc_bytes c_unresolved_scalar_smc_bytes smc_unexplained_operands
c_redundant_casts c_redundant_masks c_redundant_flag_tests c_max_io_address_ops
c_word_rejoins c_loop_word_rejoins c_generic_array_accesses c_io_data_accesses
c_gotos c_irreducible_regions c_duplicate_functions c_duplicate_blocks c_max_nesting
c_max_cyclomatic c_max_expression_depth cpu_ns translation_seconds process_peak_kib
""".split())


def _key(row):
    return (row["sha256"], int(row["song"]), int(row["plays"]))


def _index(rows):
    result = {}
    for row in rows:
        key = _key(row)
        if key in result:
            raise ValueError(f"duplicate workload {key}")
        result[key] = row
    return result


def _values(row):
    if row.get("error") or row.get("stage", "done") != "done":
        return {}
    raw = row["metrics"]
    plays = int(row["plays"])
    expected = plays + 1
    if (
        plays <= 0
        or row.get("calls", raw.get("checked_calls")) != expected
        or raw.get("checked_calls", expected) != expected
        or raw.get("plays", plays) != plays
    ):
        raise ValueError(f"unverified call count for {_key(row)}")
    if (
        raw.get("unmapped_live_bytes")
        or raw.get("checked_live_bytes") != raw.get("live_bytes")
        or raw.get("sanitized_calls", expected) != expected
    ):
        raise ValueError(f"incomplete live state or sanitizer replay for {_key(row)}")
    values = {**raw, "plays": plays}
    for key in ("unbounded", "unknown_access", "overruns", "unmirrored", "traps"):
        if key in row:
            values[key] = row[key]
    for key in ("named", "field", "group", "bank", "volatile_window"):
        if "io" in row:
            values[f"io_{key}_sites"] = row["io"].get(key, 0)
    if "code" in row:
        values["c_gotos"] = row["code"]["goto"]
    for name, (num, den) in {**_RATES, **_COSTS}.items():
        if num in raw and values.get(den):
            values[name] = raw[num] / values[den]
    return values


def _distribution(column, players, lower):
    keys = list(column)
    data = np.asarray(list(column.values()), dtype=float)
    if not np.isfinite(data).all():
        raise ValueError("nonfinite metric")
    stats = dict(zip(("median", "p90", "p95", "p99"), np.percentile(data, [50, 90, 95, 99])))
    worst = int(data.argmin() if lower is False else data.argmax())
    stats.update(
        n=len(keys),
        zero=int(np.count_nonzero(data == 0)),
        min=data.min(),
        max=data.max(),
        mean=data.mean(),
    )
    if lower is not None:
        stats.update(worst=data[worst], worst_input=keys[worst])
    if players:
        groups = defaultdict(list)
        for key, x in column.items():
            groups[players[key]].append(x)
        stats.update(
            players=len(groups), player_mean=np.mean([np.mean(g) for g in groups.values()])
        )
    return stats


def summarize(rows, baseline=None):
    """Aggregate only measured values. Pair identical input hashes, init states and durations."""
    current = _index(rows)
    if not current:
        raise ValueError("empty scorecard")
    prior = _index(baseline) if baseline is not None else None
    if prior is not None and current.keys() != prior.keys():
        raise ValueError("baseline workload mismatch")
    previous = {key: _values(row) for key, row in (prior or {}).items()}
    columns = defaultdict(dict)
    players, songs = {}, {}
    failed = []
    for key in sorted(current):
        row = current[key]
        if row.get("player"):
            players[key] = row["player"]
        if "songs" in row:
            songs[key[0]] = row["songs"]
        values = _values(row)
        if not values:
            failed.append(key)
        for name, value in values.items():
            columns[name][key] = value
    if len(players) != len(current):
        players.clear()
    result = {
        "attempted": len(current),
        "passed": len(current) - len(failed),
        "failed": failed,
        "failure_counts": dict(Counter(current[k].get("failure", "unknown") for k in failed)),
        "metrics": {},
    }
    if prior is not None:
        result["paired_passes"] = sum(bool(previous[k]) for k in columns.get("plays", {}))
        result["new_failures"] = [k for k in failed if previous[k]]
        result["fixed"] = [k for k in columns.get("plays", {}) if not previous[k]]
    if len(songs) == len({key[0] for key in current}):
        result.update(
            states_available=sum(songs.values()),
            states_checked=len({key[:2] for key in columns.get("plays", {})}),
        )
    ratios = {**_RATES, **_COSTS}
    for name, column in columns.items():
        lower = True if name in _LOWER else False if name in _RATES else None
        stats = _distribution(column, players, lower)
        stats["missing"] = result["passed"] - len(column)
        if name in ratios:
            num, den = ratios[name]
            stats["numerator"] = sum(columns[num][k] for k in column)
            stats["denominator"] = sum(columns[den][k] for k in column)
            stats["rate"] = stats["numerator"] / stats["denominator"]
        else:
            stats["total"] = sum(column.values())
        if prior is not None:
            delta = {k: v - previous[k][name] for k, v in column.items() if name in previous[k]}
            pos, neg = (sum(d > 0 for d in delta.values()), sum(d < 0 for d in delta.values()))
            stats.update(
                paired=len(delta), unchanged=len(delta) - pos - neg, increased=pos, decreased=neg
            )
            if delta:
                stats["paired_before"] = sum(previous[k][name] for k in delta) / len(delta)
                stats["paired_after"] = sum(column[k] for k in delta) / len(delta)
            if lower is not None:
                stats.update(improved=neg if lower else pos, regressed=pos if lower else neg)
                if stats["regressed"]:
                    worst = (max if lower else min)(delta, key=delta.get)
                    stats.update(worst_regression=worst, worst_delta=delta[worst])
        result["metrics"][name] = stats
    return plain(result)


def regressions(rows, baseline):
    """Directional per-input regressions on matched checks, with both observations."""
    before = _index(baseline)
    for row in rows:
        key = _key(row)
        left, right = _values(before[key]), _values(row)
        if not left:
            continue
        if not right:
            yield (*key, "replay", "pass", row.get("failure", "unknown"))
            continue
        for metric in sorted(left.keys() & right.keys()):
            a, b = left[metric], right[metric]
            if (metric in _LOWER and b > a) or (metric in _RATES and b < a):
                yield (*key, metric, a, b)


def _psid(path, row):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ValueError("input digest changed")
    sid = SidFile.parse(data)
    row["songs"] = sid.header.songs
    image, init, play, loaded, profile = psid_image(sid, row["song"])
    return exercise.program(
        image,
        init,
        play,
        loaded,
        row["plays"],
        initial=row["song"] - 1,
        volatile=profile.volatile,
        devices=profile.model,
        score=True,
    )


def psid_image(sid, song):
    """Validate a one-based song and place its image and SID banks in the C64 address space."""
    h = sid.header
    start = sid.load_address
    end = start + len(sid.image)
    if h.magic != PSID_MAGIC or not h.play_address or end > 65536 or not 1 <= song <= h.songs:
        raise ValueError("expected flat PSID with explicit play entry and valid song")
    image = bytearray(65536)
    image[start:end] = sid.image
    profile = exercise.C64.with_banks("SID", h.sid_addresses[1:]).spaces["memory"]
    return image, h.init_address or start, h.play_address, (start, end), profile


def _run(job):
    source, row = job
    try:
        report = (
            exercise.exercise(source, score=True)
            if isinstance(source, Case)
            else _psid(source, row)
        )
        row["metrics"] = report["metrics"]
        if missing := report.get("unmapped_live_addresses"):
            row.update(failure="unmapped_live", unmapped_live_addresses=missing)
        _values(row)
    except subprocess.CalledProcessError as exc:
        row.update(failure="tool", error=str(exc))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        row.setdefault("failure", getattr(exc, "category", type(exc).__name__))
        row["error"] = f"{type(exc).__name__}: {exc}"
    return plain(row)


def _jobs(args):
    if args.manifest:
        with args.manifest.open(encoding="utf-8") as stream:
            for r in csv.DictReader(stream):
                yield args.root / r["path"], {
                    "sha256": r["sha256"],
                    "song": int(r["song"]),
                    "plays": int(r["plays"]),
                    "player": r.get("player"),
                }
        return
    inputs = cases()
    if args.suite:
        suite = json.loads(args.suite.read_text(encoding="utf-8"))
        if suite["schema"] != 3:
            raise ValueError("expected schema 3 corpus")
        inputs = [Case(**r["case"]) for r in suite["retained"]]
    for case in inputs:
        digest = hashlib.sha256(f"{case.origin}:{case.source}".encode()).hexdigest()
        yield case, {
            "sha256": digest,
            "song": 1,
            "songs": 1,
            "plays": case.plays,
            "name": case.name,
        }


def _read(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--suite", type=Path, help="replay retained cases from a schema 3 corpus")
    group.add_argument(
        "--manifest", type=Path, help="CSV with path,sha256,song,plays and optional player"
    )
    group.add_argument("--input", type=Path, help="summarize measured JSONL rows without replay")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--baseline", type=Path, help="paired JSONL rows")
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    batch.add_arguments(parser)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    previous = _read(args.baseline) if args.baseline else None
    if args.input:
        rows = _read(args.input)
    else:
        jobs = list(_jobs(args))
        _index(row for _, row in jobs)
        rows = []
        with (args.out / "measurements.jsonl").open("x", encoding="utf-8") as stream:
            for row in batch.run(
                _run,
                jobs,
                args=args,
                unit="lift",
                ordered=False,
                process=True,
                label=lambda job: _key(job[1]),
            ):
                print(json.dumps(row), file=stream, flush=True)
                rows.append(row)
    result = summarize(rows, previous)
    (args.out / "summary.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if previous is not None:
        with (args.out / "regressions.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("sha256", "song", "plays", "metric", "before", "after"))
            writer.writerows(regressions(rows, previous))
    print(f"{len(rows)} inputs, {len(result['failed'])} failed")
    return int(bool(result["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
