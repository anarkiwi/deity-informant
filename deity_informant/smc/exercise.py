"""Collect storage evidence for synthetic play entries checked by the C replay harness."""

from pathlib import Path
from tempfile import TemporaryDirectory

from awhbitahl import provenance, runfacts

from ..cgen import harness, inventory, playloop
from ..devices import Model, Named
from . import metrics
from .asm import assemble

_VOLATILE = [(0xD400, 0xD420)]


def _register(addr):
    if addr == 0xD415:
        return Named("SID_FC_LO", None, addr)
    voice, offset = divmod(addr - 0xD400, 7)
    if 0 <= voice < 3:
        name = playloop.REGISTERS[offset].upper()
        return Named(f"SID_V_{name}", voice, 0xD400 + offset, 7)
    return None


def exercise(case, *, timed=False):
    """The inventory of a playroutine.Case after a matching init and every play."""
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
            init="init",
            loaded=(init, labels["end"]),
            states=states,
            proof=proof,
            devices=Model({}, names=_register),
            progress=False,
        )
        if result.calls != len(calls):
            raise AssertionError(f"{case.name} replayed {result.calls} of {len(calls)} calls")
        if result.attributed and result.attributed.differ:
            raise AssertionError(f"{case.name} replay difference {result.attributed.differ[0]}")
        report = result.info["inventory"]
        report["metrics"] = metrics.measure(result, image, entries, calls, _VOLATILE)
        if timed:
            report["metrics"]["cpu_ns"] = metrics.play_time(result, image, case.plays)
        return report
