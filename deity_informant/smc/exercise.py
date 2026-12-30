"""Collect machine evidence for synthetic play entries checked by the C replay harness."""

from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_evidence import provenance, runfacts

from ..cgen import Translation, harness
from . import metrics
from .asm import assemble

_VOLATILE = [(0xD400, 0xD420)]


def exercise(case, *, timed=False):
    """Certified accesses and host costs after init and every play match the reference."""
    image, labels = assemble(case.source, case.origin)
    init, play = labels["init"], labels["play"]
    states = provenance.starts(bytes(image), init, _VOLATILE, [0])
    proof = runfacts.certify([s.memory for s in states], play, _VOLATILE, calls=case.plays)
    entries = [(init, "init"), (play, "play")]
    calls = [("init", 0)] + [("play", 0)] * case.plays
    with TemporaryDirectory() as tmp:
        result = harness.translate_and_replay(
            image,
            entries,
            _VOLATILE,
            calls,
            Path(tmp) / "lift",
            translation=Translation(
                loaded=(init, labels["end"]),
                states=states,
                proof=proof,
                prologue="init",
            ),
            progress=False,
        )
        if result.calls != len(calls):
            raise AssertionError(f"{case.name} replayed {result.calls} of {len(calls)} calls")
        report = metrics.machine(proof, states[0].memory, _VOLATILE)
        report["memory"] = result.info["memory"]
        report["metrics"].update(metrics.measure(result, image, entries, calls, _VOLATILE))
        if timed:
            report["metrics"]["cpu_ns"] = metrics.play_time(result, image, case.plays)
        return report
