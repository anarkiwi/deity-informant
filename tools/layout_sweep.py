"""Run the layout check over 6502 assembly sources with ``init``, ``play`` and ``end`` labels.

Each source is certified from the start state ``init`` leaves for each accumulator value,
translated to C and checked for every state (``docs/layout-check.md``).
"""

import argparse
from collections import Counter
from importlib import util
import json
from pathlib import Path
import sys
import tempfile

from deity_informant_evidence import provenance, runfacts
import numpy as np
from tqdm import tqdm

from deity_informant import cgen
from deity_informant.cgen import layout_harness, places
from deity_informant.smc.asm import assemble

IO = (0xC000, 0xC100)
ORIGIN = 0x1000
LABELS = ("init:", "\nplay:", "\nend:")


def translated(source, accs=(0,), **output):
    """``(image, labels, c, info)`` of ``source`` translated with certified facts from the
    state its ``init`` leaves for each of ``accs``."""
    image, labels = assemble(source, ORIGIN)
    states = provenance.starts(image, labels["init"], [IO], list(accs))
    memories = [state.memory for state in states]
    proof = runfacts.certify(memories, labels["play"], [IO])
    inputs = cgen.Translation(
        loaded=(ORIGIN, labels["end"]), states=states, prologue="init", iterator=True, proof=proof
    )
    c, _, info = cgen.translate(
        image, [(labels["play"], "play")], [IO], translation=inputs, output=cgen.Output(**output)
    )
    return image, labels, c, info


def disagreements(info, label):
    """Where ``info``'s own account of an array differs from its place rows for the state
    ``label``, as ``{name: (addresses of info, addresses of the rows)}``."""
    rows = {}
    for expr, _, address, count, stride in info["places"]["rows"][label]:
        rows.setdefault(expr, []).extend(range(address, address + count * stride, stride))
    grouped = set(info["state"]["members"])
    rows = {
        name: rows[expr]
        for name in info["memory"]
        if (expr := f"{places.STATE}.{name}" if name in grouped else name) in rows
    }
    out = {}
    for name, bounds in info["memory"].items():
        low, high = info["windows"].get(name, {}).get(label, bounds)
        stated = info["indices"].get(name) or range(low, high + 1, info["strides"].get(name, 1))
        holes = info["padding"].get(name, ())
        stated = [a for a in stated if not any(lo <= a <= hi for lo, hi in holes)]
        if name in rows and stated != rows[name]:
            out[name] = stated, rows[name]
    return out


def reports(source, work, accs=(0,), plays=24):
    """``{state label: (Report, disagreements)}`` of ``source`` after ``plays`` calls of
    ``play`` from each state."""
    image, labels, c, info = translated(source, accs)
    pcs = {name: labels[name] for name in ("init", "play")}
    out = {}
    for label, header in info["headers"].items():
        calls = [("init", label), *[("play", 0)] * plays]
        report = layout_harness.check(
            Path(work) / str(label),
            c,
            header,
            info,
            image,
            pcs,
            calls,
            [IO],
            label=label,
            init="init",
        )
        out[label] = report, disagreements(info, label)
    return out


def sources(path):
    """The assembly sources a Python file defines as upper-case constants."""
    spec = util.spec_from_file_location(Path(path).stem, path)
    module = util.module_from_spec(spec)
    sys.path.insert(0, str(Path(path).parent))
    spec.loader.exec_module(module)
    for name, value in sorted(vars(module).items()):
        if name.isupper() and isinstance(value, str) and all(k in value for k in LABELS):
            yield f"{Path(path).stem}.{name}", value


def _hex(values):
    return [f"{v:#x}" if isinstance(v, (int, np.integer)) else str(v) for v in values]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path, help="Python files defining sources")
    parser.add_argument("--accs", nargs="+", type=int, default=[0], help="init's arguments")
    parser.add_argument("--plays", type=int, default=24, help="calls of play per state")
    parser.add_argument("--report", type=Path, help="write the findings of each source as JSON")
    args = parser.parse_args(argv)
    cases = [case for path in args.files for case in sources(path)]
    rows, omitted, rules = {}, Counter(), Counter()
    for name, source in tqdm(cases, desc="layout", unit="program"):
        with tempfile.TemporaryDirectory() as work:
            try:
                found = reports(source, work, args.accs, args.plays)
            except Exception as error:  # pylint: disable=broad-exception-caught
                rows[name] = {"error": f"{type(error).__name__}: {error}"[:200]}
                rules["error"] += 1
                continue
        for label, (report, differs) in found.items():
            omitted.update(report.omitted)
            omitted.update({f"stale {k}": v for k, v in report.stale.items()})
            rules.update(report.rules)
            rows[f"{name}[{label}]"] = {
                "stored": report.stored,
                "findings": [[f.rule, _hex(f.where), f.detail] for f in report.findings],
                "exempt": report.exempt,
                "compiler": report.compiler,
                "elided": report.elided,
                "info": {k: [_hex(a), _hex(b)] for k, (a, b) in differs.items()},
            }
    summary = {"programs": len(cases), "omitted": dict(omitted), "rules": dict(rules)}
    if args.report:
        args.report.write_text(json.dumps({"summary": summary, "cases": rows}, indent=1) + "\n")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
