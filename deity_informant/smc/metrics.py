"""Host code costs and semantic coverage for a checked synthetic replay."""

import ctypes
import shutil
import subprocess
from collections import Counter

from elftools.elf.constants import SH_FLAGS
from elftools.elf.elffile import ELFFile

from ..cgen import harness


def recovery(report):
    """Count physical allocations once and addresses once per allocation across roles."""
    (layout,) = report["layouts"]
    physical = [
        row for name, row in layout["storage"].items() if row["mutable"] and name == row["backing"]
    ]
    rejected = Counter(u.get("rejection", "unmarked") for u in report["region_uses"] if u["raw"])
    decisions = report.get("semantic", {})
    coverage = {}
    for kind, remaining in (
        ("words", "fragmented_words"),
        ("cursors", "unresolved_cursors"),
        ("tables", "unresolved_table_reads"),
    ):
        rows = decisions.get(kind, ())
        count = sum(row["recovered"] for row in rows)
        coverage[kind + "_considered"] = len(rows)
        coverage[kind + "_recovered"] = count
        coverage[remaining] = len(rows) - count
    compositions = Counter(
        row.get("composition", "unknown")
        for row in decisions.get("words", ())
        if row["recovered"] and row.get("computed")
    )
    coverage["unpaired_computed_words"] = compositions.total()
    coverage["repeated_byte_words"] = compositions["repeated"]
    coverage["arithmetic_words"] = compositions["arithmetic"]
    kinds = (
        "added_high",
        "constant_bytes",
        "packed_bits",
        "selected_high",
        "loaded_or_updated",
        "state_bytes",
        "indexed_bytes",
        "state_low",
        "state_high",
        "fixed_low",
        "fixed_high",
        "shifted_high",
        "selected_low",
    )
    for kind in kinds:
        coverage[kind + "_words"] = compositions[kind]
    coverage["unclassified_computed_words"] = compositions.total() - sum(
        compositions[k] for k in (*kinds, "arithmetic", "repeated")
    )
    indexed = [
        row
        for row in decisions.get("tables", ())
        if row["recovered"] and row.get("kind") not in (None, "table")
    ]
    arrays = [row["storage"] for row in indexed if row.get("storage")]
    coverage["indexed_accesses_without_table_identity"] = len(indexed)
    for kind, metric in (("state", "mutable_indexed_accesses"), ("lookup", "lookup_accesses")):
        group = [a for a in arrays if a.get("kind", "state") == kind]
        coverage[metric] = len(group)
        coverage[f"logical_{kind}_arrays"] = len({(a["region"], a["offset"]) for a in group})
    coverage["sparse_lookup_accesses"] = sum(
        "indices" in a and a.get("kind") == "lookup" for a in arrays
    )
    known = coverage["mutable_indexed_accesses"] + coverage["lookup_accesses"]
    for kind in ("cell", "shared", "store", "object"):
        coverage[kind + "_accesses"] = sum(a.get("kind") == kind for a in arrays)
        known += coverage[kind + "_accesses"]
    coverage["indexed_accesses_without_storage_identity"] = len(indexed) - known
    if "position_reads" in decisions:
        reads = decisions["position_reads"]
        coverage["position_reads"] = len(reads)
        coverage["cursor_steps"] = sum(row["recovered"] for row in reads)
    return {
        **coverage,
        "mutable_globals": layout["mutable_globals"],
        "mutable_bytes": layout["mutable_bytes"],
        "unclassified_globals": sum(not r["roles"] for r in physical),
        "unclassified_fields": sum(
            r.get("kind") == "field" and not r["roles"] for r in layout["storage"].values()
        ),
        "classified_bytes": sum(
            len(set().union(*r.get("role_addresses", {}).values())) for r in physical
        ),
        "unlifted_smc_operands": report["smc"]["unlifted"],
        "raw_region_uses": rejected.total(),
        **{f"raw_region_rejected_{reason}": n for reason, n in rejected.items()},
        "io_sites": len(report["io"]),
        "raw_io_sites": sum(x["form"] == "raw" for x in report["io"]),
    }


def _object(src, *flags):
    obj = src.with_suffix(".o")
    subprocess.run(["gcc", *harness.CFLAGS, *flags, "-c", src, "-o", obj], check=True)
    return obj


def executable_size(src):
    """Executable bytes of the lift without the harness or instrumentation."""
    with _object(src).open("rb") as stream:
        return sum(
            section["sh_size"]
            for section in ELFFile(stream).iter_sections()
            if section["sh_flags"] & SH_FLAGS.SHF_EXECINSTR
        )


def measure(result, image, entries, calls, volatile):
    """Measure executable sections before instrumentation and GCC block visits for
    the entire replay. Only the lift receives trace-pc instrumentation.
    """
    src = result.path
    size = executable_size(src)
    counter = src.with_name("counter.c")
    counter.write_text(
        "#include <stdint.h>\n"
        "uint64_t block_visits;\n"
        "void __sanitizer_cov_trace_pc(void) { ++block_visits; }\n",
        encoding="ascii",
    )
    obj = _object(src, "-fsanitize-coverage=trace-pc")
    lib = harness.build([obj, counter], src.with_suffix(".so"))
    harness.replay(
        lib,
        image,
        {name: pc for pc, name in entries},
        calls,
        volatile,
        noarg={"init"},
        status=result.info["status"],
    )
    return {
        **recovery(result.info["inventory"]),
        "plays": len(calls) - 1,
        "text_bytes": size,
        "block_visits": ctypes.c_uint64.in_dll(lib, "block_visits").value,
    }


def timer_library(result):
    """Build an uninstrumented play timer once per checked source."""

    src = result.path
    timer = src.with_name("timer.c")
    status = "play" in result.info["status"]
    timer.write_text(
        "#define _POSIX_C_SOURCE 200809L\n"
        "#include <stdint.h>\n#include <time.h>\n"
        "extern uint32_t logn;\n"
        f"void play(uint8_t{', uint8_t' if status else ''});\n"
        "static int64_t now(void) { struct timespec t;\n"
        " clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t);\n"
        " return INT64_C(1000000000)*t.tv_sec + t.tv_nsec; }\n"
        "int64_t run(unsigned n) { int64_t start = now();\n"
        f" while (n--) {{ logn = 0; play(0{', 0' if status else ''}); }}\n"
        " return now() - start; }\n",
        encoding="ascii",
    )
    return harness.build([src, timer], src.with_suffix(".so"))


def play_time(result, image, plays, *, timer=None):
    """Time a fresh instance so each repetition starts with the same static data."""
    if timer is None:
        lib = timer_library(result)
    else:
        path = harness.fresh(result.path.with_suffix(".so"))
        try:
            shutil.copyfile(timer._name, path)
            lib = ctypes.CDLL(str(path))
        finally:
            path.unlink()
    ctypes.memmove((ctypes.c_uint8 * len(image)).in_dll(lib, "IO"), bytes(image), len(image))
    lib.init()
    lib.run.restype = ctypes.c_int64
    return lib.run(plays)
