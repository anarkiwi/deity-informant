"""Measure certified lifting phases in a single worker process."""

import functools
import importlib
import sys
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from .cgen import infojson

SKIP = {"backend", "deopts", "guard_evals"}

#: ``(label, module, attribute)`` timed, inclusive; ``Class.method`` names a method.
PHASES = (
    ("states", "deity_informant_evidence.provenance", "starts"),
    ("certify", "deity_informant_evidence.runfacts", "certify"),
    ("synth", "deity_informant_evidence.synth", "synth"),
    ("state.save", "jennings.devices.mpu6502", "MPU.save_state"),
    ("state.load", "jennings.devices.mpu6502", "MPU.load_state"),
    ("translate", "deity_informant.cgen", "translate"),
    ("lift", "deity_informant.cgen", "lift"),
    ("lift.tables", "deity_informant.memory_adapter.extents", "layout"),
    ("lift.declared", "deity_informant.memory_adapter.extents", "declared"),
    ("lift.wholeprog", "deity_informant.wholeprog", "lift"),
    ("lift.of_lift", "deity_informant_analysis.ranges", "of_lift"),
    ("lift.index_ranges", "deity_informant_analysis.ranges", "index_ranges"),
    ("flow.solve", "deity_informant_analysis.solve", "solve"),
    ("render", "deity_informant.cgen", "render"),
)
#: The phase whose every call is followed by its native phases' times.
NATIVE = "lift.wholeprog"
#: The phase whose every result's run facts and certificates are kept.
CERTIFY = "certify"
#: The counts summed over each certification's per-state cost records (deity_informant_evidence
#: docs/cost.md).
COST = ("calls", "situations", "compositions", "restored")


def cost_of(facts):
    """``{count: total}`` over ``facts``' per-state cost records (:data:`COST`, and
    ``"repeated"``'s calls); empty where no record keeps one."""
    recs = [r["cost"] for r in getattr(facts, "certificates", ()) if "cost" in r]
    if not recs:
        return {}
    out = {k: sum(r.get(k, 0) for r in recs) for k in COST}
    out["repeated"] = sum(r.get("repeated", {}).get("calls", 0) for r in recs)
    out["states"] = len(recs)
    return out


def plain(v):
    """``v`` as JSON-ready values in a canonical order: mappings and sets sorted."""
    if isinstance(v, dict):
        return sorted(([plain(k), plain(x)] for k, x in v.items()), key=repr)
    if isinstance(v, (set, frozenset)):
        return sorted((plain(x) for x in v), key=repr)
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    return v


class Clock(ExitStack):
    """Inclusive seconds and calls per phase label, of the functions it wraps."""

    def __init__(self):
        super().__init__()
        self.extents = None
        self.spent, self.calls, self.native, self.lifts, self.facts = {}, {}, [], [], []
        self.cost = []

    def wrap(self, label, module, attr):
        """Time ``module.attr`` under ``label``, a missing one left out; each module holding
        a function by name is given the wrapper too."""
        try:
            owner = importlib.import_module(module)
        except ImportError:
            return
        *path, name = attr.split(".")
        for part in path:
            owner = getattr(owner, part, None)
        inner = getattr(owner, name, None)
        if inner is None or getattr(inner, "_liftime", False):
            return

        @functools.wraps(inner)
        def timed(*a, **k):
            t, got = time.perf_counter(), None
            try:
                got = inner(*a, **k)
                return got
            finally:
                self.spent[label] = self.spent.get(label, 0.0) + time.perf_counter() - t
                self.calls[label] = self.calls.get(label, 0) + 1
                if label == CERTIFY and got is not None:
                    self.facts.append(plain(vars(got)))
                    self.cost.append(cost_of(got))
                if label in ("lift.tables", "lift.declared") and got is not None:
                    self.extents = got.json()
                if label == NATIVE:
                    self.native.append(native_phases())
                    self.lifts.append(None if got is None else snapshot(got))

        timed._liftime = True  # pylint: disable=protected-access
        self.enter_context(patch.object(owner, name, timed))
        if not path:
            for mod in list(sys.modules.values()):
                if mod is not None and vars(mod).get(name) is inner:
                    self.enter_context(patch.object(mod, name, timed))

    def changed(self):
        """The attributes in which each whole-program lift differs from the one before it."""
        pairs = zip(self.lifts, self.lifts[1:])
        return [sorted(k for k in b if a.get(k) != b[k]) for a, b in pairs if a and b]

    def report(self):
        """``{label: {"s": seconds, "n": calls}}`` in ``PHASES`` order."""
        return {
            label: {"s": round(self.spent[label], 3), "n": self.calls[label]}
            for label, _, _ in PHASES
            if label in self.spent
        }


def native_phases():
    """``{phase: seconds}`` of the native lift since the last call, and ``{phase#: runs}`` of
    a phase run more than once."""
    from deity_informant import _native  # pylint: disable=import-outside-toplevel,import-error

    out = {}
    for name, secs, runs in _native.phase_times():
        out[name] = round(secs, 3)
        if runs > 1:
            out[f"{name}#"] = runs
    return out


def snapshot(prog, canonical=infojson.plain):
    """``prog``'s public, non-callable attributes by name, JSON-ready."""
    out = {}
    for name in dir(prog):
        if name.startswith("_") or name in SKIP:
            continue
        try:
            v = getattr(prog, name)
        except Exception as e:  # pylint: disable=broad-exception-caught
            v = f"raised {type(e).__name__}"
        if not callable(v):
            out[name] = canonical(v)
    return out


@contextmanager
def measure():
    """Time one workload and restore all hooks on exit. Isolate concurrent lifts in processes."""
    with Clock() as clock:
        for label, module, attr in PHASES:
            clock.wrap(label, module, attr)
        native_phases()
        yield clock


def table(results):
    """A markdown table of ``results`` (``{run: {phase: ...}}``): seconds (calls) per phase."""
    results = {run: r for run, r in results.items() if "error" not in r}
    runs = list(results)
    labels = ["wall"] + [p for p, _, _ in PHASES if any(p in r for r in results.values())]
    parts = sorted({k for r in results.values() for k in r if k.startswith(("native", "cost"))})
    for part in ("times", *parts):
        names = {k for r in results.values() for k in r.get(part, {})}
        labels += [f"{part}.{k}" for k in sorted(names)]
    lines = ["| phase | " + " | ".join(runs) + " |", "|---" * (len(runs) + 1) + "|"]
    for label in labels:
        cells = []
        for run in runs:
            part, _, key = label.partition(".")
            v = results[run].get(label, results[run].get(part, {}).get(key) if key else None)
            if v is None:
                cells.append("")
            elif isinstance(v, dict):
                cells.append(f"{v['s']:.2f} ({v['n']})" if v["n"] > 1 else f"{v['s']:.2f}")
            elif isinstance(v, int):
                cells.append(str(v))
            else:
                cells.append(f"{v:.2f}")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
