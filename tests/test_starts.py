"""Start states a caller gives the C generator (:mod:`deity_informant.cgen.starts`): their
memories, replays and the bytes their runs stored, gathered."""

import numpy as np
import pytest

from deity_informant.cgen.starts import State, gather

#: The volatile range of the states.
IO = [(0xC000, 0xC100)]


def image(**at):
    """A 64 KiB image, the bytes ``at`` (``a1234=v``) set."""
    out = bytearray(0x10000)
    for k, v in at.items():
        out[int(k[1:], 16)] = v
    return bytes(out)


def test_stored_bytes_are_free_outside_the_stack_and_io():
    """The bytes a run stored are the free ones, but those on the stack page or in a
    volatile range; their values per state are each state's."""
    base = image()
    a = State(0, image(a2000=1, a0150=9), ((0xC000, 5, True),), (0x2000, 0x0150, 0xC000))
    b = State(1, image(a2000=2), (), (0x2000,))
    st = gather(base, [a, b], IO)
    assert st.free.tolist() == [0x2000] and st.labels == [0, 1]
    assert st.values() == {0x2000: [1, 2]} and st.same().tolist() == []
    assert st.io == [[(0xC000, 5, True)], []]


def test_without_stored_addresses_the_bytes_that_differ_are_free():
    """A state giving no addresses frees the bytes where it differs from the image; a byte
    stored with the image's own value is free only where given."""
    base = image(a3000=7)
    st = gather(base, [State("x", image(a3000=7, a3001=1))], IO)
    assert st.free.tolist() == [0x3001] and st.same().tolist() == [0x3001]
    st = gather(base, [State("x", image(a3000=7, a3001=1), stored=(0x3000, 0x3001))], IO)
    assert st.free.tolist() == [0x3000, 0x3001]


def test_code_states_add_the_bytes_they_change():
    """An extra state shapes the free bytes where it differs from the first, and has no
    label of its own."""
    st = gather(image(), [State(0, image(a2000=1), stored=(0x2000,))], IO)
    more = st.with_states([image(a2000=1, a2400=3)])
    assert more.free.tolist() == [0x2000, 0x2400] and more.labels == [0]
    assert len(more.states) == 2 and more.io == [[], []]
    assert st.with_states([]) is st


@pytest.mark.parametrize(
    "states, match",
    [
        ([State(0, bytes(0x10000)), State(0, bytes(0x10000))], "labels repeat"),
        ([State(0, bytes(0x100))], "64 KiB"),
    ],
    ids=["repeated", "short"],
)
def test_malformed_states_are_refused(states, match):
    """Labels name headers, so they must differ; each memory is the whole address space."""
    with pytest.raises(ValueError, match=match):
        gather(image(), states, IO)


def test_mask_is_the_free_bytes():
    """``mask`` marks exactly the free bytes."""
    st = gather(image(), [State(0, image(a2000=1, a2002=1))], IO)
    assert np.flatnonzero(st.mask).tolist() == [0x2000, 0x2002]
