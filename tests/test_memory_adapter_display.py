import numpy as np
import pytest

from deity_informant.memory_adapter.display import accesses


def test_reused_ram_and_io():
    addr = np.array([0x4400] * 4 + [0xD800] * 2)
    regs = {
        ("cia2", 0): [2, 2, 2, 3, 0, 0],
        ("cia2", 2): 3,
        ("vic", 0x11): [16, 48, 16, 16, 16, 16],
        ("vic", 0x18): [0x14, 0x10, 0x20, 0x10, 0x60, 0x60],
    }
    colour = np.array([False] * 5 + [True])
    roles = accesses(addr, ~colour, colour, lambda d, a: np.uint8(regs.get((d, a), 0)))
    assert {k: np.flatnonzero(m).tolist() for k, m in roles.items()} == {
        "screen text": [0, 4],
        "bitmap colours": [1],
        "bitmap": [1],
        "character set": [2],
        "colour": [5],
    }


def test_sprite_changes_and_boundaries():
    def read(device, address):
        if device == "ram":
            assert list(address) == [0x47F8] * 5
            return [128, 129, 129, 129, 129]
        if device == "cia2":
            return 2 if address == 0 else 3
        return {0x15: [1, 1, 1, 1, 0], 0x18: 16}.get(address, 0)

    roles = accesses([0x6000, 0x6000, 0x607F, 0x47F8, 0x6040], True, False, read)
    assert np.flatnonzero(roles["sprite 0 data"]).tolist() == [0]
    assert np.flatnonzero(roles["sprite 0 pointer"]).tolist() == [3]
    with pytest.raises(ValueError):
        accesses(1, True, False, read)
