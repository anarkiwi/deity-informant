# /// script
# requires-python = ">=3.12"
# dependencies = ["vagrant-moses==0.72.0"]
# ///
"""Export the C64 machine configuration. Run with --check to verify the shipped file."""

import argparse
from importlib import import_module
import json
from pathlib import Path

OUTPUT = Path(__file__).resolve().parents[1] / "deity_informant" / "data" / "c64.json"


def export():
    """Translate the provider's canonical names and inclusive mirrors to machine schema v1."""
    vm = import_module("vagrant_moses")
    mm, regs = vm.memmap, vm.regnames
    names = regs.names(roms=())
    lanes, fields = {}, {}
    for addr, name in names.items():
        if reg := regs.lookup(addr):
            fields.update({(reg.name, f.name): f.mask for f in regs.bit_fields(addr)})
            part = regs.value_part(addr)
            if lanes.setdefault(reg.name, part) != part:
                raise ValueError(f"Inconsistent value parts for {name}")

    groups, mirrors = [], []
    for device in regs.DEVICES.values():
        for group in device.groups:
            selector = "voice" if group.fields == regs.SID_VOICE_FIELDS else "index"
            groups.append((group.base, group.stride, group.count, selector, group.fields))
            for index in range(group.count):
                base = group.base + index * group.stride
                for addr, field in enumerate(group.fields, base):
                    if names.pop(addr) != f"{field}{index}":
                        raise ValueError(f"Group conflicts with register at {addr:#06x}")
        for mirror in device.mirrors:
            if mirror.base != mirror.lo:
                raise ValueError(f"Cannot encode a relocated mirror at {mirror.lo:#06x}")
            mirrors.append((mirror.lo, mirror.hi + 1, mirror.stride))

    memory = {
        "volatile": mm.VOLATILE,
        "registers": sorted(names.items()),
        "fixed": [names[mm.CPU_DDR], names[mm.CPU_PORT]],
        "groups": sorted(groups),
        "parts": sorted((name, *part) for name, part in lanes.items() if part is not None),
        "fields": sorted((reg, name, mask) for (reg, name), mask in fields.items()),
        "mirrors": sorted(mirrors),
        "banks": {regs.SID.name: (mm.SID_BASE, mm.SID_STRIDE)},
    }
    return {
        "version": 1,
        "source": f"vagrant-moses=={vm.__version__}",
        "spaces": {"memory": memory},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on missing or stale output")
    args = parser.parse_args()
    config = export()
    data = json.dumps(config, separators=(",", ":")).encode() + b"\n"
    if args.check:
        if not OUTPUT.is_file() or OUTPUT.read_bytes() != data:
            raise SystemExit(f"{OUTPUT} differs from {config['source']}")
    else:
        OUTPUT.parent.mkdir(exist_ok=True)
        OUTPUT.write_bytes(data)
    print(f"{OUTPUT.name} matches {config['source']} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
