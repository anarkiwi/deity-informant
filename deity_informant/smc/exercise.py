"""Collect machine evidence for synthetic play entries checked by the C replay harness."""

from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_evidence import provenance, runfacts

from ..cgen import Translation, harness, inventory
from ..devices import Model, Named
from . import metrics
from .asm import assemble

_VOLATILE = [(0xD400, 0xD420)]


def _register(addr):
    if addr == 0xD415:
        return Named("SID_FC_LO", None, addr)
    voice, offset = divmod(addr - 0xD400, 7)
    if 0 <= voice < 3:
        name = ("freq_lo", "freq_hi", "pw_lo", "pw_hi", "ctrl", "ad", "sr")[offset].upper()
        return Named(f"SID_V_{name}", voice, 0xD400 + offset, 7)
    return None


def exercise(case, *, timed=False):
    """Certified accesses and host costs after init and every play match the reference."""
    image, labels = assemble(case.source, case.origin)
    init, play = labels["init"], labels["play"]
    states = provenance.starts(bytes(image), init, _VOLATILE, [0])
    proof = runfacts.certify([s.memory for s in states], play, _VOLATILE, calls=case.plays)
    entries = [(init, "init"), (play, "play")]
    calls = [("init", 0)] + [("play", 0)] * case.plays
    with TemporaryDirectory() as tmp, inventory.collect():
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
                devices=Model({}, names=_register),
            ),
            progress=False,
        )
        if result.calls != len(calls):
            raise AssertionError(f"{case.name} replayed {result.calls} of {len(calls)} calls")
        machine = metrics.machine(proof, states[0].memory, _VOLATILE)
        report = result.info["inventory"]
        report["smc"].update(machine["smc"])
        report["signatures"] = sorted(set(report["signatures"]).union(machine["signatures"]))
        report["io_addresses"] = machine["io_addresses"]
        report["metrics"] = machine["metrics"]
        report["metrics"]["certified_io_sites"] = report["metrics"].pop("io_sites")
        report["smc"]["promotion"] = result.info["state"]["smc_operands"]
        report["memory"] = result.info["memory"]
        report["metrics"].update(metrics.measure(result, image, entries, calls, _VOLATILE))
        if timed:
            report["metrics"]["cpu_ns"] = metrics.play_time(result, image, case.plays)
        return report
