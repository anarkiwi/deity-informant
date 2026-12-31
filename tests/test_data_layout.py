"""Prove external names reach C across states, striding and shared backing storage."""

from types import SimpleNamespace

import pytest

from test_certified import lifted, plays
import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_extents import PARALLEL
from test_portable_storage import LANES
from deity_informant import cgen
from deity_informant.cgen.layout import Layout, Table
from deity_informant.cgen import inventory
from deity_informant.smc import structure


def test_offsets_and_input_forms():
    layout = Layout([(15, 4, "instrument_lo", 3, 1), {"address": 16, "length": 3, "name": "speed"}])
    table, index = layout.locate(14)
    assert table.spelled(index) == "instrument_less1_lo"
    assert layout.locate(18)[0].name == "speed"
    assert table.spelled(table.places.index(21)) == "instrument_at2_lo"
    assert layout.locate(20) is None


@pytest.mark.parametrize(
    "tables",
    [
        [(0, 1, "x", 1, 1)],
        [(0, 0, "x")],
        [(65535, 2, "x")],
        [(0, 3, "x", 0)],
        [(0, 2, "bad name")],
        [(0, 1, "one"), (2, 1, "one")],
        [(1, 2, "one"), (1, 2, "two")],
    ],
)
def test_invalid_layout(tables):
    with pytest.raises(ValueError):
        Layout(tables)


@pytest.mark.parametrize("split", [True, False])
def test_external_fields(prefix, tmp_path, split):
    p, labels = lifted(LANES)
    tables = [
        SimpleNamespace(address=labels["field"], length=3, name="instrument", stride=7),
        Table(labels["cursor"], 1, "voice"),
    ]
    code, header, info = cgen.render(p, "t.h", prefix, split=split, layout=tables)
    assert {"instrument", "voice"} <= set(info["memory"])
    assert set(info["layout"]["storage"].values()) >= {"instrument", "voice"}
    assert "instrument" in header
    assert "instrument" in ("".join(code.values()) if split else code)
    if not split:
        plays(tmp_path, cg.assemble(LANES)[0], labels, code, info, 10, accs=(0,))


def test_view_with_offset(prefix, tmp_path):
    p, labels = lifted(PARALLEL)
    tables = [
        Table(labels["alo"] + 1, 3, "pitch_lo", before=1),
        Table(labels["ahi"], 4, "pitch_hi"),
    ]
    code, _, info = cgen.render(p, "t.h", prefix, layout=tables)
    assert "pitch_hi[" in code
    assert "pitch_less1_lo[" in code
    assert info["layout"]["views"]["pitch_hi"] == labels["ahi"]
    plays(tmp_path, cg.assemble(PARALLEL)[0], labels, code, info, 8, accs=(0,))


def test_strided_alias_in_dense_backing():
    layout = Layout([Table(64, 4, "frequency_lo", stride=7)])
    assert layout.view(64, (64, 71, 78), stride=1) is None
    assert layout.view(64, (64, 71, 79)) is None
    assert layout.view(64, (64, 71, 85)) == "frequency_lo"
    assert layout.view(71, (71, 78)) == "frequency_at1_lo"


def test_persistent_constant_store_and_layout(prefix):
    src = """
init:   RTS
play:   LDA flag
        LDA #$FF
        STA flag
        RTS
flag:   .byte 1
end:
"""
    program, labels = lifted(src)
    tables = [Table(labels["flag"], 1, "player_status")]

    def measured(layout):
        with inventory.collect():
            text, _, info = cgen.render(program, "t.h", prefix, layout=layout)
        storage = info["inventory"]["layouts"][0]["storage"]
        return text, structure.analyze(text, storage=storage)

    code, default = measured(None)
    custom, named = measured(tables)
    assert default["c_scalar_globals"] == named["c_scalar_globals"] == 1
    assert default["c_address_only_globals"] == default["c_unresolved_scalar_globals"] == 1
    assert named["c_address_only_globals"] == named["c_unresolved_scalar_globals"] == 0
    tag = f'{labels["flag"]:04x}'
    assert f"global_{tag} = 255u" in code and "literal_" not in code
    assert "player_status = 255u" in custom
