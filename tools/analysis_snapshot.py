"""Capture and compare DI analysis stages in isolated compiler environments."""

import argparse
from collections import Counter
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np

import analysis_cases
from deity_informant import batch, cgen, wholeprog
from deity_informant.cgen import planner, portable_origins, program

VERSION = 1
NATIVE = program._FACTS + tuple(
    "functions stats induction code opcodes starts class_run classes class_arms written "
    "stored held stores ptr_sets jumps entries deopts exit ran_code values".split()
)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def project(obj, names):
    return {name: getattr(obj, name) for name in names}


def freeze(value):
    """Freeze borrowed results before ranking and refinement can change them."""
    if isinstance(value, bytes):
        return {"bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, (np.generic, np.ndarray)):
        return freeze(value.tolist())
    if is_dataclass(value):
        return freeze(project(value, (f.name for f in fields(value))))
    if isinstance(value, SimpleNamespace):
        return freeze(vars(value))
    if isinstance(value, Mapping):
        if all(isinstance(k, str) for k in value):
            return {k: freeze(v) for k, v in value.items()}
        return {"$sites": {encode(freeze(k)): freeze(v) for k, v in value.items()}}
    if isinstance(value, (set, frozenset)):
        return sorted(map(freeze, value), key=encode)
    if isinstance(value, (list, tuple)):
        return list(map(freeze, value))
    if value is None or isinstance(value, (int, float, str)):
        return value
    raise TypeError(f"unsupported checkpoint value {type(value)}")


def _ranges(query):
    return {
        "graph": project(
            query.graph,
            "nodes succ entries forms calls rets maydef lands exits copy_places".split(),
        ),
        "memory": project(
            query.memory, "consts volatile values rows stores spares preempted data".split()
        ),
        "entry_d": query.entry_d,
        "decimal": query.decimal,
    }


def _origins(modules, info):
    locations = {
        loc.partition("(")[0]
        for source in info["source_maps"].values()
        for row in source.values()
        for loc in row
    }
    if [m["state"] for m in modules] != list(info["headers"]):
        raise ValueError("inconsistent module states")
    result = []
    for module in modules:
        sites = portable_origins.Origins(module["module"]).report()
        for kind, group in sites.items():
            for site in group:
                if f'"{kind}:{site}"' not in locations:
                    raise ValueError(f"state {module['state']} lost {kind}:{site}")
        result.append({"state": module["state"], "sites": sites})
    return result


def capture(name):
    args, kwargs, calls = analysis_cases.CASES[name]()
    scope = freeze({"entries": args[1], "volatile": args[2], "settings": kwargs, "calls": calls})
    key = {
        "version": VERSION,
        "case": name,
        "image": hashlib.sha256(args[0]).hexdigest(),
        "scope": hashlib.sha256(encode(scope).encode()).hexdigest(),
    }
    rows, counts = [], Counter()

    def record(phase, data):
        if phase == "native":
            data = project(data, NATIVE)
        elif phase == "ranges":
            data = _ranges(data)
        rows.append(dict(key, phase=phase, ordinal=counts[phase], data=freeze(data)))
        counts[phase] += 1

    record("input", scope)
    with planner.capture() as batches:
        token = wholeprog.analysis_observer.set(record)
        try:
            code, _, info = cgen.translate(*args, **kwargs)
        finally:
            wholeprog.analysis_observer.reset(token)
    if len(batches) != 1:
        raise ValueError("expected one module set")
    modules = batches[0]
    record("mlir", modules)
    record("origins", _origins(modules, info))
    record(
        "abi",
        {
            k: info[k]
            for k in (
                "headers",
                "status",
                "prologue",
                "memory",
                "traps",
                "trap_info",
                "source_maps",
                "provenance",
            )
        },
    )
    record("source", code)
    record("execution", analysis_cases.execute(args, kwargs, calls, code, info))
    return rows


def _diff(a, b, path):
    if type(a) is type(b):
        if isinstance(a, dict):
            context = {k: a[k] for k in ("pc", "op", "ordinal", "state") if k in a}
            for k in sorted(a.keys() | b.keys()):
                at = f"{path}{context if context else ''}.{k}"
                if k not in a or k not in b:
                    return f"{at} missing from {'reference' if k not in a else 'candidate'}"
                if change := _diff(a[k], b[k], at):
                    return change
            return None
        if isinstance(a, list):
            for i, (x, y) in enumerate(zip(a, b)):
                if change := _diff(x, y, f"{path}[{i}]"):
                    return change
            return _diff(len(a), len(b), path + ".length")
        if a == b:
            return None
    return f"{path} {repr(a)[:120]} != {repr(b)[:120]}"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _lift(ordinal):
    return [(phase, ordinal) for phase in ("native-input", "discovery", "native")]


def _read(path):
    seen = set()
    expected = []
    identity = None
    current = None
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            row = json.loads(line, object_pairs_hook=_unique)
            if (
                not isinstance(row, dict)
                or row.keys() != {"version", "case", "image", "scope", "phase", "ordinal", "data"}
                or row["version"] != VERSION
            ):
                raise ValueError(f"{path} line {number} invalid schema")
            case, phase = row["case"], row["phase"]
            if phase == "input":
                if case in seen:
                    raise ValueError(f"duplicate case {case}")
                if current is not None:
                    raise ValueError(f"{path} missing execution for {current}")
                current = case
                seen.add(case)
                expected = [("input", 0), *_lift(0)]
                if (row["data"].get("settings") or {}).get("translation", {}).get(
                    "proof"
                ) is not None:
                    expected.extend([("ranges", 0), ("layout", 0)])
                expected.append(("refinement", 0))
                identity = row["image"], row["scope"]
            if current is None or case != current or (row["image"], row["scope"]) != identity:
                raise ValueError(f"{path} inconsistent input at {case}/{phase}")
            want = expected.pop(0)
            if (phase, row["ordinal"]) != want:
                raise ValueError(f"{case} expected {want}, found {phase}[{row['ordinal']}]")
            if phase == "refinement":
                if any(row["data"][k] for k in ("joined", "guarded", "fields", "adjusted")):
                    expected.extend(_lift(1))
                expected.extend((k, 0) for k in ("mlir", "origins", "abi", "source", "execution"))
            if phase == "execution":
                current = None
            yield row
    if current is not None or not seen:
        raise ValueError(f"{path} incomplete snapshot")


def compare(left, right):
    for a, b in zip_longest(_read(left), _read(right)):
        row = a or b
        site = f"{row['case']}/{row['phase']}[{row['ordinal']}]"
        if a is None or b is None:
            raise ValueError(f"missing row {site}")
        for k in ("case", "image", "phase", "ordinal", "data", "scope"):
            if change := _diff(a[k], b[k], f"{site}.{k}"):
                raise ValueError(change)


def _encoded(case):
    """Serialize each case in its worker, preserving phase order."""
    return "".join(encode(row) + "\n" for row in capture(case))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    save = sub.add_parser("capture")
    save.add_argument("output", type=Path)
    save.add_argument("--manifest", type=Path)
    batch.add_arguments(save)
    check = sub.add_parser("compare")
    check.add_argument("reference", type=Path)
    check.add_argument("candidate", type=Path)
    opt = parser.parse_args(argv)
    if opt.action == "compare":
        return compare(opt.reference, opt.candidate)
    cases = (
        sorted(analysis_cases.CASES)
        if opt.manifest is None
        else json.loads(opt.manifest.read_text(encoding="utf-8"))
    )
    if (
        not isinstance(cases, list)
        or not cases
        or len(set(cases)) != len(cases)
        or set(cases) - analysis_cases.CASES.keys()
    ):
        raise ValueError("expected unique, known case names")
    if opt.output.exists():
        raise FileExistsError(opt.output)
    with TemporaryDirectory(dir=opt.output.parent) as folder:
        tmp = Path(folder) / "capture"
        with tmp.open("x", encoding="utf-8") as out:
            out.writelines(batch.run(_encoded, cases, args=opt, unit="case"))
        opt.output.hardlink_to(tmp)
    return None


if __name__ == "__main__":
    main()
