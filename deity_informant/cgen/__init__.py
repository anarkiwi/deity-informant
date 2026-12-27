"""6502/6510 machine code as C: a static whole-program lift, MLIR, then DREAM (``docs/cgen.md``).

:func:`translate` gives a ``.c`` of the code alone and a ``.h`` of the data regions, so programs
that differ only in their data or their origin give the same ``.c``.
"""

from __future__ import annotations

import time

from awhbitahl import facts as certified
from cloudchaymber import masks

from .. import wholeprog
from . import constructs, infojson, structure
from .layout import Layout
from .infojson import info_json
from .program import Program, code_facts, jump_facts, lift, prologue_name
from .rendering import render

__all__ = ["Program", "info_json", "jump_facts", "lift", "render", "translate"]


def translate(  # pylint: disable=too-many-arguments
    image,
    entries,
    volatile,
    sensitive_reads=(),
    facts=None,
    *,
    loaded=None,
    header="cgen.h",
    prefix=None,
    states=(),
    prologue=None,
    devices=None,
    lines=False,
    split=False,
    proof=None,
    placed=False,
    tables=None,
    synthetic=None,
    info_path=None,
    compact=False,
    live=(),
    under=None,
    layout=None,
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
    if proof is not None and live:
        raise ValueError("run facts decide the bytes read: live bytes need proof=None")
    layout = Layout(layout) if layout else None
    t0 = time.perf_counter()
    wholeprog.phase_times()
    jf = jump_facts(facts, image) if facts is not None else None
    if devices is not None:
        sensitive_reads = sorted(set(sensitive_reads) | set(devices.sensitive(volatile)))
    p, stats = lift(
        image,
        entries,
        volatile,
        jf,
        loaded,
        sensitive_reads,
        states,
        prologue,
        devices,
        proof,
        tables,
        synthetic,
        under,
    )
    p.sensitive, p.loaded, p.live = tuple(sensitive_reads), loaded, tuple(live)
    lift_time = time.perf_counter() - t0
    phases = wholeprog.phase_times()
    c, h, info = structure.deep(
        render,
        p,
        header,
        prefix,
        lines,
        split,
        placed=placed,
        compact=compact,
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
