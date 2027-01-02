"""Lift 6502 programs to executable MLIR and compile them to C99."""

from __future__ import annotations

import time
from dataclasses import dataclass
from collections.abc import Iterable
from pathlib import Path

from deity_informant_evidence import facts as certified
from deity_informant_analysis import masks

from deity_informant_emitc import emit as compile_mlir

from .. import wholeprog
from . import infojson, structure

from .infojson import info_json
from .program import Program, jump_facts, lift, prologue_name
from .rendering import portable_modules, render, render_portable

__all__ = [
    "Translation",
    "Output",
    "Program",
    "info_json",
    "jump_facts",
    "lift",
    "render",
    "render_portable",
    "translate",
    "translate_portable",
]


@dataclass(frozen=True, kw_only=True)
class Translation:
    """Inputs and proof scope shared by all emitted units."""

    loaded: tuple[int, int] | None = None
    states: Iterable = ()
    prologue: str | None = None
    devices: object = None
    proof: certified.Facts | None = None
    tables: object = None
    synthetic: object = None
    live: Iterable[tuple[int, int]] = ()
    under: object = None
    iterator: bool = False
    report_only: bool = False


@dataclass(frozen=True, kw_only=True)
class Output:
    """Naming, layout and target options for C output."""

    header: str = "cgen.h"
    tools: object = None
    lines: bool = False
    split: bool = False
    compact: bool = True
    outline: bool | None = False
    preserve_loads: bool = False
    info_path: Path | str | None = None
    layout: Iterable | None = None


def translate(
    image,
    entries,
    volatile,
    sensitive_reads=(),
    facts=None,
    *,
    translation: Translation | None = None,
    output: Output | None = None,
    **legacy,
):
    """Translate one image to C99, an initialized header and execution metadata."""
    inputs, emit = wholeprog.grouped(((Translation, translation), (Output, output)), legacy)
    proof = inputs.proof
    info_path = emit.info_path
    t0 = time.perf_counter()
    wholeprog.phase_times()
    p, stats, jf = _lift(image, entries, volatile, sensitive_reads, facts, inputs)
    lift_time = time.perf_counter() - t0
    phases = wholeprog.phase_times()
    c, h, info = structure.deep(
        render,
        p,
        emit.header,
        emit.tools,
        emit.lines,
        emit.split,
        emit.compact,
        emit.preserve_loads,
        emit.outline,
        emit.layout,
    )
    parts = {f"lift.{k}": v for k, v in (p.times or {}).items()}
    info["times"] = {"lift": lift_time, **parts, **info["times"]}
    info["iterator"] = inputs.iterator
    info["lifts"] = p.lifts
    info["phase_times"] = phases
    info["facts_edges"] = list(jf.edges) if jf is not None else []
    info["stats"] = stats
    info["starts"] = sorted(p.starts)
    song = [] if proof is None else masks.runs(certified.song_data(proof, image))
    info["song_data"] = [[lo, lo + n - 1] for lo, n in song]
    info["prologue"] = None if prologue_name(p) is None else "replayed"
    info["unreachable"] = [[b, t, why] for (b, t), why in sorted((p.unreachable or {}).items())]
    paths = getattr(p, "paths", None)
    info["paths"] = (
        None
        if paths is None
        else {
            "executed": sorted(int(pc) for pc in paths.executed),
            "edges": sorted([int(a), int(b)] for a, b in paths.edges),
        }
    )
    if info_path is not None:
        infojson.write(info, info_path)
    return c, h, info


def _lift(image, entries, volatile, sensitive_reads, facts, inputs):
    proof, live, devices = inputs.proof, inputs.live, inputs.devices
    if proof is not None and live:
        raise ValueError("run facts decide the bytes read: live bytes need proof=None")
    jf = jump_facts(facts, image) if facts is not None else None
    if devices is not None:
        sensitive_reads = sorted(set(sensitive_reads) | set(devices.sensitive(volatile)))
    p, stats = lift(
        image,
        entries,
        volatile,
        jf,
        inputs.loaded,
        sensitive_reads,
        inputs.states,
        inputs.prologue,
        devices,
        proof,
        inputs.tables,
        inputs.synthetic,
        inputs.under,
        iterator=inputs.iterator,
        report_only=inputs.report_only,
    )
    p.sensitive, p.loaded, p.live = tuple(sensitive_reads), inputs.loaded, tuple(live)
    return p, stats, jf


def translate_portable(
    image,
    entries,
    volatile,
    sensitive_reads=(),
    facts=None,
    *,
    translation: Translation | None = None,
    layout: Iterable | None = None,
):
    """Return one standalone C99 result per initial state label (None without states).

    Each result owns its initialized storage and complete implementation. Entry functions
    take accumulator and status bytes. A replayed prologue takes no arguments.
    """

    p, _, _ = _lift(image, entries, volatile, sensitive_reads, facts, translation or Translation())
    modules = structure.deep(portable_modules, p, layout=layout)
    return {m["state"]: compile_mlir(m["module"]) for m in modules}
