"""Compare DI address sets and deity_informant_6502 index sets for fixed-base reads."""

import argparse
import json
from statistics import median
from time import perf_counter_ns

from deity_informant_analysis import ranges
from deity_informant_analysis.flow.memory import CodeOnly
from jennings.devices.mpu6502 import MPU
from tqdm import tqdm

from deity_informant import wholeprog
from deity_informant.cgen import program
from deity_informant.smc.asm import assemble

BASE = 0x2000
CASES = {
    "mask": "AND #7\n TAX",
    "stride": "AND #7\n ASL A\n TAX",
    "branch": "CMP #7\n BCS done\n TAX",
    "hole": "AND #127\n TAX\n CPX #21\n BEQ done",
    "small_hole": "AND #63\n TAX\n CPX #21\n BEQ done",
    "call": "JSR choose\n TAX",
    "stack": "AND #3\n PHA\n LDA #0\n PLA\n TAX",
    "table": "AND #3\n TAX\n LDA offsets,X\n TAX",
    "correlated": "TAX\n STA $30\n EOR $30\n TAX",
    "loop": "LDX #0",
}


def fixture(name):
    after = "INX\n INX\n CPX #8\n BCC probe" if name == "loop" else ""
    return assemble(f"""
entry:  {CASES[name]}
probe:  LDA ${BASE:04X},X
        {after}
done:   RTS
choose: AND #3
        RTS
offsets: .byte 2, 7, 11, 2
end:
""")


def observed(image, labels):
    """Collect X at each probe for every accumulator input on a fresh machine."""
    result = set()
    for a in range(256):
        cpu = MPU(memory=bytearray(image), pc=labels["entry"])
        cpu.a, cpu.sp = a, 0xFD
        while cpu.pc != labels["done"]:
            if cpu.pc == labels["probe"]:
                result.add(cpu.x)
            cpu.step()
    return result


def compare(name):
    image, labels = fixture(name)
    entries = [labels["entry"]]
    start = perf_counter_ns()
    lift = wholeprog.lift(
        image, entries, loaded=(entries[0], labels["end"]), entry_sp=0xFD, fold=True
    )
    lifted = perf_counter_ns()
    code = ranges.of_lift(
        image,
        lift.starts,
        lift.code,
        lift.jumps,
        {**lift.sets, **lift.opcodes},
        program._ranked([lift])[0],
        entries,
        decimal=False,
    )
    built = perf_counter_ns()
    indices = ranges.index_ranges(code)
    end = perf_counter_ns()
    site = labels["probe"]
    spans = lift.addr_sets.get((site, False))
    native = None if spans is None else {x - BASE for lo, hi in spans for x in range(lo, hi)}
    index = None if site not in indices else set(indices[site].values)
    # In these single-image fixtures the offset bytes are immutable.
    data = {a: 1 << image[a] for a in lift.code if a not in code.memory.consts}
    memory = CodeOnly(code.memory.consts, data=data)
    enriched = ranges.index_ranges(ranges.Code(code.graph, memory, decimal=False))
    with_data = None if site not in enriched else set(enriched[site].values)
    return {"di": native, "ranges": index, "with_data": with_data}, (
        lifted - start,
        built - lifted,
        end - built,
    )


def measure(name, repeats):
    actual = observed(*fixture(name))
    results, _ = compare(name)
    elapsed = []
    for _ in range(repeats):
        check, times = compare(name)
        if check != results:
            raise ValueError(f"Unstable analysis of {name}")
        elapsed.append(times)
    for engine, result in results.items():
        if result is not None and not actual <= result:
            raise ValueError(f"{engine} excludes {actual-result} in {name}")
    return {
        "sets": {
            k: sorted(v) if v is not None else None
            for k, v in {"observed": actual, **results}.items()
        },
        "median_us": dict(
            zip(
                ("lift", "of_lift", "index_ranges"),
                (median(x) / 1000 for x in zip(*elapsed)),
                strict=True,
            )
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=25)
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("repeats must be positive")
    print(json.dumps({k: measure(k, args.repeats) for k in tqdm(CASES, unit="case")}))


if __name__ == "__main__":
    main()
