"""Host code costs and certified machine accesses for a checked synthetic replay."""

import ctypes
import subprocess

from deity_informant_6502.isa import OPCODES
from deity_informant_analysis.masks import within
from elftools.elf.constants import SH_FLAGS
from elftools.elf.elffile import ELFFile

from ..cgen import harness


def machine(proof, memory, volatile):
    """Summarize certified play accesses by instruction and direction.

    An indirect read can include pointer bytes alongside its target. A patched opcode
    has no single addressing mode, so report the complete set for its site.
    """
    fetches = proof.fetches or {}
    opcodes = set(fetches).intersection(proof.executed)
    operands = set(fetches).difference(opcodes)
    signatures, io_sites, io_addresses = set(), set(), set()
    if operands:
        signatures.add("smc/operand")
    if opcodes:
        signatures.add("smc/opcode")
    for (pc, store), addresses in proof.accesses.items():
        modes = {OPCODES[op][1] for op in fetches.get(pc, (memory[pc],))}
        targets = set()
        for addr in addresses:
            if within(addr, volatile):
                io_sites.add(pc)
                io_addresses.add(addr)
                targets.add("io")
            elif addr in opcodes:
                targets.add("opcode")
            elif addr in operands:
                targets.add("operand")
            else:
                targets.add("ram")
        if targets:
            signatures.add(
                "/".join(
                    (
                        "write" if store else "read",
                        "+".join(sorted(targets)),
                        "+".join(sorted(modes)),
                        "fixed" if len(addresses) == 1 else "multi-address",
                    )
                )
            )
    return {
        "signatures": sorted(signatures),
        "io_addresses": sorted(io_addresses),
        "smc": {"opcodes": sorted(opcodes), "operands": sorted(operands)},
        "metrics": {
            "executed_instructions": len(proof.executed),
            "io_sites": len(io_sites),
            "smc_opcodes": len(opcodes),
            "smc_operands": len(operands),
        },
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
        "memory_regions": len(result.info["memory"]),
        "memory_bytes": sum(hi - lo + 1 for lo, hi in result.info["memory"].values()),
        "plays": len(calls) - 1,
        "text_bytes": size,
        "block_visits": ctypes.c_uint64.in_dll(lib, "block_visits").value,
    }


def play_time(result, image, plays):
    """Measure a fresh uninstrumented instance from its post-init state."""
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
    lib = harness.build([src, timer], src.with_suffix(".so"))
    ctypes.memmove((ctypes.c_uint8 * len(image)).in_dll(lib, "IO"), bytes(image), len(image))
    lib.init()
    lib.run.restype = ctypes.c_int64
    return lib.run(plays)
