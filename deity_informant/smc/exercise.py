"""Collect machine evidence for synthetic play entries checked by the C replay harness."""

from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_evidence import provenance, runfacts
import retrochipmap

from ..cgen import Translation, harness, inventory
from . import metrics
from .asm import assemble

C64 = retrochipmap.machine("c64").with_labels("ram", "vectors")
_MEMORY = C64.spaces["memory"]
_BASE, _SIZE = _MEMORY.banks["SID"]
_VOLATILE = ((_BASE, _BASE + _SIZE),)
_C64 = _MEMORY.model


def exercise(case, *, timed=False, score=False):
    """Certified accesses and host costs after init and every play match the reference."""
    image, labels = assemble(case.source, case.origin)
    return program(
        image,
        labels["init"],
        labels["play"],
        (labels["init"], labels["end"]),
        case.plays,
        volatile=_VOLATILE,
        devices=_C64,
        timed=timed,
        score=score,
    )


def prepare(
    image, init, play, loaded, plays=None, *, initial=0, volatile=(), devices=None, tables=None
):
    """Certify a prepared image from init through a fixed count or every play call."""
    if (plays is not None and plays < 1) or not 0 <= initial <= 255:
        raise ValueError("expected positive play count and byte init argument")
    states = provenance.starts(bytes(image), init, volatile, [initial])
    proof = runfacts.certify([s.memory for s in states], play, volatile, calls=plays)
    return Translation(
        loaded=loaded,
        states=states,
        proof=proof,
        prologue="init",
        iterator=True,
        devices=devices,
        tables=tables,
    )


def program(
    image,
    init,
    play,
    loaded,
    plays,
    *,
    initial=0,
    volatile=(),
    devices=None,
    timed=False,
    score=False,
):
    """Certify and replay a single init argument with a fixed number of play calls."""
    if score and not __debug__:
        raise RuntimeError("checked replay requires Python assertions")
    inputs = prepare(
        image, init, play, loaded, plays, initial=initial, volatile=volatile, devices=devices
    )
    proof, states = inputs.proof, inputs.states
    sensitive = [a for lo, hi in volatile for a in range(lo, hi)] if score else ()
    entries = [(init, "init"), (play, "play")]
    calls = [("init", initial)] + [("play", 0)] * plays
    with TemporaryDirectory() as tmp, inventory.collect():
        result = harness.translate_and_replay(
            image,
            entries,
            volatile,
            calls,
            Path(tmp) / "lift",
            translation=inputs,
            sensitive=sensitive,
            progress=False,
        )
        if result.calls != len(calls):
            raise AssertionError(f"{play:#x} replayed {result.calls} of {len(calls)} calls")
        machine = metrics.machine(proof, states[0].memory, volatile)
        report = result.info["inventory"]
        report["smc"].update(machine["smc"])
        report["signatures"] = sorted(set(report["signatures"]).union(machine["signatures"]))
        report["io_addresses"] = machine["io_addresses"]
        report["metrics"] = machine["metrics"]
        report["metrics"]["certified_io_sites"] = report["metrics"].pop("io_sites")
        report["smc"]["promotion"] = result.info["state"]["smc_operands"]
        report["memory"] = result.info["memory"]
        report["metrics"].update(metrics.measure(result, image, entries, calls, volatile))
        if score:
            from . import quality  # pylint: disable=import-outside-toplevel

            report["metrics"].update(
                quality.measure(
                    result,
                    image,
                    entries,
                    calls,
                    volatile,
                    proof,
                    sensitive=sensitive,
                    start=states[0].memory,
                )
            )
        elif timed:
            report["metrics"]["cpu_ns"] = metrics.play_time(result, image, plays)
        return report
