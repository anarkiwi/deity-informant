"""Typed and legacy options reach the same lift."""

import pytest

import test_cgen as cg
from test_certified import WRAP
from deity_informant import cgen, wholeprog

IMAGE = bytes(4096) + bytes([0x69, 1, 0x60]) + bytes(65536 - 4099)
EXTENT = (4096, 4099)


def test_native_options():
    """Carry the same host and execution options through both call styles."""

    def run(**kwargs):
        prog = wholeprog.lift(IMAGE, [4096], **kwargs)
        return prog.call(bytearray(IMAGE), 0, a=127, log=True)

    assert run(loaded=EXTENT, cycles=True) == run(
        runs=wholeprog.Runs(),
        host=wholeprog.Host(loaded=EXTENT),
        options=wholeprog.Options(cycles=True),
    )


def test_render_options():
    """Group the proof separately from the target settings."""
    args = IMAGE, [(4096, "entry")], []
    assert (
        cgen.translate(*args, loaded=EXTENT, lines=True)[:2]
        == cgen.translate(
            *args, translation=cgen.Translation(loaded=EXTENT), output=cgen.Output(lines=True)
        )[:2]
    )


def test_invalid_groups():
    """Reject ambiguous overrides and misspellings before invoking native code."""
    with pytest.raises(TypeError, match="Host"):
        wholeprog.lift(IMAGE, [4096], host=wholeprog.Host(), loaded=EXTENT)
    with pytest.raises(TypeError, match="Output"):
        cgen.translate(IMAGE, [], [], output=cgen.Output(), lines=True)
    with pytest.raises(TypeError, match="optiimze"):
        wholeprog.lift(IMAGE, [4096], optiimze=True)


def test_driver_limits_follow_the_call_contract():
    image, labels, loaded = cg.assemble(WRAP)
    entries, states, prologue = cg.starts(image, labels, ("init", "play"), 0)
    args = image, entries, [cg.W.IO]
    settings = {"loaded": loaded, "states": states, "prologue": prologue}
    generic, _ = cgen.lift(*args, **settings)
    periodic, _ = cgen.lift(*args, **settings, iterator=True)
    assert labels["cur"] not in generic.bounds
    assert periodic.bounds[labels["cur"]] == (0, 3)
    assert cgen.translate(*args, **settings)[2]["iterator"] is False
    assert cgen.translate(*args, **settings, iterator=True)[2]["iterator"] is True
