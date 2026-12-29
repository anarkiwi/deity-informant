"""Physical arrays and their views in a start state's storage header."""

import json
from types import SimpleNamespace

import numpy as np
import pytest
from pycparser import CParser

from deity_informant.cgen import header, regions, uses


@pytest.fixture(name="mem")
def fixture_memory():
    mem = regions.Memory(bytes(65536), np.zeros(65536, dtype=bool), [], (0x2000, 0x2100))
    mem.held = [(0x2010, 0x2030)]
    mem.regions = [(0x2014, 3), (0x2080, 4), (0x20A0, 1)]
    return mem


@pytest.mark.parametrize("bits,size", [(0, 1), (8, 1), (9, 2)])
def test_span_region_and_code_mask(mem, bits, size):
    """The mask ends at the last constant even when the span continues past it."""
    mem.constant[0x2010 : 0x2010 + bits] = True
    inventory = {}
    args = mem, {"CODE"}, {"codechk"}, [0, 1]
    lines = header.storage_h(*args, inventory=inventory)
    assert lines == header.storage_h(*args)
    assert set(inventory) == {"R0", "R1", "C0", "C0_DATA"}
    assert inventory["C0"] == {
        "kind": "held",
        "address": 0x2010,
        "bytes": 32,
        "backing": "C0",
        "offset": 0,
        "mutable": True,
        "static": False,
    }
    assert inventory["R0"]["backing"] == "C0" and inventory["R0"]["offset"] == 4
    assert inventory["R1"]["backing"] == "R1" and inventory["R1"]["bytes"] == 4
    mask = inventory["C0_DATA"]
    assert mask["kind"] == "mask" and mask["address"] is None
    assert mask["bytes"] == size and not mask["mutable"] and not mask["static"]
    assert mask["backing"] == "C0_DATA"


def test_region_without_held_storage(mem):
    inventory = {}
    header.storage_h(mem, set(), set(), [0], inventory=inventory)
    assert list(inventory) == ["R0"]
    assert inventory["R0"]["kind"] == "region" and inventory["R0"]["backing"] == "R0"


def test_whole_block_backs_nested_views(mem):
    mem.blocks, mem.blocks_used = [(0x2000, 0x2100)], {0}
    inventory = {}
    lines = header.storage_h(mem, {"CODE"}, set(), [0, 1], inventory=inventory)
    assert "#define R0 (C0 + (R0_ORG - C0_ORG))" in lines
    assert inventory["B0"]["kind"] == "block" and inventory["B0"]["bytes"] == 256
    assert {v["backing"] for v in inventory.values()} == {"B0"}
    assert {k: v["offset"] for k, v in inventory.items()} == {
        "B0": 0,
        "C0": 0x10,
        "R0": 0x14,
        "R1": 0x80,
    }


def test_packing_and_placement_keep_the_original_addresses(mem):
    mem.blocks, mem.blocks_used = [(0x2000, 0x2100)], {0}
    mem.packs = {0: [(0x2014, 0x2017), (0x2080, 0x2084)]}
    inventory = {}
    placed = {0: {"addr": 0x207D, "object": "O0_1", "unfolded": {}}}
    lines = header.storage_h(mem, {"CODE"}, set(), [0, 1], placed, inventory)
    assert "#define R1 (B0 + 3)" in lines
    assert json.loads(json.dumps(inventory)) == inventory
    block = inventory["B0"]
    assert block["runs"] == [[0x2014, 0x2017], [0x2080, 0x2084]]
    assert block["address"] == 0x2000 and block["placed_address"] == 0x207D
    assert block["bytes"] == 7 and block["mutable"]
    assert all(v["kind"] != "index" for v in inventory.values())
    assert inventory["C0"]["offset"] is None
    assert inventory["R0"]["offset"] == 0
    assert inventory["R1"]["address"] == 0x2080 and inventory["R1"]["offset"] == 3


def test_searched_block_has_static_word_indexes(mem):
    mem.blocks, mem.blocks_used, mem.searched = [(0x2000, 0x2100)], {0}, {0}
    mem.packs = {0: [(0x2010, 0x2030), (0x2080, 0x2084)]}
    inventory = {}
    header.storage_h(mem, set(), set(), [], inventory=inventory)
    assert set(inventory) == {"B0", "cgen_lo_b0", "cgen_pos_b0"}
    for name in ("cgen_lo_b0", "cgen_pos_b0"):
        index = inventory[name]
        assert index["kind"] == "index" and index["bytes"] == 4
        assert index["static"] and not index["mutable"]
        assert index["address"] is None and index["backing"] == name


def test_writable_views_follow_backing(mem):
    """A store via a region also changes the held span and its enclosing block."""

    fn = CParser().parse("void test(void) { data[index[0]]++; }")
    found = uses.of([fn], {})
    writes = found.writable
    assert "index" not in writes and "data" in writes
    mod = SimpleNamespace(mem=mem, uses=found, dobjs={0x2014: ("data", 0, set())})
    frozen = header.readonly(mod, {"CODE"}, set(), [0, 1])
    assert "R1" in frozen and not {"C0", "R0"} & frozen
    rows = {}
    lines = header.storage_h(mem, {"CODE"}, set(), [0, 1], inventory=rows, frozen=frozen)
    assert not rows["R1"]["mutable"] and rows["C0"]["mutable"]
    assert all(
        "const uint8_t R1[" in line
        for line in lines
        if line.split()[1] in {"CGEN_STORAGE", "CGEN_EXTERN"}
    )
    mem.blocks = [(0x2000, 0x2100)]
    mem.blocks_used = {0}
    assert "B0" not in header.readonly(mod, {"CODE"}, set(), [0, 1])
    mod.uses.writable.clear()
    assert "B0" in header.readonly(mod, {"CODE"}, set(), [0, 1])
    assert "B0" not in header.readonly(mod, {"CODE"}, {"wr"}, [0, 1])


def test_pointer_escapes_and_index_macros():
    code = """
    void test(void) {
        const unsigned char *const readers[] = {fixed};
        unsigned char *const writers[] = {mutable};
        dest[CGEN_IX(offsets, 2, i)] = CGEN_IX(values, 0, i);
        CGEN_IX(patches, 1, i) = fixed[0];
        take(&escaped[i]);
    }
    """
    writes = uses.of([CParser().parse(code)], {}).writable
    assert {"dest", "patches", "mutable", "escaped"} <= writes
    assert writes.isdisjoint({"fixed", "offsets", "values"})
