"""Host code costs and semantic coverage for a checked synthetic replay."""

import ctypes
import subprocess

from elftools.elf.constants import SH_FLAGS
from elftools.elf.elffile import ELFFile

from ..cgen import harness


def recovery(report):
    """Count physical allocations once and addresses once per allocation across roles."""
    (layout,) = report["layouts"]
    physical = [
        row for name, row in layout["storage"].items() if row["mutable"] and name == row["backing"]
    ]
    return {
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
        "io_sites": len(report["io"]),
        "raw_io_sites": sum(x["form"] == "raw" for x in report["io"]),
    }


def _object(src, *flags):
    obj = src.with_suffix(".o")
    subprocess.run(["gcc", *harness.CFLAGS, *flags, "-c", src, "-o", obj], check=True)
    return obj


def measure(result, image, entries, calls, volatile):
    """Measure executable sections before instrumentation and GCC block visits for
    the entire replay. Only the lift receives trace-pc instrumentation.
    """
    src = result.path
    with _object(src).open("rb") as stream:
        size = sum(
            section["sh_size"]
            for section in ELFFile(stream).iter_sections()
            if section["sh_flags"] & SH_FLAGS.SHF_EXECINSTR
        )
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
