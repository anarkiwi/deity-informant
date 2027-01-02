"""Shared terminal effects in independently lifted machine procedures."""

import subprocess
from types import SimpleNamespace

import pytest
from llvm_irbridge import PRINT

from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import cost, marks, mlir, portable_cost, portable_units

SOURCE = """module {
    func.func private @io_write(i16,i8)
    func.func private @left(%i:i8,%v:i8) {
      %b = arith.constant 65534:i16
      %w = arith.extui %i:i8 to i16 loc("0x2000"("1:1"))
      %a = arith.addi %w,%b:i16 loc("0x2000"("1:1"))
      func.call @io_write(%a,%v):(i16,i8) -> () loc("0x2000"("1:1"))
      return loc("0x2003"("1:2"))
    }
    func.func private @right(%i:i8,%v:i8) {
      %b = arith.constant 65534:i16
      %w = arith.extui %i:i8 to i16 loc("0x2100"("2:0"))
      %c = arith.cmpi eq,%i,%v:i8
      cf.cond_br %c,^a,^b
    ^a:
      cf.br ^tail(%v:i8) loc("0x2103"("2:1"))
    ^b:
      cf.br ^tail(%i:i8) loc("0x2105"("2:2"))
    ^tail(%x:i8):
      %a = arith.addi %w,%b:i16 loc("0x2000"("2:3"))
      func.call @io_write(%a,%x):(i16,i8) -> () loc("0x2000"("2:3"))
      return loc("0x2003"("2:4"))
    }
    func.func @play(%i:i8,%v:i8) {
      func.call @left(%i,%v):(i8,i8) -> ()
      func.call @right(%i,%v):(i8,i8) -> ()
      return
    }
}"""


def _compile(tools, source, copies):
    text = tools.stream([("mlir-opt", *PRINT)], source)
    mod = SimpleNamespace(
        proof=True,
        marks=marks.Marks(),
        lifted={"left", "right", "play"},
        copy_pcs=copies,
        copies_of=lambda fn, pc: copies.get(fn, {}).get(pc, [pc]),
    )
    sites = portable_cost.Sites(mod)
    files, headers, maps = portable_units.compile_units(
        [{"state": 0, "module": text}], ["play"], None, "lift.h", False, sites
    )
    return files[None], headers[0], maps[None], sites


def test_shared_transfer(tools, tmp_path):
    """Share an indexed effect and return, keeping both source chains and branch arguments."""
    code, header, mapping, sites = _compile(tools, SOURCE, {})
    assert sites.pieces["left"] == sites.pieces["right"] == ["tail_2000"]
    assert code.count("io_write(") == 2
    assert any('"1:2"' in loc and '"2:4"' in loc for locs in mapping.values() for loc in locs)
    info, locate = cost.emission(sites.mod, sites.order, {})
    assert info["copies"][0x2003] == 1
    assert {0x2103, 0x2105} <= info["copies"].keys()
    assert any(locate(n) == (1, "frame") for n in sites.order)
    driver = """
    #include <assert.h>
    unsigned writes;
    void io_write(uint16_t a,uint8_t v) {
        assert(a==0 && writes<6);
        assert(v==(writes==0 ? 17 : 2));
        ++writes;
    }
    int main(void) { play(2,17); play(2,2); assert(writes==4); }
    """
    (tmp_path / "lift.h").write_text(header)
    (tmp_path / "lift.c").write_text(code + driver)
    subprocess.run(
        ["gcc", "-std=c99", "-Wall", "-Werror", "lift.c", "-o", "run"], cwd=tmp_path, check=True
    )
    subprocess.run(["./run"], cwd=tmp_path, check=True)


@pytest.mark.parametrize("reason", ["address", "return", "copies", "callee"])
def test_distinct_transfers(tools, reason):
    """A matching instruction address alone cannot justify combining effects."""
    edits = {
        "address": ("65534", "65533"),
        "return": ("0x2003", "0x2090"),
        "copies": ("", ""),
        "callee": ("@io_write(%a,%v)", "@other(%a,%v)"),
    }
    source = SOURCE.replace(*edits[reason], 1)
    if reason == "callee":
        source = source.replace("module {", "module { func.func private @other(i16,i8)")
    _, _, _, sites = _compile(
        tools, source, {"left": {8192: [8192, 8200]}} if reason == "copies" else {}
    )
    assert all("tail_2000" not in pieces for pieces in sites.pieces.values())
