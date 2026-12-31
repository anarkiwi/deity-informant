"""CLI smoke tests: disasm / pcode over a hand-assembled illegal snippet, emit-sleigh."""

import argparse
import sys

import pytest

from deity_informant import cli
from deity_informant.sleigh import build


def _prg(tmp_path):
    # LDA #$0F ; STA $C018 ; SRE $4F ; LAX $2000,Y ; RTS
    prog = bytes([0xA9, 0x0F, 0x8D, 0x18, 0xC0, 0x47, 0x4F, 0xBF, 0x00, 0x20, 0x60])
    p = tmp_path / "demo.prg"
    p.write_bytes(prog)
    return str(p)


def test_disasm_flags_illegals(tmp_path, capsys):
    rc = cli.main(["disasm", _prg(tmp_path), "--org", "0x1000"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SRE $4f" in out and "; illegal" in out
    assert "LAX $2000,Y" in out
    assert "LDA #$0f" in out  # legal ones are not flagged
    assert out.count("; illegal") == 2


def test_disasm_wraps_operands_and_instruction_addresses(tmp_path, capsys):
    program = tmp_path / "wrap.bin"
    program.write_bytes(bytes.fromhex("a9 42 60"))
    args = ["disasm", str(program), "--org", "0xffff"]
    assert cli.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["$FFFF: A9  LDA #$42", "$0001: 60  RTS"]
    assert cli.main([*args, "--start", "1"]) == 0
    assert capsys.readouterr().out.splitlines() == lines[1:]
    assert cli.main([*args, "--count", "2"]) == 0
    assert capsys.readouterr().out.splitlines() == lines[:1]


def test_pcode_dump(tmp_path, capsys):
    rc = cli.main(["pcode", _prg(tmp_path), "--org", "0x1000", "--at", "0x1005"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SRE" in out and "STORE" in out and "ctrl=('next',)" in out


def test_emit_sleigh_installs_the_module(tmp_path):
    pytest.importorskip("pypcode")
    dst = tmp_path / "6510" / "data" / "languages"
    assert cli.main(["emit-sleigh", "-o", str(dst)]) == 0
    assert (dst / "6510.sla").stat().st_size > 0
    assert {"6510.ldefs", "6510_overlay.sinc", "6502.slaspec"} <= {p.name for p in dst.iterdir()}
    assert (tmp_path / "6510" / "Module.manifest").is_file()


def test_emit_sleigh_volatile_ranges(tmp_path):
    """The installed processor spec has no ``<volatile>`` element by default, and one range per
    ``--volatile`` given."""
    pytest.importorskip("pypcode")
    plain = tmp_path / "plain" / "6510" / "data" / "languages"
    assert cli.main(["emit-sleigh", "-o", str(plain)]) == 0
    assert "<volatile" not in (plain / "6510.pspec").read_text()
    dst = tmp_path / "io" / "6510" / "data" / "languages"
    argv = [
        "emit-sleigh",
        "-o",
        str(dst),
        "--volatile",
        "0xC000-0xC0FF",
        "--volatile",
        "53248-53311",
    ]
    assert cli.main(argv) == 0
    spec = (dst / "6510.pspec").read_text()
    assert spec.count("<volatile ") == 1
    assert '<range space="RAM" first="0xc000" last="0xc0ff"/>' in spec
    assert '<range space="RAM" first="0xd000" last="0xd03f"/>' in spec
    assert spec.index("</volatile>") < spec.index("<default_memory_blocks>")


@pytest.mark.parametrize("text", ["0xC000", "x-y", "0x200-0x100", "0-0x10000"])
def test_volatile_range_rejects_what_is_not_a_range(text):
    with pytest.raises(argparse.ArgumentTypeError):
        build.volatile_range(text)


def test_missing_disassembler(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "dejennings", None)
    with pytest.raises(SystemExit, match=r"deity-informant\[disasm\]"):
        cli.main(["disasm", _prg(tmp_path)])
