"""Collect machine evidence for synthetic play entries checked by the C replay harness."""

from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_evidence import provenance, runfacts

from ..cgen import Translation, harness, inventory
from ..devices import Model, Named
from . import metrics
from .asm import assemble

_VOLATILE = ((0xD400, 0xD420),)


def _register(addr):
    if addr == 0xD415:
        return Named("SID_FC_LO", None, addr)
    voice, offset = divmod(addr - 0xD400, 7)
    if 0 <= voice < 3:
        name = ("freq_lo", "freq_hi", "pw_lo", "pw_hi", "ctrl", "ad", "sr")[offset].upper()
        return Named(f"SID_V_{name}", voice, 0xD400 + offset, 7)
    return None


def exercise(case, *, timed=False, score=False):
    """Certified accesses and host costs after init and every play match the reference."""
    image, labels = assemble(case.source, case.origin)
    return program(
        image,
        labels["init"],
        labels["play"],
        (labels["init"], labels["end"]),
        case.plays,
        timed=timed,
        score=score,
    )


def program(
    image,
    init,
    play,
    loaded,
    plays,
    *,
    initial=0,
    volatile=_VOLATILE,
    devices=None,
    timed=False,
    score=False,
):
    """Certify and replay a single init argument with a fixed number of play calls."""
    if score and not __debug__:
        raise RuntimeError("checked replay requires Python assertions")
    if plays < 1 or not 0 <= initial <= 255:
        raise ValueError("expected positive play count and byte init argument")
    sensitive = [a for lo, hi in volatile for a in range(lo, hi)] if score else ()
    states = provenance.starts(bytes(image), init, volatile, [initial])
    proof = runfacts.certify([s.memory for s in states], play, volatile, calls=plays)
    entries = [(init, "init"), (play, "play")]
    calls = [("init", initial)] + [("play", 0)] * plays
    with TemporaryDirectory() as tmp, inventory.collect():
        result = harness.translate_and_replay(
            image,
            entries,
            volatile,
            calls,
            Path(tmp) / "lift",
            translation=Translation(
                loaded=loaded,
                states=states,
                proof=proof,
                prologue="init",
                devices=devices or Model({}, names=_register),
            ),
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
                quality.measure(result, image, entries, calls, volatile, proof, sensitive=sensitive)
            )
        elif timed:
            report["metrics"]["cpu_ns"] = metrics.play_time(result, image, plays)
        return report
