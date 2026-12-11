"""tools/progsrs.py: the Rust fixtures of di-lift's tests are the Python programs assembled."""

import progsrs


def test_fixtures_match_their_programs(capsys):
    assert progsrs.main(["--check"]) == 0
    assert "matches" in capsys.readouterr().out


def test_a_changed_byte_or_label_is_reported():
    text = progsrs.PROGS_RS.read_text(encoding="utf-8")
    progs, _ = progsrs.parse(text)
    assert {"BANKRD", "ROMRAM", "ROMCALL", "BANKSEEN"} <= set(progs)
    assert progsrs.differs(text.replace("(0xf001, &[60])", "(0xf001, &[61])")) == ["ROMCALL"]
    moved = text.replace(
        "pub const BANKSEEN_ENTRY: u16 = 0x1000;", "pub const BANKSEEN_ENTRY: u16 = 0x1001;"
    )
    assert progsrs.differs(moved) == ["BANKSEEN"]


def test_printed_fixture_parses_back(capsys):
    assert progsrs.main(["BANKSEEN"]) == 0
    progs, words = progsrs.parse(capsys.readouterr().out)
    assert progsrs.differs(progsrs.rust("BANKSEEN")) == []
    assert words == {"BANKSEEN_ENTRY": 0x1000} and progs["BANKSEEN"][0][0] == 0x1000
