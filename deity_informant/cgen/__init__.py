"""6502/6510 machine code as C: a static whole-program lift, MLIR, then DREAM (``docs/cgen.md``).

:func:`translate` gives a ``.c`` of the code alone and a ``.h`` of the data regions, so programs
that differ only in their data or their origin give the same ``.c``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from awhbitahl import facts as certified
from cloudchaymber import masks

from .. import wholeprog
from . import constructs, infojson, structure
from .layout import Layout
from .infojson import info_json
from .program import Program, code_facts, jump_facts, lift, prologue_name
from .portable_units import render_portable
from .rendering import portable_modules, render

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


@dataclass(frozen=True, kw_only=True)
class Output:
    """Naming, layout and target options for C output."""

    header: str = "cgen.h"
    prefix: str | None = None
    lines: bool = False
    split: bool = False
    placed: bool = False
    info_path: Path | str | None = None
    compact: bool = False
    layout: Iterable | None = None
    storage: Literal["shared", "isolated", "separate"] = "isolated"

    def __post_init__(self):
        if self.storage not in ("shared", "isolated", "separate"):
            raise ValueError(f"unknown storage policy {self.storage!r}")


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
    """``(c_text, h_text, info)`` of the program in ``image`` (the whole address space) called
    at ``entries`` (``(pc, name)``, ``A`` the argument) with ``volatile`` ``[(lo, hi)]`` I/O
    ranges whose reads at ``sensitive_reads`` (and the reads ``devices`` says change the
    device) are kept and ``devices`` what they answer; ``facts`` supply computed-jump targets
    only; the entries are lifted from every one of ``states``
    (:class:`awhbitahl.provenance.State`; none: from ``image``), one ``.c`` for all, the ``.h``
    each state's by its label (``info["headers"]``, ``h_text`` the first's), ``prologue`` the
    name of the function replaying its volatile accesses;
    ``compact`` retains byte offsets, separate table bases and byte arithmetic for 8-bit targets.
    ``live`` ``[(lo, hi)]`` are the bytes the caller reads between calls, whose stores are kept
    though no entry reads them back (*Live bytes*; not with ``proof``);
    ``lines`` marks the ``.c`` with ``#line`` directives (*Translation cost*); ``split`` gives
    it as translation units ``{file: text}`` (:mod:`.units`); ``proof`` gives what
    every run of the translation does and prints no check those facts show never fails
    (*Certified facts*), the caller's facts certified from every one of ``states``
    (awhbitahl's ``runfacts.certify``); ``placed`` puts each data block at an address, its
    most read object at that object's origin (``info["placed"]``);
    ``tables`` gives the proof's table extents (*Table extents*): None those
    :func:`darc_cyty.extents.layout` detects, a :class:`darc_cyty.extents.Declaration` (or its
    JSON form) the declared ones, :data:`darc_cyty.extents.NONE` none; ``synthetic``
    (awhbitahl's ``synth.Synthesized``, or a callable of the song set's table layout giving
    one) shapes the code's paths alone (:func:`lift`); ``under`` (:class:`.underlay.Under`)
    tells the devices from the RAM below them, by ``proof``; ``layout``
    (:class:`.layout.Table` each, or tuples of its fields) names the program's data (*Layout
    names*); ``info_path`` is where to write
    :func:`info_json` of ``info``, and the construct records beside it (:mod:`.constructs`)."""
    inputs, emit = wholeprog.grouped(((Translation, translation), (Output, output)), legacy)
    proof = inputs.proof
    info_path = emit.info_path
    layout = Layout(emit.layout) if emit.layout else None
    t0 = time.perf_counter()
    wholeprog.phase_times()
    p, stats, jf = _lift(image, entries, volatile, sensitive_reads, facts, inputs)
    lift_time = time.perf_counter() - t0
    phases = wholeprog.phase_times()
    c, h, info = structure.deep(
        render,
        p,
        emit.header,
        emit.prefix,
        emit.lines,
        emit.split,
        placed=emit.placed,
        compact=emit.compact,
        storage=emit.storage,
        layout=layout,
    )
    parts = {f"lift.{k}": v for k, v in (p.times or {}).items()}
    info["times"] = {"lift": lift_time, **parts, **info["times"]}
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
    if isinstance(c, str):
        info["provenance"]["constructs"].extend(
            constructs.records(c, info, p.image, None if p.proof is None else code_facts(p))
        )
    if info_path is not None:
        infojson.write(info, info_path)
        if isinstance(c, str):
            constructs.write(info["provenance"]["constructs"], constructs.sidecar(info_path))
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
):
    """Return one standalone C99 result per initial state label (None without states).

    Each result owns its initialized storage and complete implementation. Entry functions
    take accumulator and status bytes. A replayed prologue takes no arguments.
    """
    from deity_informant_emitc import emit  # pylint: disable=import-outside-toplevel

    p, _, _ = _lift(image, entries, volatile, sensitive_reads, facts, translation or Translation())
    modules = structure.deep(portable_modules, p)
    return {m["state"]: emit(m["module"]) for m in modules}
